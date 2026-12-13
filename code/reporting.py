"""Serialize one runtime case and retain a durable, source-linked case trace."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
from dataclasses import asdict
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from data import CaseEvidence, visible_as_of, current_ad_limits
from metrics import display_half_even, sum_decimal_exact
from model import canonical
from planning import Plan
from scenarios import (partial_audit_requested, partial_audit_scenario,
                       video_segment_requested, video_segment_contrast,
                       requested_scenarios)
from test_feasibility import proposed_test

HEADER = ("case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale")


def _number(value):
    return None if value is None else float(display_half_even(value))


def _metric_row(candidate, request):
    result = []
    for fact in candidate.facts:
        result.append({"ad_variant_id": candidate.placement[1],
            "scope": {"scope_id": candidate.placement[0]}, "spend_usd": float(fact.spend_usd),
            "qualifying_outcomes": fact.qualifying_count,
            "primary": {"name": request.objective, "value": _number(fact.primary_value),
                        "unit": "USD" if request.objective != "max_confirmed_outcomes" else "count",
                        "status": fact.primary_status},
            "secondary": {"name": request.secondary_metric, "value": _number(fact.secondary_pct),
                          "unit": "percent", "status": fact.secondary_status,
                          "operator": request.secondary_operator, "limit": float(request.secondary_limit_pct),
                          "meets_limit": fact.secondary_meets_limit,
                          "numerator": fact.secondary_numerator,
                          "denominator": fact.secondary_denominator}})
    return result


def row_from_case(evidence: CaseEvidence, case) -> dict[str, str]:
    """Numbers come from typed facts. Model prose can only be used after source validation."""
    request, plan = evidence.request, case.plan
    allocations = [{"ad_variant_id": a.placement[1], "scope": {"scope_id": a.placement[0]},
                    "allocation_usd": float(a.amount_usd)} for a in plan.allocations]
    eligible_scopes = {scope.scope_id for scope in evidence.scopes if scope.eligible}
    metrics = [row for candidate in plan.candidates if candidate.placement[0] in eligible_scopes
               for row in _metric_row(candidate, request)]
    refs = {request.case_id: "Request budget, objective, limit, and requested decisions"}
    for scope in evidence.scopes:
        if scope.eligible:
            refs[scope.scope_id] = "Eligible client scope and its signed remaining dollar capacity"
    for candidate in plan.candidates:
        if candidate.placement[0] in eligible_scopes:
            refs[candidate.placement[1]] = "Campaign ad considered in an eligible scope"
    funded = {allocation.placement for allocation in plan.allocations}
    for scope_id, ad_id in funded:
        refs[scope_id] = "Eligible scope and signed dollar capacity for " + scope_id
        refs[ad_id] = "Campaign creative for funded placement " + scope_id + "/" + ad_id
    for placement, revisions in current_ad_limits(evidence):
        if placement[0] in eligible_scopes:
            for limit in revisions:
                refs[limit.limit_id] = "Visible active ad capacity for " + "/".join(placement)
    for candidate in plan.candidates:
        for fact in candidate.facts:
            for source in fact.delivery_ids:
                refs[source] = "Historical delivery for " + "/".join(candidate.placement)
            for source in fact.primary_source_ids:
                refs[source] = "Selected primary report for " + "/".join(candidate.placement)
            for source in fact.secondary_source_ids:
                refs[source] = "Selected secondary report for " + "/".join(candidate.placement)
    if case.intent is not None:
        for option in case.intent.planning.fixed_options:
            refs[option.authority.source_id] = "Current whole-option price for " + "/".join(option.placement)
            if option.projection is not None:
                refs[option.projection.authority.source_id] = "Request authorization for historical whole-count projection"
        for term in case.intent.metric.scoped_terms:
            refs[term.source_id] = "Signed " + term.kind + " term for " + "/".join(term.placement)
    creative = []
    segment_contrast = video_segment_contrast(evidence, case.creative_reviews)
    creative_checks = {check.requirement_id: check for check in
                       (case.intent.creative_checks if case.intent else ())}
    for review in case.creative_reviews:
        for observation in review.observations:
            refs[observation.source_id] = "Inspected creative observation: " + observation.description
        if review.observations:
            observation = next((o for o in review.observations if o.frame_id), review.observations[0])
            check = creative_checks.get(review.requirement_id)
            ad = next((ad for ad in evidence.ads if ad.ad_id == review.ad_id), None)
            if check is None and ad is not None and ad.ad_source == "peer":
                change = "Use the inspected peer element as a comparison input; test only one client-approved change"
            elif check is None:
                change = "Test one change informed by this inspected element while keeping other elements fixed"
            elif check.purpose == "future_test":
                change = "Test one alternative to the inspected element while keeping the other elements fixed"
            elif review.clearance == "clear":
                change = "Keep the inspected element"
            else:
                change = "Review this element before using it in a new test"
            recommendation = {"ad_variant_id": review.ad_id, "element": review.requirement,
                              "proposed_change": change,
                              "reference": observation.quote or observation.frame_id or observation.description,
                              "source_id": observation.source_id}
            if segment_contrast and observation.source_id in (
                    segment_contrast.opening_report_id, segment_contrast.later_report_id):
                recommendation["reason"] = (
                    f"Inspected opening {segment_contrast.opening_clicks}/"
                    f"{segment_contrast.opening_playbacks} CTA clicks/playbacks versus later selector "
                    f"{segment_contrast.later_clicks}/{segment_contrast.later_playbacks}; "
                    "the segment contrast does not prove a future creative edit will lift orders.")
            creative.append(recommendation)
    comparisons = []
    for comparison in case.comparisons:
        if comparison.state != "computed" or len(comparison.arms) < 2:
            continue
        arms = comparison.arms
        report_by_id = {report.report_id: report for report in evidence.outcomes}
        delivery_by_id = {delivery.delivery_id: delivery for delivery in evidence.deliveries}
        arm_counts = [report_by_id[a.outcome_source_ids[0]].count
                      if len(a.outcome_source_ids) == 1 and a.outcome_source_ids[0] in report_by_id else None
                      for a in arms]
        arm_spends = [delivery_by_id[a.delivery_id].spend_usd
                      if a.delivery_id in delivery_by_id else None for a in arms]
        finding = "; ".join(f"{a.arm_id}: confirmed outcomes {count}, "
                            f"historical spend USD {spend}, "
                            f"{request.objective} {a.primary_value} [{a.primary_status}], "
                            f"{request.secondary_metric} {a.secondary_value}% [{a.secondary_status}], "
                            f"limit {request.secondary_operator} {request.secondary_limit_pct}% "
                            f"pass {a.meets_limit}, delivery {a.delivery_id}"
                            for a, count, spend in zip(arms, arm_counts, arm_spends))
        if (len(arms) == 2 and arm_spends[0] == arm_spends[1]
                and all(count is not None for count in arm_counts)):
            higher = max(arm_counts)
            lower = min(arm_counts)
            if lower > 0:
                observed_lift = Fraction(100 * (higher - lower), lower)
                finding += (f"; at equal spend the higher count is "
                            f"{display_half_even(observed_lift)}% above the lower count. "
                            "This contrast does not isolate any creative feature changed together.")
        comparisons.append({"status": "analyzed", "comparison_id": comparison.comparison_id,
                            "arms": [a.arm_id for a in arms],
                            "varied": list(comparison.changed_elements) or ["assigned ad"],
                            "held_fixed": list(comparison.held_fixed) or ["recorded assignment"],
                            "finding": finding})
        refs[comparison.comparison_id] = "Visible completed arm assignments"
        for arm in arms:
            refs[arm.delivery_id] = "Completed comparison arm delivery " + arm.arm_id
    base_ad = next((a for a in evidence.ads if a.ad_id in {x.placement[1] for x in plan.allocations}), None)
    if re.search(r"\btimestamp\b", request.question, re.I):
        inspected = {review.ad_id for review in case.creative_reviews
                     if any(observation.frame_id and observation.timestamp_ms is not None
                            for observation in review.observations)}
        timed_ad = next((ad for ad in evidence.ads if ad.ad_id in inspected
                         and ad.campaign_id == request.campaign_id and ad.ad_source == "campaign"), None)
        if timed_ad is not None:
            base_ad = timed_ad
    if base_ad is None:
        base_ad = next((a for a in evidence.ads if a.campaign_id == request.campaign_id and
                        a.ad_source == "campaign"), None)
    proposal = proposed_test(request, plan.unallocated_budget_usd, base_ad, evidence)
    if proposal is not None:
        if re.search(r"\btimestamp\b", request.question, re.I):
            timed = [observation for review in case.creative_reviews
                     for observation in review.observations
                     if review.ad_id == proposal["base_ad_id"] and observation.frame_id
                     and observation.timestamp_ms is not None]
            if timed:
                observed = min(timed, key=lambda item: item.timestamp_ms)
                proposal["timing_note"] = (
                    f"Approximately {display_half_even(Fraction(observed.timestamp_ms, 1000))}s "
                    "at an inspected frame; timing uses the nominal frame index and does not "
                    "certify exact playback time.")
                proposal["timing_source_id"] = observed.source_id
                refs[observed.source_id] = "Inspected nominal frame for the proposed edit timestamp"
        comparisons.append(proposal)
        refs[request.case_id] = "Request authorizes the proposed comparison and any stated test terms"
        refs[proposal["base_ad_id"]] = "Current campaign ad used as the proposal's control"
        if proposal.get("price_source_id") not in (None, request.case_id):
            refs[proposal["price_source_id"]] = "Current signed source for test price and timing"
    evidence_refs = [{"source_id": key, "detail": value} for key, value in sorted(refs.items())]
    if sum_decimal_exact(tuple(a.amount_usd for a in plan.allocations) +
                         (plan.unallocated_budget_usd,)) != request.budget_usd:
        raise ValueError("plan budget does not reconcile")
    scenario = []
    if proposal and "per_arm_usd" in proposal and re.search(r"each arm|per arm|shortfall|room remains", request.question, re.I):
        room = Fraction(plan.unallocated_budget_usd) / 2
        minimum = Fraction(Decimal(str(proposal["per_arm_usd"])))
        scenario.append(f"Equal arms can use USD {display_half_even(room)} each from the unallocated balance; "
                        f"the per-arm shortfall against the sourced minimum is USD "
                        f"{display_half_even(max(Fraction(0), minimum - room))}.")
    if segment_contrast:
        scenario.append(
            f"Inspected opening segment {segment_contrast.opening_report_id}: "
            f"{segment_contrast.opening_clicks}/{segment_contrast.opening_playbacks} CTA clicks per playback, "
            f"or {display_half_even(segment_contrast.opening_per_100)} per 100. "
            f"Later selector segment {segment_contrast.later_report_id}: "
            f"{segment_contrast.later_clicks}/{segment_contrast.later_playbacks}, "
            f"or {display_half_even(segment_contrast.later_per_100)} per 100. "
            "These served cohorts differ; a single opening edit needs a new controlled test "
            "and confirmed fulfilled-order and uninstall results after settlement.")
    elif video_segment_requested(request.question):
        scenario.append("The requested segment contrast needs review because inspected frames "
                        "could not be uniquely joined to two visible playback cohorts.")
    if re.search(r"maximum tolerable|largest permitted|how many .* (?:late|failed|rejected)|"
                 r"largest (?:number|count) of [^.]*\b(?:late|failed|rejected)\b[^.]*\b(?:tolerate|allow)",
                 request.question, re.I):
        funded = {a.placement for a in plan.allocations}
        for candidate in plan.candidates:
            if candidate.placement not in funded:
                continue
            for fact in candidate.facts:
                if fact.secondary_denominator is None or fact.secondary_denominator == 0:
                    continue
                boundary = Fraction(request.secondary_limit_pct) * fact.secondary_denominator / 100
                integer = (boundary.numerator // boundary.denominator if request.secondary_operator == "<="
                           else -(-boundary.numerator // boundary.denominator))
                scenario.append(f"For {'/'.join(candidate.placement)}, the confirmed reviewed cohort of "
                                f"{fact.secondary_denominator} permits "
                                f"{'at most' if request.secondary_operator == '<=' else 'at least'} "
                                f"{integer} qualifying secondary events at {request.secondary_limit_pct}%.")
    partial = partial_audit_scenario(evidence, plan)
    if partial is not None:
        refs[partial.report_id] = "Pending secondary audit used only for the requested scenario"
        refs[request.case_id] = "Request supplies fixed-cohort scenario bounds and the secondary limit"
        scenario.append(f"For pending audit {partial.report_id}, the fixed cohort of {partial.cohort} "
                        f"has {partial.adjudicated} adjudicated and {partial.unresolved} unresolved; "
                        f"{partial.observed_failures} observed misroutes give best-case "
                        f"{display_half_even(partial.best_pct)}% and worst-case "
                        f"{display_half_even(partial.worst_pct)}%. At most "
                        f"{partial.additional_tolerable} additional misroutes can meet the "
                        f"{request.secondary_limit_pct}% bound. A confirmed final audit is still "
                        "required before that pending placement can be funded.")
    elif partial_audit_requested(request.question):
        scenario.append("The requested partial-audit bound needs review because its cohort or "
                        "pending report could not be uniquely verified.")
    for statement in requested_scenarios(evidence, plan, proposal):
        scenario.append(statement.text)
        for source_id in statement.source_ids:
            refs.setdefault(source_id, "Source operand for requested arithmetic scenario")
    evidence_refs = [{"source_id": key, "detail": value} for key, value in sorted(refs.items())]
    rationale = (case.rationale or "Decision requires evidence review.") + (" " + " ".join(scenario) if scenario else "")
    cells = {"case_id": request.case_id, "unallocated_budget_usd": str(plan.unallocated_budget_usd),
             "rationale": rationale}
    for column, value in (("allocations_json", allocations), ("decision_metrics_json", metrics),
                          ("creative_recommendations_json", creative),
                          ("comparisons_json", comparisons), ("evidence_refs_json", evidence_refs)):
        cells[column] = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return cells


def write_trace(path: Path, evidence: CaseEvidence, case, row_number: int, csv_line: bytes,
                diagnostic: dict | None = None) -> None:
    """Atomic checkpoint. The row hash covers its exact UTF-8 bytes including LF."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"schema_version": 1, "case_id": evidence.request.case_id,
            "request_sha256": hashlib.sha256(canonical(asdict(evidence.request))).hexdigest(),
            "brief_sha256": evidence.brief.sha256, "as_of": evidence.request.as_of,
            "state": "finalized", "row_number": row_number,
            "csv_row_sha256": hashlib.sha256(csv_line).hexdigest(),
            "source_decisions": diagnostic.get("report_selection") if diagnostic else None,
            "tool_activity": diagnostic.get("tool_activity", []) if diagnostic else [],
            "model_calls": [asdict(c) for c in case.calls],
            "model_attempts": diagnostic.get("model_attempts", []) if diagnostic else [],
            "interpretation": asdict(case.intent) if case.intent else None,
            "definition_judgments": [asdict(j) for j in case.definition_judgments],
            "creative_reviews": [asdict(r) for r in case.creative_reviews],
            "comparisons": [asdict(c) for c in case.comparisons],
            "plan": asdict(case.plan), "review_reasons": list(case.plan.review_reasons) + list(case.review_reasons),
            "business_holds": list(case.plan.review_reasons) +
                [reason for reason in case.review_reasons if reason not in case.model_errors],
            "model_errors": list(case.model_errors),
            "row": csv_line.decode("utf-8")}
    temp = path.with_suffix(".tmp")
    temp.write_bytes(canonical(data) + b"\n")
    os.replace(temp, path)


def csv_record(row: dict[str, str]) -> bytes:
    import io
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow([row[name] for name in HEADER])
    return output.getvalue().encode("utf-8")
