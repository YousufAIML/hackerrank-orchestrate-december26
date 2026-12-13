"""Validate model-proposed semantic mappings against a cutoff-correct record catalog.

Models supply the language judgment. Code checks spans, typed fields, witnesses,
joins and uniqueness; support IDs never narrow the candidate search by themselves.
"""
from dataclasses import asdict, dataclass
import re

from data import visible_as_of, visible_assignments
from citations import SourceSpan, resolve_citation
from model import ModelCallError


@dataclass(frozen=True)
class FieldMatch:
    field: str
    value: str
    source_id: str
    quote: str


@dataclass(frozen=True)
class RecordMapping:
    mapping_id: str
    kind: str
    source_id: str
    quote: str
    criteria: tuple[FieldMatch, ...]
    record_ids: tuple[str, ...]
    judgment: str = "matching"


@dataclass(frozen=True)
class MappingResolution:
    mapping: RecordMapping
    candidate_ids: tuple[str, ...]
    reason: str | None
    spans: tuple[SourceSpan, ...] = ()


# Only these catalog selectors have equivalent request columns.
REQUEST_FIELDS = {"campaign_id": "campaign_id", "event": "success_event", "metric": "secondary_metric"}


def mapping_spans(evidence, mapping):
    selector = {"case": "campaign_id", "event": "event", "metric": "metric"}.get(mapping.kind)
    fields = (REQUEST_FIELDS[selector],) if selector else ()
    span = resolve_citation(evidence, mapping.source_id, mapping.quote, fields=fields)
    if span.fields and not any(c.field == selector and c.value == getattr(evidence.request, fields[0])
                               for c in mapping.criteria):
        raise ModelCallError("structured mapping lacks its matching selector: " + mapping.mapping_id)
    yield span
    for criterion in mapping.criteria:
        if criterion.field == "comparison_arm" and criterion.source_id not in (
                evidence.request.source.source_id, evidence.brief.source.source_id):
            span = resolve_citation(evidence, criterion.source_id, criterion.quote, fields=("comparison_arm",))
            if criterion.value != criterion.source_id + "/" + span.text:
                raise ModelCallError("comparison selector differs from its cited arm")
            yield span
            continue
        field = REQUEST_FIELDS.get(criterion.field)
        span = resolve_citation(evidence, criterion.source_id, criterion.quote,
                                fields=(field,) if field else ())
        if span.fields and criterion.value != getattr(evidence.request, field):
            raise ModelCallError("selector differs from cited CSV field: " + field)
        yield span


def record_catalog(evidence):
    records = []
    admitted_deliveries = {row.delivery_id for row in evidence.deliveries
                           if visible_as_of(row, evidence.request.as_of).visible}
    for kind, rows in (("scope", evidence.scopes), ("ad", evidence.ads),
                       ("delivery", evidence.deliveries), ("outcome", evidence.outcomes),
                       ("secondary", evidence.secondary), ("limit", evidence.ad_limits),
                       ("video_segment", evidence.video_segments)):
        for row in rows:
            if kind not in ("scope", "ad") and not visible_as_of(row, evidence.request.as_of).visible:
                continue
            if kind in ("outcome", "secondary", "video_segment") and row.delivery_id not in admitted_deliveries:
                continue
            records.append({"kind": kind, "record_id": row.source.source_id, "fields": asdict(row)})
    for assignment in visible_assignments(evidence):
        records.append({"kind": "comparison_assignment", "record_id": assignment.arm.comparison_id,
                        "fields": asdict(assignment)})
    return records


def _views(evidence, kind):
    """field -> [(actual value, source ID)]; retain all candidates, including ineligible scopes."""
    visible_deliveries = [row for row in evidence.deliveries if visible_as_of(row, evidence.request.as_of).visible]
    admitted = {row.delivery_id for row in visible_deliveries}
    outcomes = [row for row in evidence.outcomes if row.delivery_id in admitted and
                visible_as_of(row, evidence.request.as_of).visible]
    secondary = [row for row in evidence.secondary if row.delivery_id in admitted and
                 visible_as_of(row, evidence.request.as_of).visible]
    views = {}
    def add(key, field, value, source):
        if value is not None:
            views.setdefault(key, {}).setdefault(field, []).append((str(value), source))
    if kind in ("scope", "ad"):
        rows = evidence.scopes if kind == "scope" else [row for row in evidence.ads
            if row.campaign_id == evidence.request.campaign_id and row.ad_source == "campaign" and
            any(delivery.ad_id == row.ad_id for delivery in visible_deliveries)]
        allowed = (("scope_id", "country", "region", "audience", "channel", "language", "age_band")
                   if kind == "scope" else ("ad_id", "ad_copy", "cta", "media_path", "brand"))
        for row in rows:
            key = row.scope_id if kind == "scope" else row.ad_id
            for field in allowed:
                add(key, field, getattr(row, field), row.source.source_id)
            if kind == "ad":
                media = (row.media_path or "").lower()
                add(key, "media_type", "video" if media.endswith((".mp4", ".mov")) else
                    "image" if media else "text", row.source.source_id)
            for delivery in visible_deliveries:
                if (delivery.scope_id if kind == "scope" else delivery.ad_id) != key:
                    continue
                add(key, "delivery_id", delivery.delivery_id, delivery.source.source_id)
                reports = [report for report in outcomes if report.delivery_id == delivery.delivery_id and
                           report.event == evidence.request.success_event and report.stage == "outcome"]
                for report in reports:
                    add(key, "outcome_count", report.count, report.source.source_id)
                    if report.count is None:
                        add(key, "qualification_history", "previously_pending", report.source.source_id)
                if reports:
                    latest = max(report.reported_on for report in reports)
                    for report in reports:
                        if report.reported_on == latest:
                            add(key, "primary_state", "pending" if report.count is None else "confirmed",
                                report.source.source_id)
        if kind == "ad":
            for assignment in visible_assignments(evidence):
                if assignment.complete and assignment.ad_id in views:
                    arm = assignment.arm
                    add(assignment.ad_id, "comparison_arm", arm.comparison_id + "/" + arm.arm_id,
                        arm.comparison_id)
    elif kind == "event":
        for row in outcomes:
            if row.stage == "outcome":
                for field in ("event", "measurement_definition"):
                    add(row.event, field, getattr(row, field), row.source.source_id)
    elif kind == "metric":
        for row in secondary:
            for field in ("metric", "window_days"):
                add(row.metric, field, getattr(row, field), row.source.source_id)
    elif kind == "case":
        request = evidence.request
        if request.source.source_id == request.case_id:
            add(request.case_id, "campaign_id", request.campaign_id, request.source.source_id)
        if evidence.brief.campaign_id == request.campaign_id:
            add(request.case_id, "campaign_id", evidence.brief.campaign_id, evidence.brief.source.source_id)
    return views


def mapping_catalog(evidence):
    """Expose supported joins/derived selectors so the model does not invent field names."""
    return {kind: _views(evidence, kind) for kind in ("scope", "ad", "event", "metric", "case")}


def resolve_mapping(evidence, mapping):
    spans = tuple(mapping_spans(evidence, mapping))
    views = _views(evidence, mapping.kind)
    if not mapping.mapping_id or not views:
        raise ModelCallError("mapping has no applicable record domain")
    known = {row["record_id"] for row in record_catalog(evidence)} | {evidence.brief.source.source_id}
    if (mapping.kind == "case" and evidence.request.source.source_id == evidence.request.case_id and
            any(c.field == "campaign_id" and c.value == evidence.request.campaign_id
                for c in mapping.criteria)):
        known.add(evidence.request.source.source_id)
    if not mapping.record_ids or not set(mapping.record_ids) <= known:
        raise ModelCallError("mapping missing or unknown/future supporting record IDs: " + mapping.mapping_id)
    for criterion in mapping.criteria:
        if not any(criterion.field in fields for fields in views.values()):
            raise ModelCallError("unsupported mapping field: " + criterion.field)
        if criterion.field.endswith("_id") and not re.search(
                rf"(?<![\w-]){re.escape(criterion.value)}(?![\w-])", criterion.quote):
            raise ModelCallError("an internal-ID selector requires an explicit source reference")
        markets = {str(scope.region).casefold() for scope in evidence.scopes if scope.region}
        if criterion.quote.strip().casefold() in markets and criterion.field not in ("region", "country"):
            raise ModelCallError("market name alone does not substantiate another discriminator: " + criterion.field)
        if criterion.field == "outcome_count" and not number_in_span(criterion.quote, criterion.value):
            raise ModelCallError("mapping outcome count absent from source span")
    candidates = tuple(sorted(key for key, fields in views.items() if all(
        any(value == criterion.value for value, _ in fields.get(criterion.field, ()))
        for criterion in mapping.criteria)))
    if not candidates:
        return MappingResolution(mapping, (), "no existing records match description: " + mapping.mapping_id, spans)
    for criterion in mapping.criteria:
        if criterion.field == "comparison_arm":
            joins = [a.arm for a in visible_assignments(evidence) if a.complete and a.ad_id in candidates and
                     a.arm.comparison_id + "/" + a.arm.arm_id == criterion.value]
            if len(joins) != 1 or not {joins[0].comparison_id, joins[0].delivery_id} <= set(mapping.record_ids):
                raise ModelCallError("comparison arm requires its assignment and delivery witnesses")
    related = {source for key in candidates for values in views[key].values() for _, source in values}
    if not set(mapping.record_ids) <= related:
        raise ModelCallError("mapping cites records outside the resolved entity: " + mapping.mapping_id)
    # Metadata such as eligibility and the requested selection cannot break a language ambiguity.
    if len(candidates) != 1:
        return MappingResolution(mapping, candidates,
                                 "ambiguous " + mapping.kind + " mapping: " + ", ".join(candidates), spans)
    fields = views[candidates[0]]
    for criterion in mapping.criteria:
        if not any(value == criterion.value and source in mapping.record_ids
                   for value, source in fields.get(criterion.field, ())):
            raise ModelCallError("mapping lacks field witness: " + mapping.mapping_id + "." + criterion.field)
    reason = None if mapping.judgment == "matching" else "semantic mapping uncertain: " + mapping.mapping_id
    return MappingResolution(mapping, candidates, reason, spans)


def parse_mappings(value, evidence):
    mappings = tuple(RecordMapping(item["mapping_id"], item["kind"], item["citation"]["source_id"],
        item["citation"]["quote"], tuple(FieldMatch(c["field"], c["value"], c["citation"]["source_id"],
        c["citation"]["quote"]) for c in item["criteria"]), tuple(item["record_ids"]), item["judgment"])
        for item in value)
    if len({item.mapping_id for item in mappings}) != len(mappings):
        raise ModelCallError("duplicate record mapping ID")
    return tuple(resolve_mapping(evidence, item) for item in mappings)


def bind_mappings(mappings, item, request):
    """Bind each target and its semantic subject without narrowing any candidate set."""
    target = item["target"]
    expected = ({"case": request.case_id} if target["kind"] == "case" else
                {"scope": target["scope_id"]})
    if target["kind"] == "placement":
        expected["ad"] = target["ad_id"]
    if "event" in item:
        expected["event"] = item["event"]
    if "metric" in item:
        expected["event" if item["kind"] == "primary_series" else "metric"] = item["metric"]

    refs = target.get("mapping_ids")
    if refs is None and item.get("attachment"):
        link = item["attachment"]
        refs = [*link["target_mapping_ids"], link["metric_mapping_id"]]
    if refs is not None:
        by_id = {r.mapping.mapping_id: r for r in mappings}
        if len(refs) != len(set(refs)) or not set(refs) <= by_id.keys():
            raise ModelCallError("duplicate or unknown mapping reference")
        pool = [by_id[key] for key in refs]
        if sorted(r.mapping.kind for r in pool) != sorted(expected):
            raise ModelCallError("mapping references do not match target and subject kinds")
    else:
        # Older drafts omitted refs. Never choose by order, certainty or eligibility.
        pool = mappings
    selected = []
    for kind, requested in expected.items():
        matches = [r for r in pool if r.mapping.kind == kind and requested in r.candidate_ids]
        if len(matches) != 1:
            raise ModelCallError(f"{kind} {requested} requires one supporting mapping reference, "
                                 f"found {[r.mapping.mapping_id for r in matches]}")
        selected.append(matches[0])
    return tuple(selected)


def cited_number(quote, value, unit):
    """Only a small quantity normalizer; semantic attachment is supplied by the model."""
    words = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
             "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "fourteen": 14}
    cleaned = re.sub(r"\$\s*\d+(?:\.\d+)?", "[currency]", quote)
    for token in re.findall(r"\b\d+\b|\b[a-z]+\b", cleaned.lower()):
        number = int(token) if token.isdecimal() else words.get(token)
        if number != value:
            continue
        if unit == "days" and re.search(rf"\b{token}(?:-|\s+)days?\b", cleaned, re.I):
            return True
        if unit == "outcomes" and re.search(rf"\b{token}\s+(?:confirmed\s+)?outcomes\b", cleaned, re.I):
            return True
    return False


def number_in_span(quote, value):
    words = {"zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
             "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10"}
    cleaned = re.sub(r"\$\s*\d+(?:\.\d+)?", "[currency]", quote).lower()
    return any(words.get(token, token) == value for token in re.findall(r"\b\d+\b|\b[a-z]+\b", cleaned))
