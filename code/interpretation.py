"""Deterministically validate model-drafted intent and definition judgments."""

from __future__ import annotations

import re
import hashlib
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation

from data import CaseEvidence, visible_as_of, current_ad_limits
from booking import BookingContract, HistoricalProjection, projection_authorized, indivisible_authorized
from citations import SECONDARY_FIELDS, SourceSpan, request_payload, resolve_citation
from evidence import DefinitionJudgment, SnapshotIntent, Supersession, supported_supersession, inheritance_lineage
from metrics import MetricIntent, ScopedMoney, _per_outcome_quoted
from model import ModelCallError, canonical
from planning import (ExclusiveOptionGroup, FixedOption, MaterialGateJudgment, PlanningIntent,
                      SharedCapRevision, TextAuthority)
from source_rules import (CountMinimum, SourcedRestriction, SnapshotHint, Target,
                          minimum_supported, snapshot_supported, target_supported, purpose_supported,
                          effective_purpose, bound_text)
from record_mappings import MappingResolution, parse_mappings, bind_mappings
from instruction_support import (UnprovenInterpretation, SnapshotAttachment, unproven_policy_supported,
                                 snapshot_attachment_problem, strict_time_downgrade_problem, playback_requirements,
                                 playback_terms)


@dataclass(frozen=True)
class CreativeCheck:
    ad_id: str
    target: Target
    purpose: str
    requirement: str
    start_ms: int | None
    end_ms: int | None
    authority: TextAuthority
    strict_time: bool = True
    time_record_ids: tuple[str, ...] = ()
    condition: str = "none"
    requirement_id: str = ""
    check_id: str | None = None


@dataclass(frozen=True)
class RuntimeIntent:
    snapshot: SnapshotIntent
    metric: MetricIntent
    planning: PlanningIntent
    creative_checks: tuple[CreativeCheck, ...]
    spans: tuple[SourceSpan, ...]
    restrictions: tuple[SourcedRestriction, ...]
    mappings: tuple[MappingResolution, ...] = ()
    validation_issues: tuple[str, ...] = ()


def _money(value: str, span: SourceSpan, csv_amount=None) -> Decimal:
    if not re.fullmatch(r"\d+(?:\.\d{1,6})?", value):
        raise ModelCallError("monetary term is not a nonnegative decimal string")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ModelCallError("invalid monetary decimal") from None
    quoted = re.findall(r"(?:\$\s*|\bUSD\s+)(\d[\d,]*(?:\.\d+)?)", span.text,
                        flags=re.IGNORECASE)
    if span.fields:
        if amount != csv_amount:
            raise ModelCallError("monetary value differs from cited CSV field")
        return amount
    if not any(Decimal(item.replace(",", "")) == amount for item in quoted):
        raise ModelCallError("monetary value is absent from its cited span")
    return amount


def _day(value: str, span: SourceSpan) -> date:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) or value not in span.text:
        raise ModelCallError("date is absent from its cited span")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ModelCallError("invalid cited date") from None


def _placement(evidence: CaseEvidence, value: dict) -> tuple[str, str]:
    key = (value["scope_id"], value["ad_id"])
    known = {(delivery.scope_id, delivery.ad_id) for delivery in evidence.deliveries}
    if key not in known:
        raise ModelCallError("placement does not resolve to case delivery evidence")
    return key


def validate_video_bounds(evidence, item, applies, proof):
    """Validate a single check independently, including during offline diagnostics."""
    start, end = item["start_ms"], item["end_ms"]
    if type(start) is not int or type(end) is not int or not 0 <= start <= end:
        raise ModelCallError("invalid video bounds")
    ids = item.get("time_record_ids", [])
    if not ids:
        if not all(re.search(rf"\b{ms}\s*ms\b", proof.text) for ms in (start, end)):
            raise ModelCallError("video requirement lacks cited millisecond bounds")
        return
    cutoff = evidence.request.as_of
    segments = sorted((s for s in evidence.video_segments if s.segment_report_id in ids and
                       visible_as_of(s, cutoff).visible), key=lambda s: s.segment_start_ms)
    deliveries = {s.delivery_id for s in segments}
    if (len(set(ids)) != len(ids) or {s.segment_report_id for s in segments} != set(ids)
            or len(deliveries) != 1 or not any(
                d.delivery_id in deliveries and d.ad_id == item["ad_id"]
                and (not applies.scope_id or d.scope_id == applies.scope_id)
                and applies.matches((d.scope_id, d.ad_id)) and visible_as_of(d, cutoff).visible
                for d in evidence.deliveries)):
        raise ModelCallError("timing record IDs must belong to one visible placement delivery")
    covered = start
    for segment in segments:
        left, right = segment.segment_start_ms, segment.segment_end_ms
        if not 0 <= left <= right or right < start or left > end or left > covered:
            raise ModelCallError("gap or unrelated segment in served interval")
        covered = max(covered, right)
    if covered < end:
        raise ModelCallError("served segments do not reach the requested end")


def validate_intent(value: dict, evidence: CaseEvidence) -> RuntimeIntent:
    booking_raw = value.get("booking")
    validation_issues = []
    fixed_wording = indivisible_authorized(evidence.request.question)
    if fixed_wording and (not booking_raw or booking_raw["mode"] != "indivisible" or not value["fixed_options"]):
        raise ModelCallError("fixed-booking instruction has no executable fixed options; divisible funding forbidden")
    mappings = parse_mappings(value.get("record_mappings", []), evidence)
    spans = [span for resolution in mappings for span in resolution.spans]

    def cite(citation, fields=(), raw_target=None):
        local_target = Target(raw_target["kind"], raw_target["scope_id"], raw_target["ad_id"]) if raw_target else None
        result = resolve_citation(evidence, citation["source_id"], citation["quote"], fields=fields, target=local_target)
        spans.append(result)
        return result

    gate = value["material_gate"]
    gate_spans = [cite(item, ("secondary_limit_pct",)) for item in gate["citations"]]
    if not any(not span.fields for span in gate_spans) or not gate["reason"]:
        raise ModelCallError("material gate needs cited prose reasoning")
    if (gate["state"] != "clear" and booking_raw is not None
            and booking_raw["mode"] == "uncertain" and not fixed_wording
            and not value["fixed_options"]
            and re.search(r"\b(?:historical|project\w*|round\w*\s+down)\b", gate["reason"], re.I)
            and not any(projection_authorized(span.text) or indivisible_authorized(span.text)
                        for span in gate_spans)
            and not indivisible_authorized(evidence.brief.text)
            and not any(indivisible_authorized(row.reason or "")
                        for _, revisions in current_ad_limits(evidence) for row in revisions)):
        raise ModelCallError("material hold requires an unauthorized historical projection; cite an actual current-booking restriction")
    restrictions = []

    def target(item, proof):
        raw = item["target"]
        result = Target(raw["kind"], raw["scope_id"], raw["ad_id"])
        if ((result.kind == "case" and (result.scope_id is not None or result.ad_id is not None)) or
                (result.kind == "scope" and (result.scope_id is None or result.ad_id is not None)) or
                (result.kind == "placement" and (result.scope_id is None or result.ad_id is None))):
            raise ModelCallError("target IDs do not match its declared applicability kind")
        if mappings or raw.get("mapping_ids"):
            selected = bind_mappings(mappings, item, evidence.request)
            review = [r.reason for r in selected if r.reason]
            result = replace(result, bindings=tuple(r.mapping for r in selected),
                scope_candidates=next((r.candidate_ids for r in selected if r.mapping.kind == "scope" and r.reason), ()),
                ad_candidates=next((r.candidate_ids for r in selected if r.mapping.kind == "ad" and r.reason), ()),
                review_reason="; ".join(review) or None)
        if not target_supported(evidence, result, proof.text):
            raise ModelCallError("source does not support restriction/hint applicability")
        return result

    def purpose(item, proof, applies):
        text = bound_text(evidence, applies, proof.text)
        result = effective_purpose(item["purpose"], text)
        if not purpose_supported(result, text, mapped=bool(applies.bindings)):
            raise ModelCallError("future-test purpose lacks explicit source support")
        return result

    state = "clear"
    if gate["state"] == "clear" and (gate["target"].get("mapping_ids") or gate["target"]["kind"] != "case"
                                     or gate["target"]["scope_id"] is not None or gate["target"]["ad_id"] is not None):
        target(gate, next(span for span in gate_spans if not span.fields))
    if gate["state"] != "clear":
        proof = next(span for span in gate_spans if not span.fields)
        applies = target(gate, proof)
        use = purpose(gate, proof, applies)
        if (applies.kind == "case" and use == "current_booking" and
                not value["minimum_qualifying_counts"] and
                not target_supported(evidence, Target("case"), proof.text)):
            raise ModelCallError("case-wide material hold lacks all-placement source authority; use a local target or clear gate")
        restrictions.append(SourcedRestriction(applies, use, gate["state"], gate["reason"],
                                               TextAuthority(proof.source_id, proof.text)))
        if applies.kind == "case" and use == "current_booking":
            state = gate["state"]
    for item in value["restrictions"]:
        if item["kind"] == "pending_creative_inspection" and item["state"] != "uncertain":
            raise ModelCallError("a pending creative inspection must remain uncertain until assessed")
        if item.get("inspection_check_id") is not None:
            declarations = [c for c in value["creative_checks"] if c.get("check_id") == item["inspection_check_id"]]
            if len(declarations) != 1:
                raise ModelCallError("creative restriction references an undeclared check or non-unique check")
            if item["purpose"] != declarations[0]["purpose"]:
                raise ModelCallError("creative association disagrees on declared purpose")
        fields = SECONDARY_FIELDS if item["kind"] == "secondary_metric_guardrail" else ()
        proof = cite(item["citation"], fields, item["target"])
        if not item["kind"] or not item["reason"]:
            raise ModelCallError("restriction lacks kind or reason")
        direct_request_limit = (item["kind"] == "secondary_metric_guardrail"
            and proof.container == "request.fields" and item["target"]["kind"] == "case"
            and item["target"]["scope_id"] is None and item["target"]["ad_id"] is None
            and not item["target"].get("mapping_ids"))
        applies = Target("case") if direct_request_limit else target(item, proof)
        restrictions.append(SourcedRestriction(applies, purpose(item, proof, applies), item["state"],
                            item["reason"], TextAuthority(proof.source_id, proof.text, fields=proof.fields), item["kind"],
                            inspection_check_id=item.get("inspection_check_id"),
                            inspection_requirement=item.get("inspection_requirement")))
    hints = []
    for item in value["snapshot_hints"]:
        proof = cite(item["citation"])
        attached = item.get("attachment")
        attachment = None
        if attached is not None:
            context = cite(attached["context"])
            attachment = SnapshotAttachment(context.source_id, context.text, attached["metric_mapping_id"],
                attached["metric_quote"], attached["instruction_quote"], tuple(attached["target_mapping_ids"]))
        hint_value, hint_unit = item["value"], item["unit"]
        if item["kind"] == "latest_secondary":
            hint_value = {"latest published": "latest"}.get(hint_value, hint_value)
            hint_unit = {"snapshot": "publication", "report": "publication"}.get(hint_unit, hint_unit)
        hint = SnapshotHint(item["kind"], hint_value, item["metric"], hint_unit,
                            target(item, proof), TextAuthority(proof.source_id, proof.text), attachment)
        if hint.target.bindings:
            problem = snapshot_attachment_problem(evidence, hint)
            if problem is not None:
                raise ModelCallError(problem)
        if not snapshot_supported(evidence, hint):
            raise ModelCallError("snapshot hint lacks metric, units, or source support")
        hints.append(hint)
    snapshot_intent = SnapshotIntent(hints=tuple(hints))
    minimums = []
    for item in value["minimum_qualifying_counts"]:
        proof = cite(item["citation"])
        raw_policy = item.get("unproven_interpretation")
        policy = None
        if raw_policy is not None:
            definition = cite(raw_policy["citation"])
            policy = UnprovenInterpretation(raw_policy["kind"], definition.source_id, definition.text,
                                           tuple(raw_policy["record_ids"]), raw_policy["count_cutoff"])
        rule = CountMinimum(item["minimum"], item["event"], item["count_grain"], target(item, proof),
                            TextAuthority(proof.source_id, proof.text), item.get("condition", "all"), policy)
        if rule.condition == "unproven_option" and not unproven_policy_supported(evidence, rule):
            raise ModelCallError("unproven interpretation or current applicability is not source-supported; pending history alone is insufficient")
        if not minimum_supported(evidence, rule):
            raise ModelCallError("minimum qualifying count lacks source count, unit, or applicability")
        minimums.append(rule)

    booking = None
    if booking_raw is not None:
        proof = cite(booking_raw["citation"])
        if booking_raw["target"]["kind"] != "case":
            applies = target(booking_raw, proof)
        elif booking_raw["target"]["scope_id"] is not None or booking_raw["target"]["ad_id"] is not None:
            raise ModelCallError("case booking has malformed target")
        else:
            applies = Target("case")
        booking = BookingContract(booking_raw["mode"], TextAuthority(proof.source_id, proof.text),
                                  booking_raw["max_options"], tuple(booking_raw["option_limit_ids"]), applies)
        active_rows = [row for _, revisions in current_ad_limits(evidence) for row in revisions]
        ordinary_cap_terms = (not fixed_wording and not value["fixed_options"] and
            not indivisible_authorized(evidence.brief.text) and
            not any(indivisible_authorized(row.reason or "") for row in active_rows) and
            bool(any(scope.eligible and scope.max_spend_usd is not None for scope in evidence.scopes) or
                 any(row.max_spend_usd is not None for row in active_rows)) and
            set(booking.option_limit_ids) <= {row.limit_id for row in active_rows})
        if booking.mode == "uncertain" and ordinary_cap_terms:
            booking = replace(booking, mode="divisible", option_limit_ids=())
            validation_issues.append("model booking-mode uncertainty resolved as divisible from visible dollar caps; no whole-block authority")
        if booking.mode == "indivisible" and not indivisible_authorized(proof.text):
            raise ModelCallError("indivisible booking lacks whole-block source authority; filling a cap remains divisible")
        if booking.mode not in ("divisible", "indivisible") or (booking.mode == "indivisible" and not value["fixed_options"]):
            raise ModelCallError("booking mode unresolved or options empty; booking a slot alone does not imply a whole-block purchase")
    monetary: dict[str, Decimal] = {}
    scoped = []
    for item in value["monetary_terms"]:
        column = "outcome_value_usd" if item["kind"] == "contribution" else "incentive_cost_usd"
        local = item.get("placement")
        if local is not None:
            proof = cite(item["citation"], raw_target={"kind": "placement", **local})
            placement = _placement(evidence, local)
            amount = _money(item["value_usd"], proof)
            if item["unit"] != "USD_per_outcome" or not _per_outcome_quoted(proof.text, amount, item["kind"]):
                raise ModelCallError("scoped finance lacks kind, value and per-outcome unit support")
            if proof.container != "ad_limits.reason":
                raise ModelCallError("scoped finance requires current signed placement terms")
            scoped.append(ScopedMoney(placement, item["kind"], amount,
                                      proof.source_id, proof.text, item.get("option_id")))
        else:
            proof = cite(item["citation"], (column,))
            if item["unit"].upper() != "USD" or item["kind"] in monetary or item.get("option_id") is not None:
                raise ModelCallError("monetary term unit, target or uniqueness invalid")
            monetary[item["kind"]] = _money(item["value_usd"], proof, getattr(evidence.request, column))
    metric_intent = MetricIntent(monetary.get("contribution"), monetary.get("incentive"), tuple(scoped))

    shared = []
    for item in value["shared_caps"]:
        proof = cite(item["citation"])
        members = tuple(_placement(evidence, pair) for pair in item["members"])
        mapped = [target({"target": {"kind": "placement", **pair}}, proof)
                  for pair in item["members"] if mappings or pair.get("mapping_ids")]
        if not members or (not mappings and any(ad_id not in proof.text for _, ad_id in members)):
            raise ModelCallError("shared cap lacks cited ad membership")
        if any(member.review_reason for member in mapped):
            raise ModelCallError("shared cap membership mapping needs review")
        shared.append(SharedCapRevision(item["cap_id"], members,
                                        _money(item["max_spend_usd"], proof),
                                        _day(item["effective_on"], proof),
                                        _day(item["reported_on"], proof),
                                        TextAuthority(proof.source_id, proof.text,
                                            tuple(binding for member in mapped for binding in member.bindings))))

    options = []
    for item in value["fixed_options"]:
        if "projected_outcomes" in item:
            raise ModelCallError("runtime model must not supply a calculated projection")
        proof = cite(item["citation"], raw_target={"kind": "placement", **item["placement"]})
        placement = _placement(evidence, item["placement"])
        applies = (target({"target": {"kind": "placement", **item["placement"]}}, proof)
                   if proof.container != "ad_limits.reason" and (mappings or item["placement"].get("mapping_ids")) else None)
        if applies and applies.review_reason:
            raise ModelCallError("fixed option mapping needs review")
        if "projection" not in item:
            raise ModelCallError("runtime fixed option requires explicit historical projection authorization")
        projection = item["projection"]
        if projection["kind"] != "historical_floor":
            raise ModelCallError("unsupported projection rule")
        permission = cite(projection["citation"])
        if (permission.source_id != evidence.request.source.source_id or permission.container != "request.question"
                or not projection_authorized(permission.text)):
            raise ModelCallError("historical projection requires request authorization")
        if not any(d.delivery_id == projection["delivery_id"] and (d.scope_id, d.ad_id) == placement
                   and visible_as_of(d, evidence.request.as_of).visible for d in evidence.deliveries):
            raise ModelCallError("projection delivery does not match visible option placement")
        options.append(FixedOption(item["option_id"], placement, _money(item["price_usd"], proof), None,
            TextAuthority(proof.source_id, proof.text, applies.bindings if applies else ()),
            HistoricalProjection(projection["delivery_id"], TextAuthority(permission.source_id, permission.text))))
    for term in scoped:
        if term.option_id is not None:
            option = next((o for o in options if o.option_id == term.option_id and o.placement == term.placement), None)
            source = next((r for _, rows in current_ad_limits(evidence) for r in rows if r.limit_id == term.source_id), None)
            if option is None or source is None or source.max_spend_usd != option.price_usd:
                raise ModelCallError("option finance does not match its declared reservation")
    groups = []
    for item in value["exclusive_groups"]:
        proof = cite(item["citation"])
        if not options or not set(item["option_ids"]) <= {o.option_id for o in options} or proof.source_id != evidence.request.source.source_id:
            raise ModelCallError("exclusive option IDs absent from cited span")
        groups.append(ExclusiveOptionGroup(tuple(item["option_ids"]), TextAuthority(proof.source_id, proof.text), True))
    blocked = []
    for item in value["blocked_placements"]:
        placement = _placement(evidence, item["placement"])
        proof = cite(item["citation"], raw_target={"kind": "placement", **item["placement"]})
        # The active ad-limit row itself names this placement. An unrelated
        # descriptive mapping must not become a required selector for it.
        direct_limit = proof.container == "ad_limits.reason" and not item["placement"].get("mapping_ids")
        applies = (target({"target": {"kind": "placement", **item["placement"]}}, proof)
                   if not direct_limit and (mappings or item["placement"].get("mapping_ids")) else None)
        if applies and applies.review_reason:
            restrictions.append(SourcedRestriction(applies, "current_booking", "uncertain", applies.review_reason,
                TextAuthority(proof.source_id, proof.text)))
            continue
        if not direct_limit and not mappings and not (placement[0] in proof.text or placement[1] in proof.text):
            raise ModelCallError("blocked placement lacks cited applicability")
        blocked.append(placement)
    checks = []
    for item in value["creative_checks"]:
        try:
            proof = cite(item["citation"], raw_target=item["target"])
            applies = target(item, proof)
            if ((applies.ad_id and item["ad_id"] != applies.ad_id) or not any(
                    row.ad_id == item["ad_id"] and applies.matches((row.scope_id, row.ad_id))
                    and visible_as_of(row, evidence.request.as_of).visible for row in evidence.deliveries)
                    or (not applies.bindings and item["ad_id"] not in proof.text)):
                raise ModelCallError("creative check lacks cited ad applicability")
            start, end = item["start_ms"], item["end_ms"]
            if item["requirement"] in ("visual_frames", "video_frame", "video_interval"):
                _, continuous = playback_requirements(playback_terms(evidence, applies))
                if item["requirement"] == "visual_frames" and (continuous or item["strict_time"]):
                    raise ModelCallError("visual samples cannot replace a continuous or exact-time requirement")
                validate_video_bounds(evidence, item, applies, proof)
                if not item.get("strict_time", True):
                    problem = strict_time_downgrade_problem(evidence, proof.text, applies)
                    if problem is not None:
                        raise ModelCallError(problem)
            elif start is not None or end is not None or item.get("time_record_ids"):
                raise ModelCallError("nonvideo requirement cannot carry video bounds")
            if item.get("condition", "none") == "confirmed_zero" and not re.search(
                    r"\b(?:settled|confirmed) count (?:of )?(?:zero|0)\b", proof.text, re.I):
                raise ModelCallError("creative-test zero-count condition lacks source support")
            if re.search(r"only if[^.]*\b(?:zero|0)\b", proof.text, re.I) and item.get("condition") != "confirmed_zero":
                raise ModelCallError("creative-test source condition must not be omitted")
            checks.append(CreativeCheck(item["ad_id"], applies, purpose(item, proof, applies), item["requirement"],
                                       start, end, TextAuthority(proof.source_id, proof.text),
                                       item.get("strict_time", True), tuple(item.get("time_record_ids", [])),
                                       item.get("condition", "none"), check_id=item.get("check_id")))
        except ModelCallError as exc:
            linked = any(r.get("inspection_check_id") == item.get("check_id") for r in value["restrictions"])
            if (item["purpose"] != "future_test" or linked or str(exc) not in (
                    "mapping references do not match target and subject kinds", "invalid video bounds")):
                raise
            validation_issues.append("future creative test not inspected: " + str(exc))
    # IDs belong to execution, so model responses cannot link or clear another
    # obligation by reusing an ID. Occurrence index preserves identical independent checks.
    checks = [replace(check, requirement_id="creative:" + hashlib.sha256(canonical({
        "case_id": evidence.request.case_id, "index": index, "check": asdict(check)})).hexdigest())
        for index, check in enumerate(checks)]
    declared = {}
    for check in checks:
        if check.check_id is not None:
            if not isinstance(check.check_id, str) or not check.check_id.strip() or check.check_id in declared:
                raise ModelCallError("creative check IDs must be nonempty and unique")
            declared[check.check_id] = check
    linked = []
    for restriction in restrictions:
        ref = restriction.inspection_check_id
        if ref is not None:
            check = declared.get(ref)
            if check is None:
                raise ModelCallError("creative restriction references an undeclared check")
            if (restriction.kind != "pending_creative_inspection" or restriction.state != "uncertain"
                    or not restriction.inspection_requirement
                    or restriction.inspection_requirement != check.requirement
                    or restriction.target != check.target or restriction.target.review_reason
                    or restriction.purpose != check.purpose or restriction.authority != check.authority):
                raise ModelCallError("creative association disagrees on target, purpose, stated requirement or authority")
            restriction = replace(restriction, resolution_requirement_id=check.requirement_id)
        linked.append(restriction)
    restrictions = linked
    # A description is evidence, not an additional booking restriction. Referenced
    # uncertainties remain attached to the actual rule or gate above.
    for resolution in mappings:
        if resolution.reason and not resolution.candidate_ids:
            raise ModelCallError(resolution.reason)
    # Older drafts sometimes restated the exact same unresolved minimum as
    # both a gate and a typed restriction. Only deduplicate that sole citation.
    def repeats_minimum(restriction):
        for rule in minimums:
            policy = rule.unproven_interpretation
            if (rule.condition == "unproven_option" and policy and policy.kind == "unresolved"
                    and restriction.purpose == "current_booking" and not restriction.target.review_reason
                    and restriction.authority.source_id == policy.source_id == rule.authority.source_id
                    and restriction.authority.quote == policy.quote and policy.quote in rule.authority.quote
                    and re.fullmatch(rf"(?:Require )?at least {rule.minimum} confirmed outcomes "
                                     r"before funding an unproven option[.]?", policy.quote, re.I)
                    and replace(rule.target, bindings=tuple(b for b in rule.target.bindings if b.kind != "event"))
                    == restriction.target):
                return True
        return False

    gate_reason = gate["reason"]
    duplicates = [r for r in restrictions if r.kind == "unproven_option_minimum"
                  and r.state == "uncertain" and repeats_minimum(r)]
    if duplicates:
        if (gate["state"] == "needs_review" and len(gate_spans) == 1
                and any(r.authority == restrictions[0].authority and r.target == restrictions[0].target
                        for r in duplicates)):
            restrictions.pop(0)
            gate_reason = "Conditional minimum evaluated per placement. " + gate_reason
            state = "clear"
        restrictions = [r for r in restrictions if r not in duplicates]
    restrictions = [replace(restriction, requirement_id="restriction:" + hashlib.sha256(canonical({
        "case_id": evidence.request.case_id, "index": index, "restriction": asdict(restriction)})).hexdigest())
        for index, restriction in enumerate(restrictions)]
    planning = PlanningIntent(tuple(shared), tuple(options), tuple(groups), tuple(blocked),
                              MaterialGateJudgment(state, gate_reason,
                                                   tuple(dict.fromkeys(span.source_id for span in gate_spans))),
                              tuple(minimums), tuple(restrictions), booking)
    return RuntimeIntent(snapshot_intent, metric_intent, planning, tuple(checks),
                         tuple(spans), tuple(restrictions), mappings, tuple(validation_issues))


def validate_definition(value: dict, evidence: CaseEvidence, definition: str | None) -> DefinitionJudgment:
    quote = value["brief_quote"]
    resolve_citation(evidence, evidence.brief.source.source_id, quote)
    if not value["reason"] or not value["series_key"]:
        raise ModelCallError("definition judgment lacks a cited brief basis")
    other = value["definition_quote"]
    inherit = value.get("inherit_brief", False)
    if inherit and (definition is not None or value["relation"] != "matching"):
        raise ModelCallError("brief inheritance requires a missing annotation and matching classification")
    if definition is None:
        if value["relation"] == "matching" and not inherit:
            raise ModelCallError("missing annotation needs explicit brief inheritance judgment")
        if inherit and not any(inheritance_lineage(evidence, row) for row in evidence.outcomes):
            raise ModelCallError("no requested outcome has valid client lineage for inheritance")
        if other is not None:
            raise ModelCallError("null definition cannot cite definition text")
    elif other is None or not other or other not in definition:
        raise ModelCallError("definition citation absent from exact definition text")
    edges = tuple(Supersession(e["older_report_id"], e["newer_report_id"], e["quote"], e["reason"])
                  for e in value.get("supersessions", []))
    judgment = DefinitionJudgment(evidence.brief.sha256, definition, value["relation"],
        value["series_key"], value["authority_rank"], value["reason"], inherit, edges)
    if len({(e.older_report_id, e.newer_report_id) for e in edges}) != len(edges) or any(
            not supported_supersession(evidence, edge, judgment) for edge in edges):
        raise ModelCallError("supersession lacks visible same-delivery outcome lineage or annotation support")
    return judgment
