"""Narrow, source-checked arithmetic for explicitly requested audit scenarios."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from data import CaseEvidence, current_ad_limits, visible_as_of
from metrics import display_half_even, sum_decimal_exact


@dataclass(frozen=True)
class PartialAuditScenario:
    report_id: str
    cohort: int
    adjudicated: int
    unresolved: int
    observed_failures: int
    best_pct: Fraction
    worst_pct: Fraction
    additional_tolerable: int


@dataclass(frozen=True)
class VideoSegmentContrast:
    opening_report_id: str
    later_report_id: str
    opening_clicks: int
    opening_playbacks: int
    later_clicks: int
    later_playbacks: int
    opening_per_100: Fraction
    later_per_100: Fraction


def video_segment_requested(question: str) -> bool:
    return bool(re.search(r"CTA clicks per 100 playbacks", question, re.I)
                and re.search(r"opening|start", question, re.I)
                and re.search(r"later", question, re.I))


def video_segment_contrast(evidence: CaseEvidence, reviews) -> VideoSegmentContrast | None:
    """Use inspected frame-to-segment joins; rates use each segment's own playback base."""
    if not video_segment_requested(evidence.request.question):
        return None
    segments = {row.segment_report_id: row for row in evidence.video_segments
                if visible_as_of(row, evidence.request.as_of).visible and row.playbacks_at_start > 0}
    observed = [(observation, segments[observation.source_id])
                for review in reviews for observation in review.observations
                if observation.frame_id and observation.source_id in segments]
    if not observed:
        return None
    opening = min((row for _, row in observed), key=lambda row: row.segment_start_ms)
    later = {row.segment_report_id: row for observation, row in observed
             if row.delivery_id == opening.delivery_id and row.segment_start_ms > opening.segment_start_ms
             and re.search(r"selector", observation.description, re.I)}
    if len(later) != 1:
        return None
    selected = next(iter(later.values()))
    return VideoSegmentContrast(opening.segment_report_id, selected.segment_report_id,
                                opening.cta_clicks, opening.playbacks_at_start,
                                selected.cta_clicks, selected.playbacks_at_start,
                                Fraction(100 * opening.cta_clicks, opening.playbacks_at_start),
                                Fraction(100 * selected.cta_clicks, selected.playbacks_at_start))


def partial_audit_requested(question: str) -> bool:
    return bool(re.search(r"best-?\s*and\s*worst-case|best-case.*worst-case", question, re.I)
                and re.search(r"unresolved|pending", question, re.I))


def partial_audit_scenario(evidence: CaseEvidence, plan) -> PartialAuditScenario | None:
    """Compute a fixed-cohort bound; a pending report remains ineligible for funding."""
    question = evidence.request.question
    if not partial_audit_requested(question):
        return None
    cohort_match = re.search(r"fixed\s+(\d+)-\w+\s+cohort", question, re.I)
    progress = re.search(r"(\d+)\s+have been adjudicated and\s+(\d+|one|two|three|four|five)\s+are unresolved", question, re.I)
    observed = re.search(r"(\d+)\s+misroutes?\s+among the\s+(\d+)\s+adjudicated", question, re.I)
    stable = re.search(r"each unresolved\s+\w+\s+can add at most one misroute", question, re.I)
    denominator = re.search(r"denominator stays\s+(\d+)", question, re.I)
    if not all((cohort_match, progress, observed, stable, denominator)):
        return None
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
    cohort = int(cohort_match[1])
    adjudicated = int(progress[1])
    unresolved = words.get(progress[2].lower()) if not progress[2].isdigit() else int(progress[2])
    failures = int(observed[1])
    if (cohort <= 0 or unresolved is None or adjudicated + unresolved != cohort
            or int(denominator[1]) != cohort or int(observed[2]) != adjudicated
            or failures > adjudicated or evidence.request.secondary_operator != "<="):
        return None
    pending = []
    for candidate in plan.candidates:
        if not any(scope.scope_id == candidate.placement[0] and scope.eligible for scope in evidence.scopes):
            continue
        for fact in candidate.facts:
            if (fact.secondary_status == "pending" and fact.secondary_denominator == cohort
                    and fact.secondary_numerator is None and len(fact.secondary_source_ids) == 1):
                pending.append(fact.secondary_source_ids[0])
    if len(pending) != 1:
        return None
    maximum = Fraction(evidence.request.secondary_limit_pct) * cohort / 100
    tolerable = max(0, maximum.numerator // maximum.denominator - failures)
    return PartialAuditScenario(pending[0], cohort, adjudicated, unresolved, failures,
                                Fraction(100 * failures, cohort),
                                Fraction(100 * (failures + unresolved), cohort), tolerable)


@dataclass(frozen=True)
class ScenarioStatement:
    text: str
    source_ids: tuple[str, ...]


def requested_scenarios(evidence: CaseEvidence, plan, proposal=None) -> tuple[ScenarioStatement, ...]:
    """Describe explicit question arithmetic from already selected, separately gated facts."""
    request = evidence.request
    question = request.question.lower()
    funded = {allocation.placement for allocation in plan.allocations}
    selected = [(candidate, candidate.facts[0]) for candidate in plan.candidates
                if candidate.placement in funded and len(candidate.facts) == 1]
    result: list[ScenarioStatement] = []

    def add(text, *sources):
        result.append(ScenarioStatement(text, tuple(dict.fromkeys((request.case_id, *sources)))))

    if re.search(r"claims? per\s*\$100", question):
        for candidate, fact in selected:
            if fact.qualifying_count is not None and fact.spend_usd > 0:
                rate = Fraction(100 * fact.qualifying_count, 1) / Fraction(fact.spend_usd)
                add(f"{'/'.join(candidate.placement)} produced {display_half_even(rate)} confirmed "
                    f"claims per USD 100 of observed spend ({fact.qualifying_count} claims on "
                    f"USD {fact.spend_usd}).", *fact.primary_source_ids, *fact.delivery_ids)

    if ("one cost-per-download figure" in question and "two approved deliveries" in question
            and len(selected) == 2 and len({candidate.placement[1] for candidate, _ in selected}) == 1
            and len({candidate.placement[0] for candidate, _ in selected}) == 2
            and all(fact.qualifying_count is not None for _, fact in selected)):
        count = sum(fact.qualifying_count for _, fact in selected)
        spend = sum_decimal_exact(tuple(fact.spend_usd for _, fact in selected))
        if count > 0:
            add(f"Across the two approved, distinct-scope deliveries, {count} confirmed downloads "
                f"on USD {spend} observed spend cost USD {display_half_even(Fraction(spend) / count)} "
                "per download. Each market's funding gate remains separate.",
                *(source for _, fact in selected for source in (*fact.primary_source_ids, *fact.delivery_ids)))

    if ("combined historical" in question and "failure rate across" in question
            and len(selected) >= 2 and len({candidate.placement for candidate, _ in selected}) == len(selected)
            and all(fact.qualifying_count is not None and fact.secondary_numerator is not None
                    and fact.secondary_denominator is not None for _, fact in selected)):
        count = sum(fact.qualifying_count for _, fact in selected)
        numerator = sum(fact.secondary_numerator for _, fact in selected)
        denominator = sum(fact.secondary_denominator for _, fact in selected)
        if denominator > 0:
            add(f"The distinct funded cohorts have {count} confirmed outcomes in total and "
                f"{numerator} secondary failures among {denominator} reviews "
                f"({display_half_even(Fraction(100 * numerator, denominator))}%). "
                "Each placement was gated on its own confirmed result.",
                *(source for _, fact in selected for source in (*fact.primary_source_ids, *fact.secondary_source_ids)))

    if "net contribution per dollar" in question:
        for candidate, fact in selected:
            if fact.net_contribution_usd is not None and fact.spend_usd > 0:
                ratio = Fraction(fact.net_contribution_usd) / Fraction(fact.spend_usd)
                add(f"{'/'.join(candidate.placement)} returned USD {display_half_even(ratio)} "
                    f"net contribution per USD 1 of observed spend (USD {fact.net_contribution_usd} "
                    f"on USD {fact.spend_usd}).", *fact.primary_source_ids, *fact.delivery_ids)

    if "observed order starts" in question and "reached delivery" in question:
        for candidate, fact in selected:
            if len(fact.delivery_ids) != 1 or fact.qualifying_count is None:
                continue
            upstream = [row for row in evidence.outcomes if row.delivery_id == fact.delivery_ids[0]
                        and row.stage == "funnel" and row.count is not None
                        and visible_as_of(row, request.as_of).visible]
            if len(upstream) == 1 and upstream[0].count > 0 and fact.qualifying_count <= upstream[0].count:
                rate = Fraction(100 * fact.qualifying_count, upstream[0].count)
                add(f"{'/'.join(candidate.placement)} delivered {fact.qualifying_count} of "
                    f"{upstream[0].count} observed order starts ({display_half_even(rate)}%).",
                    upstream[0].report_id, *fact.primary_source_ids)

    if "percentage-point cushion" in question:
        for candidate, fact in selected:
            if fact.secondary_pct is not None:
                cushion = (Fraction(request.secondary_limit_pct) - fact.secondary_pct
                           if request.secondary_operator == "<=" else
                           fact.secondary_pct - Fraction(request.secondary_limit_pct))
                add(f"{'/'.join(candidate.placement)} has a "
                    f"{display_half_even(cushion)} percentage-point cushion against the "
                    f"{request.secondary_limit_pct}% limit.", *fact.secondary_source_ids)

    if "one of the currently verified" in question and "cohort size held fixed" in question:
        for candidate, fact in selected:
            if fact.secondary_numerator is not None and fact.secondary_denominator:
                changed = fact.secondary_numerator - 1
                if changed >= 0:
                    add(f"If one currently verified result failed with the cohort fixed, "
                        f"{'/'.join(candidate.placement)} would be {changed}/"
                        f"{fact.secondary_denominator}, or "
                        f"{display_half_even(Fraction(100 * changed, fact.secondary_denominator))}%.",
                        *fact.secondary_source_ids)

    if "second substitution" in question:
        for candidate, fact in selected:
            if fact.secondary_numerator == 1 and fact.secondary_denominator:
                add(f"A second substitution in {'/'.join(candidate.placement)} would be "
                    f"2/{fact.secondary_denominator} = "
                    f"{display_half_even(Fraction(200, fact.secondary_denominator))}%, "
                    f"against the {request.secondary_limit_pct}% limit.", *fact.secondary_source_ids)

    if "one credited order were reversed" in question:
        for candidate, fact in selected:
            if (fact.net_contribution_usd is not None and fact.qualifying_count
                    and fact.spend_usd is not None):
                loss = (Fraction(fact.net_contribution_usd) + Fraction(fact.spend_usd)) / fact.qualifying_count
                add(f"One reversed credited order in {'/'.join(candidate.placement)} "
                    f"would lower observed net contribution by USD {display_half_even(loss)}.",
                    *fact.primary_source_ids)

    if "unfinished" in question and "revisiting" in question:
        report_by_id = {row.report_id: row for row in evidence.secondary}
        for candidate in plan.candidates:
            if candidate.placement[0] not in {scope.scope_id for scope in evidence.scopes if scope.eligible}:
                continue
            for fact in candidate.facts:
                if fact.secondary_status == "pending" and len(fact.secondary_source_ids) == 1:
                    report = report_by_id.get(fact.secondary_source_ids[0])
                    if report is not None and report.settles_on is not None:
                        add(f"Pending audit {report.report_id} for {'/'.join(candidate.placement)} "
                            f"is due to settle on {report.settles_on.isoformat()}; funding still needs "
                            "a confirmed passing result.", report.report_id)

    if ("room" in question or "expand" in question) and (
            "finance released" in question or "new money" in question):
        by_cap = {}
        for debit in plan.cap_debits:
            by_cap[debit.cap_id] = debit.remaining_usd
        for candidate, _ in selected:
            applicable = [balance for cap_id, balance in by_cap.items()
                          if cap_id == "scope:" + candidate.placement[0]
                          or cap_id == "ad:" + ":".join(candidate.placement)]
            if applicable and min(applicable) > 0:
                add(f"{'/'.join(candidate.placement)} could take at most USD "
                    f"{min(applicable)} more under its currently debited caps if new budget arrives.",
                    candidate.placement[0])

    if "cap" in question:
        by_cap: dict[str, list[Decimal]] = {}
        for debit in plan.cap_debits:
            by_cap.setdefault(debit.cap_id, []).append(debit.amount_usd)
        scopes = {scope.scope_id: scope for scope in evidence.scopes}
        ad_limits = {"ad:" + ":".join(placement): revisions[0]
                     for placement, revisions in current_ad_limits(evidence) if len(revisions) == 1}
        for cap_id, amounts in sorted(by_cap.items()):
            if cap_id.startswith("scope:"):
                scope = scopes.get(cap_id.split(":", 1)[1])
                ceiling = scope.max_spend_usd if scope else None
                source = scope.scope_id if scope else None
            elif cap_id.startswith("ad:"):
                limit = ad_limits.get(cap_id)
                ceiling = limit.max_spend_usd if limit else None
                source = limit.limit_id if limit else None
            else:
                continue
            if ceiling is not None and source is not None:
                spent = sum_decimal_exact(tuple(amounts))
                add(f"{cap_id} debits USD {spent} once per funded placement against "
                    f"USD {ceiling} signed capacity; USD {ceiling - spent} remains.", source)

    if proposal and "estimated_cost_usd" in proposal and "room remains above" in question:
        cost = Decimal(str(proposal["estimated_cost_usd"]))
        spare = plan.unallocated_budget_usd - cost
        add(f"The proposed two-arm minimum costs USD {cost}; "
            + (f"USD {spare} remains above that minimum." if spare >= 0 else
               f"the balance falls short by USD {-spare}."),
            proposal.get("price_source_id") or request.case_id)

    return tuple(result)
