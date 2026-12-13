"""Read the release as typed, source-addressable evidence without changing it."""

from __future__ import annotations

import csv
import hashlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path


DATASET = Path(__file__).resolve().parents[1] / "dataset"


@dataclass(frozen=True)
class Source:
    path: str
    table: str | None
    source_id: str
    row_key: str | None = None


@dataclass(frozen=True)
class Request:
    case_id: str
    campaign_id: str
    question: str
    as_of: date
    decision_deadline: date
    budget_usd: Decimal
    objective: str
    success_event: str
    outcome_value_usd: Decimal | None
    incentive_cost_usd: Decimal | None
    secondary_metric: str
    secondary_operator: str
    secondary_limit_pct: Decimal
    source: Source


@dataclass(frozen=True)
class Brief:
    campaign_id: str
    text: str
    sha256: str
    source: Source


@dataclass(frozen=True)
class Scope:
    scope_id: str
    case_id: str | None
    country: str | None
    region: str | None
    audience: str | None
    platform: str | None
    channel: str | None
    device: str | None
    os: str | None
    language: str | None
    age_band: str | None
    eligible: bool | None
    max_spend_usd: Decimal | None
    source: Source


@dataclass(frozen=True)
class Ad:
    ad_id: str
    campaign_id: str | None
    ad_copy: str | None
    cta: str | None
    media_path: str | None
    ad_source: str
    brand: str | None
    source: Source


@dataclass(frozen=True)
class Delivery:
    delivery_id: str
    scope_id: str
    delivery_date: date
    impressions: int | None
    clicks: int | None
    interactions: int | None
    video_starts: int | None
    spend_usd: Decimal
    ad_id: str
    source: Source


@dataclass(frozen=True)
class OutcomeReport:
    report_id: str
    delivery_id: str
    event: str
    stage: str
    count: int | None
    reported_on: date
    settles_on: date | None
    measurement_definition: str | None
    source: Source


@dataclass(frozen=True)
class SecondaryReport:
    report_id: str
    delivery_id: str
    metric: str
    numerator: int | None
    denominator: int | None
    window_days: int | None
    reported_on: date
    settles_on: date | None
    source: Source


@dataclass(frozen=True)
class AdLimit:
    limit_id: str
    scope_id: str
    ad_id: str
    max_spend_usd: Decimal | None
    remaining_capacity: int | None
    effective_on: date
    reported_on: date
    reason: str | None
    source: Source


@dataclass(frozen=True)
class DatedLimitTerm:
    """A sourced, caller-extracted cap revision admitted by the shared cutoff."""

    effective_on: date
    reported_on: date
    source: Source


@dataclass(frozen=True)
class ComparisonArm:
    comparison_id: str
    arm_id: str
    delivery_id: str
    assignment_method: str | None
    changed_element: str | None
    held_fixed: str | None
    reported_on: date
    source: Source


@dataclass(frozen=True)
class VideoSegment:
    segment_report_id: str
    delivery_id: str
    segment_start_ms: int
    segment_end_ms: int
    playbacks_at_start: int | None
    playbacks_at_end: int | None
    cta_clicks: int | None
    reported_on: date
    source: Source


@dataclass(frozen=True)
class CaseEvidence:
    request: Request
    brief: Brief
    scopes: tuple[Scope, ...]
    ads: tuple[Ad, ...]
    deliveries: tuple[Delivery, ...]
    outcomes: tuple[OutcomeReport, ...]
    secondary: tuple[SecondaryReport, ...]
    ad_limits: tuple[AdLimit, ...]
    comparisons: tuple[ComparisonArm, ...]
    video_segments: tuple[VideoSegment, ...]


def _day(value: str | None, *, optional: bool = False) -> date | None:
    if value is None:
        if optional:
            return None
        raise ValueError("missing required source date")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError(f"invalid source date: {value!r}")
    return date.fromisoformat(value)


def _money(value: object, *, optional: bool = False) -> Decimal | None:
    if value is None or value == "":
        if optional:
            return None
        raise ValueError("missing required monetary value")
    return Decimal(str(value))


def read_requests(path: Path = DATASET / "marketing_requests.csv") -> tuple[Request, ...]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = tuple(csv.DictReader(stream))
    requests = tuple(
        Request(
            case_id=row["case_id"], campaign_id=row["campaign_id"], question=row["question"],
            as_of=_day(row["as_of"]), decision_deadline=_day(row["decision_deadline"]),
            budget_usd=_money(row["budget_usd"]), objective=row["objective"],
            success_event=row["success_event"], outcome_value_usd=_money(row["outcome_value_usd"], optional=True),
            incentive_cost_usd=_money(row["incentive_cost_usd"], optional=True),
            secondary_metric=row["secondary_metric"], secondary_operator=row["secondary_operator"],
            secondary_limit_pct=_money(row["secondary_limit_pct"]),
            source=Source(path.name, None, row["case_id"]),
        ) for row in rows
    )
    if len({request.case_id for request in requests}) != len(requests):
        raise ValueError("duplicate case ID in requests")
    return requests


class DatasetReader:
    """Parameterised lookups over read-only SQLite connections; owns no writable DB."""

    _TABLES = (
        "case_scopes", "ads", "delivery_report", "outcome_reports", "secondary_reports",
        "ad_limits", "ab_tests", "video_segment_metrics",
    )

    def __init__(self, dataset: Path = DATASET):
        self.dataset = Path(dataset)
        self._connections: dict[str, sqlite3.Connection] = {}
        self._brief_paths: dict[str, Path] | None = None

    def __enter__(self) -> DatasetReader:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        for connection in self._connections.values():
            connection.close()
        self._connections.clear()

    def _connection(self, table: str) -> sqlite3.Connection:
        if table not in self._TABLES:
            raise ValueError(f"unrecognised evidence table: {table}")
        if table not in self._connections:
            path = (self.dataset / f"{table}.sqlite").resolve()
            connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            self._connections[table] = connection
        return self._connections[table]

    def _rows(self, table: str, query: str, args: tuple[str, ...]) -> tuple[sqlite3.Row, ...]:
        return tuple(self._connection(table).execute(query, args))

    def _source(self, table: str, source_id: str, row_key: str | None = None) -> Source:
        return Source(f"{table}.sqlite", table, source_id, row_key)

    def load_brief(self, campaign_id: str) -> Brief:
        if self._brief_paths is None:
            paths: dict[str, Path] = {}
            for path in (self.dataset / "campaign_briefs").glob("*.md"):
                text = path.read_text(encoding="utf-8")
                match = re.search(r"\*\*Campaign ID\*\*\s*`([^`]+)`", text)
                if match is None or match.group(1) in paths:
                    raise ValueError(f"missing or duplicate campaign ID in {path}")
                paths[match.group(1)] = path
            self._brief_paths = paths
        path = self._brief_paths[campaign_id]
        raw = path.read_bytes()
        return Brief(campaign_id, raw.decode("utf-8"), hashlib.sha256(raw).hexdigest(),
                     Source(path.relative_to(self.dataset).as_posix(), None, campaign_id))

    def _load_ads(self, campaign_id: str, delivered_ad_ids: tuple[str, ...]) -> tuple[Ad, ...]:
        if delivered_ad_ids:
            marks = ",".join("?" for _ in delivered_ad_ids)
            query = f"SELECT * FROM ads WHERE campaign_id=? OR ad_id IN ({marks}) ORDER BY ad_id"
        else:
            query = "SELECT * FROM ads WHERE campaign_id=? ORDER BY ad_id"
        return tuple(Ad(r["ad_id"], r["campaign_id"], r["ad_copy"], r["cta"], r["media_path"],
                        r["ad_source"], r["brand"], self._source("ads", r["ad_id"]))
                     for r in self._rows("ads", query, (campaign_id,) + delivered_ad_ids))

    def load_case(self, request: Request) -> CaseEvidence:
        case = (request.case_id,)
        scope_rows = self._rows("case_scopes", "SELECT * FROM case_scopes WHERE case_id=? ORDER BY scope_id", case)
        scopes = tuple(Scope(r["scope_id"], r["case_id"], r["country"], r["region"], r["audience"],
                             r["platform"], r["channel"], r["device"], r["os"], r["language"],
                             r["age_band"], None if r["eligible"] is None else bool(r["eligible"]),
                             _money(r["max_spend_usd"], optional=True),
                             self._source("case_scopes", r["scope_id"])) for r in scope_rows)
        scope_ids = tuple(scope.scope_id for scope in scopes)
        if not scope_ids:
            return CaseEvidence(request, self.load_brief(request.campaign_id), (),
                                self._load_ads(request.campaign_id, ()), (), (), (), (), (), ())
        placeholders = ",".join("?" for _ in scope_ids)
        delivery_rows = self._rows("delivery_report", f"SELECT * FROM delivery_report WHERE scope_id IN ({placeholders}) ORDER BY delivery_id", scope_ids)
        deliveries = tuple(Delivery(r["delivery_id"], r["scope_id"], _day(r["delivery_date"]),
                                    r["impressions"], r["clicks"], r["interactions"], r["video_starts"],
                                    _money(r["spend_usd"]), r["ad_id"], self._source("delivery_report", r["delivery_id"]))
                           for r in delivery_rows)
        ad_ids = tuple(sorted({delivery.ad_id for delivery in deliveries}))
        ads = self._load_ads(request.campaign_id, ad_ids)
        delivery_ids = tuple(delivery.delivery_id for delivery in deliveries)
        outcomes: tuple[OutcomeReport, ...] = ()
        secondary: tuple[SecondaryReport, ...] = ()
        comparisons: tuple[ComparisonArm, ...] = ()
        videos: tuple[VideoSegment, ...] = ()
        if delivery_ids:
            marks = ",".join("?" for _ in delivery_ids)
            outcomes = tuple(OutcomeReport(r["report_id"], r["delivery_id"], r["event"], r["stage"],
                                           r["count"], _day(r["reported_on"]), _day(r["settles_on"], optional=True),
                                           r["measurement_definition"], self._source("outcome_reports", r["report_id"]))
                             for r in self._rows("outcome_reports", f"SELECT * FROM outcome_reports WHERE delivery_id IN ({marks}) ORDER BY delivery_id, reported_on, report_id", delivery_ids))
            secondary = tuple(SecondaryReport(r["report_id"], r["delivery_id"], r["metric"], r["numerator"],
                                              r["denominator"], r["window_days"], _day(r["reported_on"]),
                                              _day(r["settles_on"], optional=True), self._source("secondary_reports", r["report_id"]))
                              for r in self._rows("secondary_reports", f"SELECT * FROM secondary_reports WHERE delivery_id IN ({marks}) ORDER BY delivery_id, reported_on, report_id", delivery_ids))
            comparisons = tuple(ComparisonArm(r["comparison_id"], r["arm_id"], r["delivery_id"],
                                              r["assignment_method"], r["changed_element"], r["held_fixed"],
                                              _day(r["reported_on"]), self._source("ab_tests", r["comparison_id"],
                                                                                  f"{r['arm_id']}:{r['delivery_id']}"))
                                for r in self._rows("ab_tests", f"SELECT * FROM ab_tests WHERE delivery_id IN ({marks}) ORDER BY comparison_id, arm_id, delivery_id", delivery_ids))
            videos = tuple(VideoSegment(r["segment_report_id"], r["delivery_id"], r["segment_start_ms"],
                                        r["segment_end_ms"], r["playbacks_at_start"], r["playbacks_at_end"],
                                        r["cta_clicks"], _day(r["reported_on"]),
                                        self._source("video_segment_metrics", r["segment_report_id"]))
                           for r in self._rows("video_segment_metrics", f"SELECT * FROM video_segment_metrics WHERE delivery_id IN ({marks}) ORDER BY segment_report_id", delivery_ids))
        limits = tuple(AdLimit(r["limit_id"], r["scope_id"], r["ad_id"],
                               _money(r["max_spend_usd"], optional=True), r["remaining_capacity"],
                               _day(r["effective_on"]), _day(r["reported_on"]), r["reason"],
                               self._source("ad_limits", r["limit_id"]))
                       for r in self._rows("ad_limits", f"SELECT * FROM ad_limits WHERE scope_id IN ({placeholders}) ORDER BY scope_id, ad_id, effective_on, reported_on, limit_id", scope_ids))
        return CaseEvidence(request, self.load_brief(request.campaign_id), scopes, ads, deliveries,
                            outcomes, secondary, limits, comparisons, videos)


@dataclass(frozen=True)
class Visibility:
    visible: bool
    reason: str


def visible_as_of(record: Delivery | OutcomeReport | SecondaryReport | AdLimit | DatedLimitTerm | ComparisonArm | VideoSegment,
                  as_of: date) -> Visibility:
    """The only historical admission predicate; equality is visible."""
    if isinstance(record, Delivery):
        dates = (("delivery_date", record.delivery_date),)
    elif isinstance(record, (AdLimit, DatedLimitTerm)):
        dates = (("reported_on", record.reported_on), ("effective_on", record.effective_on))
    elif isinstance(record, (OutcomeReport, SecondaryReport, ComparisonArm, VideoSegment)):
        dates = (("reported_on", record.reported_on),)
    else:
        raise TypeError(f"undated or unsupported record: {type(record).__name__}")
    if type(as_of) is not date:
        raise TypeError("as_of must be a date")
    for label, value in dates:
        if type(value) is not date:
            raise ValueError(f"missing or invalid {label} on {record.source.source_id}")
        if value > as_of:
            return Visibility(False, f"{label} after as_of")
    return Visibility(True, "visible at as_of")


def current_ad_limits(evidence: CaseEvidence):
    """Keep every equally current revision so conflicting terms stay visible."""
    grouped = {}
    for row in evidence.ad_limits:
        if visible_as_of(row, evidence.request.as_of).visible:
            grouped.setdefault((row.scope_id, row.ad_id), []).append(row)
    for placement, rows in grouped.items():
        revision = max((row.effective_on, row.reported_on) for row in rows)
        yield placement, tuple(row for row in rows if (row.effective_on, row.reported_on) == revision)


@dataclass(frozen=True)
class Assignment:
    arm: ComparisonArm
    scope_id: str
    ad_id: str
    complete: bool


def visible_assignments(evidence: CaseEvidence) -> tuple[Assignment, ...]:
    """Resolve membership separately from whether either arm has settled results."""
    cutoff = evidence.request.as_of
    deliveries = {row.delivery_id: row for row in evidence.deliveries if visible_as_of(row, cutoff).visible}
    groups = {}
    for row in evidence.comparisons:
        if visible_as_of(row, cutoff).visible:
            groups.setdefault(row.comparison_id, []).append(row)
    result = []
    for rows in groups.values():
        complete = (len(rows) >= 2 and len({r.arm_id for r in rows}) == len(rows)
                    and len({r.delivery_id for r in rows}) == len(rows)
                    and all(r.delivery_id in deliveries for r in rows))
        for row in rows:
            delivery = deliveries.get(row.delivery_id)
            if delivery:
                result.append(Assignment(row, delivery.scope_id, delivery.ad_id, complete))
    return tuple(result)
