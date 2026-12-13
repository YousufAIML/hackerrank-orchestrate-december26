"""Select visible, semantically compatible snapshots without interpreting prose here."""

from __future__ import annotations

from dataclasses import dataclass, replace
from source_rules import SnapshotHint, snapshot_supported
from typing import Literal

from data import (CaseEvidence, Delivery, OutcomeReport, SecondaryReport, Source,
                  visible_as_of)


Relation = Literal["matching", "upstream", "incompatible", "uncertain"]
SelectionState = Literal["selected", "missing", "needs_review", "ambiguous"]


@dataclass(frozen=True)
class Supersession:
    older_report_id: str
    newer_report_id: str
    quote: str
    reason: str


@dataclass(frozen=True)
class DefinitionJudgment:
    """Semantic judgment scoped to the exact brief and definition text."""

    brief_sha256: str
    definition: str | None
    relation: Relation
    series_key: str
    authority_rank: int
    reason: str
    inherit_brief: bool = False
    supersessions: tuple[Supersession, ...] = ()

    def __post_init__(self) -> None:
        if self.relation not in ("matching", "upstream", "incompatible", "uncertain"):
            raise ValueError("invalid semantic relation")
        if not isinstance(self.brief_sha256, str) or len(self.brief_sha256) != 64:
            raise ValueError("judgment requires a brief SHA-256")
        if not isinstance(self.series_key, str) or not self.series_key or not isinstance(self.reason, str) or not self.reason:
            raise ValueError("judgment requires a series key and reason")
        if type(self.authority_rank) is not int:
            raise ValueError("authority rank must be an integer")
        if self.definition is not None and not isinstance(self.definition, str):
            raise ValueError("definition must be text or null")


@dataclass(frozen=True)
class SnapshotIntent:
    """Validated request interpretation supplied by runtime or a test fixture."""

    primary_series_key: str | None = None
    secondary_window_days: int | None = None
    latest_secondary_published: bool = False
    hints: tuple[SnapshotHint, ...] = ()

    def __post_init__(self) -> None:
        if self.primary_series_key is not None and (not isinstance(self.primary_series_key, str) or not self.primary_series_key):
            raise ValueError("primary series key must be nonempty text")
        if self.secondary_window_days is not None and (type(self.secondary_window_days) is not int or
                                                       self.secondary_window_days <= 0):
            raise ValueError("secondary window must be positive integer days")
        if type(self.latest_secondary_published) is not bool:
            raise ValueError("latest-publication instruction must be boolean")


@dataclass(frozen=True)
class SelectionDecision:
    source: Source
    selected: bool
    reason: str


@dataclass(frozen=True)
class ReportSelection:
    delivery_id: str
    state: SelectionState
    report: OutcomeReport | SecondaryReport | None
    series_key: str | None
    decisions: tuple[SelectionDecision, ...]
    reason: str


@dataclass(frozen=True)
class SelectedDelivery:
    delivery: Delivery
    primary: ReportSelection
    secondary: ReportSelection


@dataclass(frozen=True)
class SelectedEvidence:
    deliveries: tuple[SelectedDelivery, ...]
    excluded_deliveries: tuple[SelectionDecision, ...]


def _latest(rows: list[OutcomeReport] | list[SecondaryReport], delivery_id: str,
            decisions: list[SelectionDecision], series_key: str | None,
            authority_note: str = "latest compatible publication") -> ReportSelection:
    if not rows:
        return ReportSelection(delivery_id, "missing", None, series_key, tuple(decisions), "no compatible visible report")
    latest_date = max(row.reported_on for row in rows)
    latest_rows = [row for row in rows if row.reported_on == latest_date]
    if len(latest_rows) != 1:
        for row in rows:
            decisions.append(SelectionDecision(row.source, False, "conflicting same-day snapshot"
                                               if row in latest_rows else "older than conflicting latest snapshots"))
        return ReportSelection(delivery_id, "ambiguous", None, series_key, tuple(decisions),
                               "multiple latest reports with equal publication date")
    chosen = latest_rows[0]
    for row in rows:
        decisions.append(SelectionDecision(row.source, row is chosen,
                                           authority_note if row is chosen else "superseded compatible publication"))
    return ReportSelection(delivery_id, "selected", chosen, series_key, tuple(decisions),
                           authority_note + ", including pending replacement")


def inheritance_lineage(evidence, row):
    """Only a client delivery of the requested outcome can inherit a missing annotation."""
    delivery = next((d for d in evidence.deliveries if d.delivery_id == row.delivery_id), None)
    return (row.measurement_definition is None and row.event == evidence.request.success_event
            and row.stage == "outcome" and evidence.brief.campaign_id == evidence.request.campaign_id
            and visible_as_of(row, evidence.request.as_of).visible and delivery is not None
            and visible_as_of(delivery, evidence.request.as_of).visible
            and any(a.ad_id == delivery.ad_id and a.campaign_id == evidence.request.campaign_id
                    and a.ad_source == "campaign" for a in evidence.ads)
            and any(s.scope_id == delivery.scope_id and s.case_id == evidence.request.case_id
                    for s in evidence.scopes))


def supported_supersession(evidence, edge, judgment):
    rows = {r.report_id: r for r in evidence.outcomes}
    old, new = rows.get(edge.older_report_id), rows.get(edge.newer_report_id)
    return (old is not None and new is not None and old.delivery_id == new.delivery_id
            and old.event == new.event == evidence.request.success_event
            and old.stage == new.stage == "outcome"
            and visible_as_of(old, evidence.request.as_of).visible
            and visible_as_of(new, evidence.request.as_of).visible
            and old.reported_on < new.reported_on and judgment.relation == "matching"
            and new.measurement_definition == judgment.definition and bool(judgment.definition)
            and bool(edge.quote) and edge.quote in judgment.definition and bool(edge.reason))


def _primary(delivery, evidence, judgments, intent):
    rows = [r for r in evidence.outcomes if r.delivery_id == delivery.delivery_id]
    decisions = {}
    compatible = []
    unresolved = []
    relevant = [r for r in rows if r.event == evidence.request.success_event and r.stage == "outcome"
                and visible_as_of(r, evidence.request.as_of).visible]
    superseded = {}
    for judgment in judgments.values():
        for edge in judgment.supersessions:
            if not supported_supersession(evidence, edge, judgment):
                raise ValueError("unsupported supersession edge")
            old = next(r for r in evidence.outcomes if r.report_id == edge.older_report_id)
            previous = judgments.get(old.measurement_definition)
            if previous and (previous.relation in ("incompatible", "upstream") or
                    previous.authority_rank > judgment.authority_rank or
                    (previous.relation == "matching" and previous.series_key != judgment.series_key
                     and not (previous.inherit_brief and old.measurement_definition is None))):
                continue
            superseded[edge.older_report_id] = edge.newer_report_id

    for row in rows:
        judgment = judgments.get(row.measurement_definition)
        reason = None
        if row not in relevant:
            reason = ("different event or stage" if row.event != evidence.request.success_event
                      or row.stage != "outcome" else visible_as_of(row, evidence.request.as_of).reason)
        elif row.report_id in superseded:
            reason = "source-supported supersession by " + superseded[row.report_id]
        elif judgment is None:
            reason = "missing definition judgment"
            unresolved.append(row)
        elif intent.primary_series_key is not None and judgment.series_key != intent.primary_series_key:
            reason = "outside instructed primary series"
        elif judgment.relation in ("incompatible", "upstream"):
            reason = judgment.relation + " definition: " + judgment.reason
        elif judgment.relation == "uncertain":
            reason = "material uncertain definition: " + judgment.reason
            unresolved.append(row)
        elif judgment.inherit_brief and (not inheritance_lineage(evidence, row) or any(
                other.measurement_definition is not None and (
                    judgments.get(other.measurement_definition) is None or
                    judgments[other.measurement_definition].relation != "matching" or
                    judgments[other.measurement_definition].series_key != judgment.series_key)
                for other in relevant)):
            reason = "brief inheritance has contradictory or unresolved cohort evidence"
            unresolved.append(row)
        else:
            compatible.append(row)
            reason = "compatible candidate"
        decisions[row.report_id] = SelectionDecision(row.source, False, reason)

    def finish(state, report, key, reason):
        if report:
            decisions[report.report_id] = SelectionDecision(report.source, True, reason)
        return ReportSelection(delivery.delivery_id, state, report, key,
                               tuple(decisions[r.report_id] for r in rows), reason)

    if unresolved:
        for row in compatible:
            decisions[row.report_id] = SelectionDecision(row.source, False,
                "compatible but blocked by material competing interpretation")
        return finish("needs_review", None, None, "material competing primary interpretation needs review")
    if not compatible:
        return finish("missing", None, None, "no compatible visible primary report")
    by_series = {}
    for row in compatible:
        by_series.setdefault(judgments[row.measurement_definition].series_key, []).append(row)
    latest_by_series = {}
    rank_conflicts = []
    snapshot_conflicts = []
    for key, series_rows in by_series.items():
        latest_date = max(r.reported_on for r in series_rows)
        latest = [r for r in series_rows if r.reported_on == latest_date]
        latest_by_series[key] = latest
        ranks = {judgments[r.measurement_definition].authority_rank for r in series_rows}
        for row in series_rows:
            decisions[row.report_id] = SelectionDecision(row.source, False,
                "latest compatible series candidate" if row in latest else "superseded compatible publication")
        if len(ranks) != 1:
            rank_conflicts.append(key)
            for row in latest:
                decisions[row.report_id] = SelectionDecision(row.source, False,
                    "latest series candidate held: inconsistent same-series authority ranks "
                    + str(sorted(ranks)) + "; no fallback to older count")
        if len(latest) != 1:
            snapshot_conflicts.append(key)
            for row in latest:
                decisions[row.report_id] = SelectionDecision(row.source, False, "conflicting latest snapshot")
    if rank_conflicts:
        return finish("needs_review", None, None,
            "inconsistent same-series authority ranks: " + ", ".join(sorted(rank_conflicts))
            + "; latest snapshots retained as candidates, no older fallback")
    if snapshot_conflicts:
        return finish("ambiguous", None, None, "multiple latest reports with equal publication date")
    # Only the latest applicable row in each internally consistent series enters
    # the cross-series authority comparison.
    candidates = [latest[0] for latest in latest_by_series.values()]
    top_rank = max(judgments[r.measurement_definition].authority_rank for r in candidates)
    top = [r for r in candidates if judgments[r.measurement_definition].authority_rank == top_rank]
    for row in candidates:
        if row not in top:
            decisions[row.report_id] = SelectionDecision(row.source, False, "lower-authority compatible series")
    if len(top) != 1:
        for row in top:
            decisions[row.report_id] = SelectionDecision(row.source, False, "equal-authority competing series")
        return finish("ambiguous", None, None, "multiple compatible series have equal authority")
    chosen = top[0]
    return finish("selected", chosen, judgments[chosen.measurement_definition].series_key,
                  "latest compatible series snapshot after cross-series authority comparison, including pending replacement")


def _secondary(delivery: Delivery, evidence: CaseEvidence, intent: SnapshotIntent) -> ReportSelection:
    decisions: list[SelectionDecision] = []
    by_window: dict[int | None, list[SecondaryReport]] = {}
    for row in evidence.secondary:
        if row.delivery_id != delivery.delivery_id:
            continue
        if row.metric != evidence.request.secondary_metric:
            decisions.append(SelectionDecision(row.source, False, "different secondary metric"))
            continue
        visibility = visible_as_of(row, evidence.request.as_of)
        if not visibility.visible:
            decisions.append(SelectionDecision(row.source, False, visibility.reason))
            continue
        if intent.secondary_window_days is not None and row.window_days != intent.secondary_window_days:
            decisions.append(SelectionDecision(row.source, False, "outside instructed review window"))
            continue
        by_window.setdefault(row.window_days, []).append(row)
    if not by_window:
        return ReportSelection(delivery.delivery_id, "missing", None, None, tuple(decisions),
                               "no visible secondary report for requested metric and window")
    if len(by_window) != 1:
        decisions.extend(SelectionDecision(row.source, False, "unresolved secondary review window")
                         for rows in by_window.values() for row in rows)
        return ReportSelection(delivery.delivery_id, "ambiguous", None, None, tuple(decisions),
                               "multiple visible secondary review windows")
    window, rows = next(iter(by_window.items()))
    # Recency applies within the selected metric/window. A pending newest row is never backfilled.
    note = "explicit latest published audit" if intent.latest_secondary_published else "latest compatible publication"
    return _latest(rows, delivery.delivery_id, decisions, str(window), note)


def select_snapshots(evidence: CaseEvidence, intent: SnapshotIntent,
                     judgments: tuple[DefinitionJudgment, ...]) -> SelectedEvidence:
    by_definition: dict[str | None, DefinitionJudgment] = {}
    for judgment in judgments:
        if judgment.brief_sha256 != evidence.brief.sha256:
            raise ValueError("definition judgment is for a different brief")
        if judgment.definition in by_definition:
            raise ValueError("duplicate definition judgment")
        by_definition[judgment.definition] = judgment
    selected: list[SelectedDelivery] = []
    excluded: list[SelectionDecision] = []
    for delivery in evidence.deliveries:
        visibility = visible_as_of(delivery, evidence.request.as_of)
        if not visibility.visible:
            excluded.append(SelectionDecision(delivery.source, False, visibility.reason))
            continue
        local = intent
        values = {}
        problem = None
        for hint in intent.hints:
            if not hint.target.matches((delivery.scope_id, delivery.ad_id)):
                continue
            if not snapshot_supported(evidence, hint):
                problem = "snapshot hint has unsupported source, units, or applicability"
                break
            if hint.kind in values and values[hint.kind] != hint.value:
                problem = "conflicting applicable snapshot hints"
                break
            values[hint.kind] = hint.value
        if problem:
            decisions = tuple(SelectionDecision(row.source, False, problem)
                              for row in (*evidence.outcomes, *evidence.secondary)
                              if row.delivery_id == delivery.delivery_id)
            rejected = ReportSelection(delivery.delivery_id, "needs_review", None, None, decisions, problem)
            selected.append(SelectedDelivery(delivery, rejected, rejected))
            continue
        local = replace(local, primary_series_key=values.get("primary_series", local.primary_series_key),
                        secondary_window_days=int(values["secondary_window"]) if "secondary_window" in values
                        else local.secondary_window_days,
                        latest_secondary_published=local.latest_secondary_published or "latest_secondary" in values)
        selected.append(SelectedDelivery(delivery, _primary(delivery, evidence, by_definition, local),
                                         _secondary(delivery, evidence, local)))
    return SelectedEvidence(tuple(selected), tuple(excluded))
