"""Phase 4 runtime interpretation around the deterministic case planner."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, replace

from comparisons import ComparisonFact, comparison_facts
from creative import CreativeReview, inspect_creative
from creative_requests import creative_requested, peer_requested
from data import CaseEvidence, DatasetReader, Request, visible_as_of, current_ad_limits
from evidence import DefinitionJudgment, SnapshotIntent, select_snapshots
from interpretation import RuntimeIntent, request_payload, validate_definition, validate_intent
from main import plan_case
from metrics import display_half_even, compute_metrics
from model import CallRecord, ModelCallError, ModelGateway
from planning import MaterialGateJudgment, Plan, PlanningIntent
from source_rules import SourcedRestriction
from rationale import rationale_facts, render_rationale, validate_rationale as _validate_rationale
from record_mappings import record_catalog, mapping_catalog


CREATIVE_CUE = re.compile(r"\b(?:creative|video|image|still|copy|caption|opening|asset|artwork|visual|footage)\b", re.I)


@dataclass(frozen=True)
class AgentCase:
    plan: Plan
    definition_judgments: tuple[DefinitionJudgment, ...]
    creative_reviews: tuple[CreativeReview, ...]
    comparisons: tuple[ComparisonFact, ...]
    rationale: str
    review_reasons: tuple[str, ...]
    calls: tuple[CallRecord, ...]
    intent: RuntimeIntent | None = None
    applied_material_gate: MaterialGateJudgment | None = None
    model_errors: tuple[str, ...] = ()


def _interpret_payload(evidence: CaseEvidence) -> dict:
    request = evidence.request
    return {
        "request": request_payload(request),
        "record_catalog": record_catalog(evidence),
        "mapping_catalog": mapping_catalog(evidence),
        "active_inventory": [asdict(row) for _, rows in current_ad_limits(evidence) for row in rows],
        "brief": {"source_id": evidence.brief.source.source_id,
                  "sha256": evidence.brief.sha256, "text": evidence.brief.text},
        "placements": [{"scope_id": delivery.scope_id, "ad_id": delivery.ad_id,
                        "delivery_id": delivery.delivery_id} for delivery in evidence.deliveries
                        if visible_as_of(delivery, request.as_of).visible],
        "scopes": [{"scope_id": scope.scope_id, "eligible": scope.eligible,
                    "max_spend_usd": str(scope.max_spend_usd) if scope.max_spend_usd is not None else None,
                    "country": scope.country, "region": scope.region, "audience": scope.audience,
                    "channel": scope.channel} for scope in evidence.scopes],
        "ads": [{"ad_id": ad.ad_id, "campaign_id": ad.campaign_id, "ad_source": ad.ad_source,
                 "ad_copy": ad.ad_copy, "cta": ad.cta, "media_path": ad.media_path}
                for ad in evidence.ads if ad.campaign_id == request.campaign_id],
    }


def _definitions(evidence: CaseEvidence) -> tuple[str | None, ...]:
    return tuple(sorted({row.measurement_definition for row in evidence.outcomes
                         if row.event == evidence.request.success_event and row.stage == "outcome"
                         and visible_as_of(row, evidence.request.as_of).visible}, key=repr))


def definition_payload(evidence, definition):
    from data import visible_assignments
    return {"brief_sha256": evidence.brief.sha256, "brief": evidence.brief.text,
            "success_event": evidence.request.success_event, "as_of": str(evidence.request.as_of),
            "campaign_id": evidence.request.campaign_id, "measurement_definition": definition,
            "outcome_reports": [asdict(r) for r in evidence.outcomes
                               if r.event == evidence.request.success_event and r.stage == "outcome"
                               and visible_as_of(r, evidence.request.as_of).visible],
            "deliveries": [asdict(d) for d in evidence.deliveries
                           if visible_as_of(d, evidence.request.as_of).visible],
            "ads": [asdict(a) for a in evidence.ads],
            "scopes": [{k: v for k, v in asdict(s).items() if k not in ("eligible", "max_spend_usd")}
                       for s in evidence.scopes],
            "assignments": [asdict(a) for a in visible_assignments(evidence)]}


def _judgment_conflict(judgments: tuple[DefinitionJudgment, ...]) -> str | None:
    seen = {}
    for item in judgments:
        signature = (item.relation, item.series_key, item.authority_rank, item.inherit_brief, item.supersessions)
        if item.definition in seen and seen[item.definition] != signature:
            return "the same measurement definition received contradictory judgments"
        seen[item.definition] = signature
    return None


def _ledger(evidence: CaseEvidence, plan: Plan, comparisons: tuple[ComparisonFact, ...],
            reviews: tuple[CreativeReview, ...]) -> dict:
    candidates = []
    source_ids = {evidence.request.case_id, evidence.brief.source.source_id}
    for item in plan.candidates:
        source_ids.update(item.source_ids)
        source_ids.update(item.placement)
        candidates.append({"scope_id": item.placement[0], "ad_id": item.placement[1],
                           "eligible": item.eligible, "reasons": item.reasons,
                           "facts": [{"delivery_ids": fact.delivery_ids, "primary_source_ids": fact.primary_source_ids,
                                      "secondary_source_ids": fact.secondary_source_ids,
                                      "spend_usd": str(fact.spend_usd), "qualifying_count": fact.qualifying_count,
                                      "primary_status": fact.primary_status,
                                      "primary_display": str(display_half_even(fact.primary_value)) if fact.primary_value is not None else None,
                                      "secondary_status": fact.secondary_status,
                                      "secondary_display_pct": str(display_half_even(fact.secondary_pct)) if fact.secondary_pct is not None else None,
                                      "secondary_numerator": fact.secondary_numerator,
                                      "secondary_denominator": fact.secondary_denominator,
                                      "secondary_meets_limit": fact.secondary_meets_limit}
                                     for fact in item.facts]})
    for comparison in comparisons:
        source_ids.add(comparison.comparison_id)
        for arm in comparison.arms:
            source_ids.update((arm.delivery_id, *arm.outcome_source_ids, *arm.secondary_source_ids))
    for review in reviews:
        for observation in review.observations:
            source_ids.add(observation.source_id)
    ledger = {"case_id": plan.case_id, "question": evidence.request.question,
            "objective": evidence.request.objective, "secondary_metric": evidence.request.secondary_metric,
            "budget_usd": str(evidence.request.budget_usd),
            "secondary_limit_pct": str(evidence.request.secondary_limit_pct),
            "secondary_operator": evidence.request.secondary_operator,
            "allocations": [{"scope_id": item.placement[0], "ad_id": item.placement[1],
                             "amount_usd": str(item.amount_usd)} for item in plan.allocations],
            "unallocated_budget_usd": str(plan.unallocated_budget_usd),
            "candidates": candidates, "cap_debits": [asdict(item) for item in plan.cap_debits],
            "comparison_facts": [asdict(item) for item in comparisons],
            "option_metrics": list(plan.option_metrics),
            "creative_observations": [asdict(item) for review in reviews for item in review.observations],
            "review_reasons": plan.review_reasons, "allowed_source_ids": sorted(source_ids)}
    ledger["rationale_facts"], ledger["required_fact_ids"] = rationale_facts(ledger)
    return ledger


def _safe_plan(request: Request, reader: DatasetReader, reason: str) -> Plan:
    return plan_case(request, reader, planning_intent=PlanningIntent(material_gate=MaterialGateJudgment(
        "needs_review", reason, (request.case_id,))))


def creative_hold(check, reason):
    return SourcedRestriction(check.target, check.purpose, "uncertain", reason,
                              check.authority, "creative_requirement", check.requirement_id)


def apply_creative_judgment(restrictions, check, review):
    """Resolve only the obligation identified by this check and its validated judgment."""
    if (not check.requirement_id or review.requirement_id != check.requirement_id
            or review.ad_id != check.ad_id or review.requirement != check.requirement):
        raise ModelCallError("creative judgment does not identify its requirement")
    remaining = [r for r in restrictions if not (
        (r.requirement_id == check.requirement_id or (
            r.resolution_requirement_id == check.requirement_id
            and r.kind == "pending_creative_inspection"
            and r.inspection_requirement == check.requirement
            and r.inspection_check_id == check.check_id))
        and r.target == check.target and r.purpose == check.purpose and r.authority == check.authority
        and r.state in ("uncertain", "needs_review"))]
    if review.clearance != "clear":
        remaining.append(SourcedRestriction(check.target, check.purpose, review.clearance,
            review.reason + ("; " + "; ".join(review.coverage_gaps) if review.coverage_gaps else ""),
            check.authority, "creative_requirement", check.requirement_id))
    return remaining


def inspect_requested_advice(evidence, plan, reviews, reader, gateway):
    """Inspect requested advice assets without treating observations as booking clearance."""
    if not creative_requested(evidence.request.question):
        return tuple(reviews), ()
    inspected = {review.ad_id for review in reviews}
    funded = {allocation.placement[1] for allocation in plan.allocations}
    current = {ad_id for (_, ad_id), _ in current_ad_limits(evidence)} if not funded else set()
    campaign = [ad for ad in evidence.ads if ad.ad_id in (funded | current)
                and ad.campaign_id == evidence.request.campaign_id and ad.ad_source == "campaign"]
    peers = ([ad for ad in evidence.ads if ad.ad_source == "peer"]
             if peer_requested(evidence.request.question) else [])
    assets = sorted({ad.ad_id: ad for ad in campaign + peers}.values(), key=lambda ad: ad.ad_id)
    pending = [ad for ad in assets if ad.ad_id not in inspected]
    issues = []
    if len(pending) > 4:
        issues.append(f"creative advice needs review: {len(pending)} relevant assets exceed the four-asset inspection bound")
    for ad in pending[:4]:
        try:
            review = (reader.inspect(evidence, ad, gateway)
                      if hasattr(reader, "inspect") else
                      inspect_creative(evidence, ad, reader.dataset, gateway))
            reviews.append(review)
            if not review.observations:
                issues.append("creative advice lacks a grounded observation for " + ad.ad_id)
        except ModelCallError as exc:
            issues.append("creative advice inspection unresolved for " + ad.ad_id + ": " + str(exc))
    if not assets and not any(review.observations for review in reviews):
        issues.append("creative advice lacks a source-resolved campaign or peer asset")
    return tuple(reviews), tuple(issues)


def _run_case(request: Request, reader: DatasetReader, gateway: ModelGateway) -> AgentCase:
    """Runtime semantic path; sample answers and fixture judgments are never read here."""
    start = len(gateway.records)
    evidence = reader.load_case(request)
    issues: list[str] = []
    model_errors: list[str] = []
    parsed: RuntimeIntent | None = None
    try:
        raw = gateway.call("interpret", _interpret_payload(evidence), asset_hashes=(evidence.brief.sha256,),
                           validator=lambda value: validate_intent(value, evidence))
        parsed = validate_intent(raw, evidence)
        issues.extend(parsed.validation_issues)
        model_errors.extend(parsed.validation_issues)
    except ModelCallError as exc:
        issues.append("request interpretation unresolved: " + str(exc))
        model_errors.append(issues[-1])
        plan = _safe_plan(request, reader, issues[-1])
        return AgentCase(plan, (), (), (), "Decision needs review before funding.", tuple(issues),
                         tuple(gateway.records[start:]), None,
                         MaterialGateJudgment("needs_review", issues[-1], (request.case_id,)),
                         tuple(model_errors))

    judgments = []
    for definition in _definitions(evidence):
        payload = definition_payload(evidence, definition)
        try:
            raw = gateway.call("definition", payload, asset_hashes=(evidence.brief.sha256,),
                               validator=lambda value, definition=definition:
                               validate_definition(value, evidence, definition))
            judgments.append(validate_definition(raw, evidence, definition))
        except ModelCallError as exc:
            issues.append("definition judgment unresolved: " + str(exc))
            model_errors.append(issues[-1])
    conflict = _judgment_conflict(tuple(judgments))
    if conflict:
        issues.append(conflict)
        model_errors.append(conflict)
        plan = _safe_plan(request, reader, conflict)
        return AgentCase(plan, tuple(judgments), (), (), "Decision needs review before funding.",
                         tuple(issues), tuple(gateway.records[start:]), parsed,
                         MaterialGateJudgment("needs_review", conflict, (request.case_id,)),
                         tuple(model_errors))

    reviews = []
    restrictions = list(parsed.planning.restrictions) + [
        creative_hold(check, "creative requirement has no validated judgment") for check in parsed.creative_checks]
    gate = parsed.planning.material_gate
    for check in parsed.creative_checks:
        ad_id = check.ad_id
        if check.condition == "confirmed_zero":
            history = select_snapshots(evidence, parsed.snapshot, tuple(judgments))
            local_facts = [compute_metrics(item, request, parsed.metric, evidence=evidence) for item in history.deliveries
                           if item.delivery.ad_id == ad_id and check.target.matches((item.delivery.scope_id, ad_id))]
            if not local_facts or any(fact.qualifying_status != "confirmed" or fact.qualifying_count != 0
                                      for fact in local_facts):
                issues.append("creative-test confirmed-zero condition is not established for " + ad_id)
                if check.purpose == "current_booking":
                    restrictions.append(creative_hold(check, issues[-1]))
                continue
        ad = next((item for item in evidence.ads if item.ad_id == ad_id and
                   item.campaign_id == request.campaign_id and item.ad_source == "campaign"), None)
        if ad is None:
            issues.append("creative ad does not belong to the client campaign")
            model_errors.append(issues[-1])
            restrictions.append(creative_hold(check, issues[-1]))
            continue
        try:
            review = (reader.inspect(evidence, ad, gateway, check=check)
                      if hasattr(reader, "inspect") else
                      inspect_creative(evidence, ad, reader.dataset, gateway, check=check))
            updated = apply_creative_judgment(restrictions, check, review)
            review = replace(review, resolved_restriction_ids=tuple(
                r.requirement_id for r in restrictions if r not in updated
            ) if review.clearance == "clear" else ())
            restrictions = updated
            reviews.append(review)
            if review.clearance != "clear":
                issues.append("creative requirement " + check.requirement_id + " remains " + review.clearance)
        except ModelCallError as exc:
            issues.append("creative inspection unresolved for " + ad_id + ": " + str(exc))
            model_errors.append(issues[-1])
            restrictions.append(creative_hold(check, issues[-1]))
    planning = replace(parsed.planning, restrictions=tuple(restrictions), material_gate=gate)
    try:
        plan = plan_case(request, reader, snapshot_intent=parsed.snapshot,
                         definition_judgments=tuple(judgments), metric_intent=parsed.metric,
                         planning_intent=planning)
        selected = select_snapshots(evidence, parsed.snapshot, tuple(judgments))
        comparisons = (reader.compare(evidence, selected, parsed.metric)
                       if hasattr(reader, "compare") else
                       comparison_facts(evidence, selected, parsed.metric))
    except ValueError as exc:
        issues.append("validated runtime terms conflict: " + str(exc))
        model_errors.append(issues[-1])
        plan = _safe_plan(request, reader, issues[-1])
        gate = MaterialGateJudgment("needs_review", issues[-1], (request.case_id,))
        comparisons = ()
    extra_reviews, advice_issues = inspect_requested_advice(evidence, plan, reviews, reader, gateway)
    reviews = list(extra_reviews)
    issues.extend(advice_issues)
    model_errors.extend(issue for issue in advice_issues
                        if issue.startswith("creative advice inspection unresolved"))
    ledger = _ledger(evidence, plan, comparisons, tuple(reviews))
    try:
        raw = gateway.call("rationale", ledger,
                           validator=lambda value: _validate_rationale(value, ledger))
        rationale = render_rationale(raw, ledger)
    except ModelCallError as exc:
        issues.append("rationale unresolved: " + str(exc))
        model_errors.append(issues[-1])
        rationale = render_rationale({"fact_ids": ledger["required_fact_ids"]}, ledger)
    return AgentCase(plan, tuple(judgments), tuple(reviews), comparisons, rationale,
                     tuple(issues), tuple(gateway.records[start:]), parsed, gate,
                     tuple(model_errors))


def run_case(request: Request, reader: DatasetReader, gateway: ModelGateway) -> AgentCase:
    """Run one case and persist a smoke checkpoint, including all review reasons."""
    result = _run_case(request, reader, gateway)
    evidence = reader.load_case(request)
    ledger = _ledger(evidence, result.plan, result.comparisons, result.creative_reviews)
    if not any(call.role == "rationale" for call in result.calls):
        result = replace(result, rationale=render_rationale({"fact_ids": ledger["required_fact_ids"]}, ledger))
    selection_error = None
    try:
        selected = select_snapshots(evidence, result.intent.snapshot if result.intent else
                                    SnapshotIntent(), result.definition_judgments)
    except ValueError as exc:
        selection_error = str(exc)
        selected = select_snapshots(evidence, SnapshotIntent(), ())
    gateway.artifacts.write(f"cases/{request.case_id}.json", {
        "case": asdict(result), "report_selection": asdict(selected),
        "rationale_facts": ledger["rationale_facts"], "required_fact_ids": ledger["required_fact_ids"],
        "selection_diagnostic_error": selection_error,
        "selection_diagnostic_fallback": selection_error is not None,
    })
    return result
