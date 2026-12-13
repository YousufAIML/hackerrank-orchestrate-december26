"""Small source-backed applicability rules shared by interpretation and planning."""
from dataclasses import dataclass
import re
from citations import supported_citation
from record_mappings import RecordMapping, resolve_mapping, cited_number
from instruction_support import (UnprovenInterpretation, SnapshotAttachment, unproven_policy_supported,
                                 snapshot_attachment_problem)


@dataclass(frozen=True)
class TextAuthority:
    source_id: str
    quote: str
    bindings: tuple[RecordMapping, ...] = ()
    fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class Target:
    kind: str
    scope_id: str | None = None
    ad_id: str | None = None
    bindings: tuple[RecordMapping, ...] = ()
    scope_candidates: tuple[str, ...] = ()
    ad_candidates: tuple[str, ...] = ()
    review_reason: str | None = None

    def matches(self, placement):
        return ((placement[0] in self.scope_candidates if self.scope_candidates else
                 self.scope_id is None or self.scope_id == placement[0]) and
                (placement[1] in self.ad_candidates if self.ad_candidates else
                 self.ad_id is None or self.ad_id == placement[1]))


def mentions(value, text):
    return bool(value and re.search(rf"(?<![\w-]){re.escape(value)}(?![\w-])", text))


def target_supported(evidence, target, quote):
    known = {(row.scope_id, row.ad_id) for row in evidence.deliveries}
    if target.bindings:
        resolved = [resolve_mapping(evidence, item) for item in target.bindings]
        scopes = [item for item in resolved if item.mapping.kind == "scope"]
        ads = [item for item in resolved if item.mapping.kind == "ad"]
        if target.kind == "case":
            return target.scope_id is None and target.ad_id is None and any(
                item.mapping.kind == "case" and item.candidate_ids == (evidence.request.case_id,)
                for item in resolved)
        if not scopes or any(target.scope_id not in item.candidate_ids for item in scopes if target.scope_id):
            return False
        if target.scope_candidates and set(target.scope_candidates) != set(scopes[0].candidate_ids):
            return False
        if target.kind == "placement" and (not ads or any(target.ad_id not in item.candidate_ids
                                                        for item in ads if target.ad_id)):
            return False
        if target.ad_candidates and (not ads or set(target.ad_candidates) != set(ads[0].candidate_ids)):
            return False
        return any(target.matches(key) for key in known)
    if target.kind == "case":
        return target.scope_id is None and target.ad_id is None and bool(re.search(
            r"\b(?:all (?:current )?placements|entire (?:current )?booking|case-wide|campaign-wide)\b",
            quote, re.I))
    if target.kind == "scope":
        return (target.scope_id is not None and target.ad_id is None and
                any(key[0] == target.scope_id for key in known) and mentions(target.scope_id, quote))
    return (target.kind == "placement" and (target.scope_id, target.ad_id) in known and
            mentions(target.scope_id, quote) and mentions(target.ad_id, quote))


def authority_supported(evidence, authority, target, *, fields=()):
    return (authority.fields in ((), fields) and
            supported_citation(evidence, authority.source_id, authority.quote, fields=authority.fields, target=target) and
            target_supported(evidence, target, authority.quote))


def bound_text(evidence, target, quote):
    if target.bindings and target_supported(evidence, target, quote):
        return quote
    return "\n".join(clause for clause in re.split(r"[;\n]|(?<=[.!?])\s+", quote)
                     if target_supported(evidence, target, clause))


@dataclass(frozen=True)
class CountMinimum:
    minimum: int
    event: str
    count_grain: str
    target: Target
    authority: TextAuthority
    condition: str = "all"
    unproven_interpretation: UnprovenInterpretation | None = None


def minimum_supported(evidence, rule):
    quote = bound_text(evidence, rule.target, rule.authority.quote)
    if re.search(r"\bunproven\b", quote, re.I) and (rule.condition != "unproven_option" or
                                                   not unproven_policy_supported(evidence, rule)):
        return False
    if rule.target.bindings:
        event = [resolve_mapping(evidence, item) for item in rule.target.bindings if item.kind == "event"]
        conditional = "unproven" in quote.lower()
        supported_condition = (rule.condition == "unproven_option" and unproven_policy_supported(evidence, rule)
                               if conditional else rule.condition == "all")
        return (type(rule.minimum) is int and rule.minimum >= 0 and rule.event == evidence.request.success_event and
                authority_supported(evidence, rule.authority, rule.target) and
                any(item.candidate_ids == (rule.event,) and not item.reason for item in event) and
                cited_number(quote, rule.minimum, "outcomes") and supported_condition)
    return (type(rule.minimum) is int and rule.minimum >= 0 and rule.count_grain in ("placement", "scope", "case") and
            rule.event == evidence.request.success_event and
            authority_supported(evidence, rule.authority, rule.target) and
            bool(re.search(rf"\b(?:at least|minimum(?: of)?)\s+{rule.minimum}\s+"
                           rf"(?:confirmed\s+)?qualifying\s+(?:{re.escape(rule.event)}|outcomes)\b",
                           quote, re.I)) and
            (rule.count_grain != "placement" or bool(re.search(r"\b(?:per|each) placement\b", quote, re.I))))


@dataclass(frozen=True)
class SourcedRestriction:
    target: Target
    purpose: str
    state: str
    reason: str
    authority: TextAuthority
    kind: str = ""
    requirement_id: str | None = None
    inspection_check_id: str | None = None
    inspection_requirement: str | None = None
    resolution_requirement_id: str | None = None


def effective_purpose(purpose, quote):
    future = bool(re.search(r"\b(?:optional|future|proposed|next)\b[^.]*\btest\b", quote, re.I))
    current = bool(re.search(r"\b(?:(?:current|today's)\s+(?:booking|funding|spend)|before\s+booking)\b", quote, re.I))
    if current:
        return "current_booking"
    if future and not current:
        return "future_test"
    return purpose


def purpose_supported(purpose, quote, *, mapped=False):
    if mapped:
        return purpose in ("current_booking", "future_test")
    return purpose == "current_booking" or (purpose == "future_test" and bool(re.search(
        r"\b(?:optional|future|proposed|next)\b[^.]*\btest\b", quote, re.I)))


@dataclass(frozen=True)
class SnapshotHint:
    kind: str
    value: str
    metric: str
    unit: str
    target: Target
    authority: TextAuthority
    attachment: SnapshotAttachment | None = None


def snapshot_supported(evidence, hint):
    if not authority_supported(evidence, hint.authority, hint.target):
        return False
    if hint.target.bindings:
        if snapshot_attachment_problem(evidence, hint) is not None:
            return False
        kind = "event" if hint.kind == "primary_series" else "metric"
        mapped = [resolve_mapping(evidence, item) for item in hint.target.bindings if item.kind == kind]
        if not any(item.candidate_ids == (hint.metric,) and not item.reason for item in mapped):
            return False
        quote = hint.authority.quote
        if hint.kind == "secondary_window":
            return (hint.metric == evidence.request.secondary_metric and hint.unit == "days" and
                    hint.value.isdecimal() and cited_number(quote, int(hint.value), "days"))
        if hint.kind == "latest_secondary":
            return (hint.metric == evidence.request.secondary_metric and hint.unit == "publication" and
                    hint.value == "latest" and bool(re.search(r"\blatest\b", quote, re.I)))
        return hint.unit == "series" and hint.value in quote and hint.metric == evidence.request.success_event
    clauses = bound_text(evidence, hint.target, hint.authority.quote).splitlines()
    clauses = [clause for clause in clauses if mentions(hint.metric, clause) and
               target_supported(evidence, hint.target, clause)]
    if not clauses:
        return False
    quote = "\n".join(clauses)
    if hint.kind == "secondary_window":
        return (hint.metric == evidence.request.secondary_metric and hint.unit == "days" and
                hint.value.isdecimal() and int(hint.value) > 0 and bool(re.search(
                    rf"(?<![\w$]){int(hint.value)}(?:-|\s+)days?\b",
                    re.sub(r"\$\s*\d+(?:\.\d+)?", "[currency]", quote), re.I)))
    if hint.kind == "latest_secondary":
        return (hint.metric == evidence.request.secondary_metric and hint.unit == "publication" and
                hint.value == "latest" and bool(re.search(
                    rf"\blatest\s+(?:published\s+)?(?:(?:report|audit)\s+for\s+)?{re.escape(hint.metric)}\b",
                    quote, re.I)))
    return (hint.kind == "primary_series" and hint.metric == evidence.request.success_event and
            hint.unit == "series" and bool(hint.value) and hint.value in quote)
