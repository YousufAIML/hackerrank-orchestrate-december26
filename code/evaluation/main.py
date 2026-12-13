"""Independent CSV, evidence, and trace evaluator for a complete agent run."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from decimal import Decimal
from datetime import date
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data import DatasetReader, DatedLimitTerm, Source, read_requests, current_ad_limits, visible_as_of
from citations import resolve_citation
from record_mappings import FieldMatch, RecordMapping, resolve_mapping
from model import ModelCallError
from creative_requests import creative_requested
from scenarios import partial_audit_requested, video_segment_requested, video_segment_contrast
from types import SimpleNamespace
from metrics import display_half_even, _per_outcome_quoted, signed_finance
from output_validator import validate_output, read_case_csv, parse_json_cell
from test_feasibility import proposed_test
from model import canonical


@dataclass(frozen=True)
class Verdict:
    case_id: str
    status: str
    reasons: tuple[str, ...]
    steps: tuple[str, ...] = ()


def _primary(report, delivery, request):
    if report is None or report.count is None:
        return None
    if request.objective == "cost_per_outcome":
        return Fraction(delivery.spend_usd) / report.count if report.count else None
    if request.objective == "max_confirmed_outcomes":
        return Fraction(report.count)
    if request.outcome_value_usd is None:
        return None  # option-specific signed finance is audited in the trace
    return Fraction(report.count) * (Fraction(request.outcome_value_usd) -
        Fraction(request.incentive_cost_usd or 0)) - Fraction(delivery.spend_usd)


def _secondary(report):
    if report is None or report.numerator is None or report.denominator in (None, 0):
        return None
    return Fraction(100 * report.numerator, report.denominator)


def _shared_cap_checks(trace, evidence, spent, fail, review):
    """Revalidate declared shared authority and recompute aggregate cap use."""
    raw = (trace.get("interpretation") or {}).get("planning", {}).get("shared_caps", ())
    if not raw and re.search(r"\b(?:shared|combined|pooled|joint)\s+(?:spend\s+)?"
                             r"(?:cap|ceiling|limit)\b", evidence.brief.text + " " +
                             evidence.request.question, re.I):
        review.append("shared-cap wording lacks a validated aggregate authority")
    known = {(d.scope_id, d.ad_id) for d in evidence.deliveries
             if visible_as_of(d, evidence.request.as_of).visible}
    grouped = {}
    for item in raw:
        try:
            cap_id = item["cap_id"]
            members = tuple(tuple(pair) for pair in item["members"])
            amount = Decimal(str(item["max_spend_usd"]))
            effective = date.fromisoformat(item["effective_on"])
            reported = date.fromisoformat(item["reported_on"])
            authority = item["authority"]
            quote, source_id = authority["quote"], authority["source_id"]
            if (not cap_id or not amount.is_finite() or amount < 0 or not members or
                    len(set(members)) != len(members) or not set(members) <= known):
                fail.append("shared cap has invalid amount or placement membership")
                continue
            if not visible_as_of(DatedLimitTerm(effective, reported, Source(source_id, None, cap_id)),
                                 evidence.request.as_of).visible:
                continue
            resolve_citation(evidence, source_id, quote)
            quoted = [Decimal(value.replace(",", "")) for value in re.findall(
                r"(?:\$\s*|\bUSD\s+)(\d[\d,]*(?:\.\d+)?)", quote, re.I)]
            if amount not in quoted:
                fail.append("shared cap dollar amount lacks exact source support: " + cap_id)
                continue
            resolved = []
            for binding in authority.get("bindings", ()):
                mapping = RecordMapping(binding["mapping_id"], binding["kind"],
                    binding["source_id"], binding["quote"], tuple(FieldMatch(**criterion)
                    for criterion in binding["criteria"]), tuple(binding["record_ids"]),
                    binding["judgment"])
                resolved.append(resolve_mapping(evidence, mapping))
            for scope_id, ad_id in members:
                scope_supported = scope_id in quote or any(r.mapping.kind == "scope" and
                    r.candidate_ids == (scope_id,) and not r.reason for r in resolved)
                ad_supported = ad_id in quote or any(r.mapping.kind == "ad" and
                    r.candidate_ids == (ad_id,) and not r.reason for r in resolved)
                if not (scope_supported and ad_supported):
                    review.append("shared cap membership needs source review: " + cap_id)
            grouped.setdefault(cap_id, []).append((effective, reported, amount, members))
        except (KeyError, ValueError, TypeError, ModelCallError) as exc:
            fail.append("shared cap authority invalid: " + str(exc))
    debits = trace.get("plan", {}).get("cap_debits", ())
    for cap_id, rows in grouped.items():
        latest = max((effective, reported) for effective, reported, _, _ in rows)
        current = [(amount, members) for effective, reported, amount, members in rows
                   if (effective, reported) == latest]
        if len(set(current)) != 1:
            review.append("conflicting equally current shared cap authority: " + cap_id)
            continue
        amount, members = current[0]
        total = sum((spent.get(member, Decimal(0)) for member in members), Decimal(0))
        if total > amount:
            fail.append("shared cap exceeded: " + cap_id)
        funded = {member for member in members if spent.get(member, Decimal(0)) > 0}
        recorded = {tuple(debit["placement"]) for debit in debits
                    if debit.get("cap_id") == "shared:" + cap_id}
        if funded != recorded:
            fail.append("shared cap debit coverage differs: " + cap_id)


def evaluate_case(request, row, trace, evidence) -> Verdict:
    fail, review, steps = [], [], []
    if trace is None or trace.get("state") != "finalized":
        return Verdict(request.case_id, "fail", ("finalized trace missing",))
    if trace.get("case_id") != request.case_id or trace.get("brief_sha256") != evidence.brief.sha256:
        fail.append("trace identity or brief hash differs")
    if trace.get("request_sha256") != hashlib.sha256(canonical(asdict(request))).hexdigest():
        fail.append("trace request hash differs")
    if trace.get("row") != row["_raw_record"] or hashlib.sha256(row["_raw_record"].encode()).hexdigest() != trace.get("csv_row_sha256"):
        fail.append("trace CSV row linkage differs")
    allocations = parse_json_cell(row["allocations_json"])
    funded_placements = {(a["scope"]["scope_id"], a["ad_variant_id"]) for a in allocations}
    metrics = parse_json_cell(row["decision_metrics_json"])
    refs = parse_json_cell(row["evidence_refs_json"])
    comparisons = parse_json_cell(row["comparisons_json"])
    creative_rows = parse_json_cell(row["creative_recommendations_json"])
    scopes = {r.scope_id: r for r in evidence.scopes}
    ads = {r.ad_id: r for r in evidence.ads}
    deliveries = {r.delivery_id: r for r in evidence.deliveries}
    primary = {r.report_id: r for r in evidence.outcomes}
    secondary = {r.report_id: r for r in evidence.secondary}
    known = ({request.case_id, evidence.brief.source.source_id} | set(scopes) | set(ads) |
             set(deliveries) | set(primary) | set(secondary) |
             {r.comparison_id for r in evidence.comparisons} |
             {r.segment_report_id for r in evidence.video_segments} |
             {limit.limit_id for _, revisions in current_ad_limits(evidence) for limit in revisions})
    for ref in refs:
        if ref["source_id"] not in known:
            fail.append("unknown evidence ID " + ref["source_id"])
    steps.append(f"trace & CSV row SHA-256 verified; {len(refs)} evidence refs resolved")
    selected = {}
    for entry in (trace.get("source_decisions") or {}).get("deliveries", []):
        source = entry["delivery"]["delivery_id"]
        delivery = deliveries.get(source)
        if delivery is None or not visible_as_of(delivery, request.as_of).visible:
            fail.append("delivery missing or after cutoff " + source)
            continue
        reports = {}
        for kind, catalog in (("primary", primary), ("secondary", secondary)):
            report_id = (entry[kind].get("report") or {}).get("report_id")
            report = catalog.get(report_id) if report_id else None
            if report_id and (report is None or report.delivery_id != source or
                              not visible_as_of(report, request.as_of).visible):
                fail.append(kind + " lineage or cutoff invalid " + str(report_id))
                report = None
            if report and kind == "primary" and (report.event != request.success_event or report.stage != "outcome"):
                fail.append("primary event/stage differs " + report_id)
            if report and kind == "secondary" and report.metric != request.secondary_metric:
                fail.append("secondary metric differs " + report_id)
            reports[kind] = report
        selected[source] = (delivery, reports)
    steps.append(f"cutoff <= {request.as_of.isoformat()} & lineage verified across {len(selected)} visible deliveries")
    verified_options = set()
    for option in trace.get("plan", {}).get("option_metrics", ()):
        placement = tuple(option["placement"])
        matching = [(delivery, reports) for delivery, reports in selected.values()
                    if (delivery.scope_id, delivery.ad_id) == placement and
                    delivery.delivery_id in option["historical_delivery_ids"]]
        limit_rows = [limit for key, rows in current_ad_limits(evidence) for limit in rows
                      if key == placement and limit.limit_id == option["option_id"]]
        if len(matching) != 1 or len(limit_rows) != 1:
            fail.append("option history or current signed price cannot be reconstructed")
            continue
        delivery, reports = matching[0]
        count = reports["primary"].count if reports["primary"] else None
        price = Decimal(option["price_usd"])
        if (count is None or count != option["confirmed_outcomes"] or
                delivery.spend_usd != Decimal(option["historical_spend_usd"]) or
                limit_rows[0].max_spend_usd != price or delivery.spend_usd <= 0):
            fail.append("option confirmed operands or price differ from source")
            continue
        expected = Fraction(price) * count / Fraction(delivery.spend_usd)
        if option["projected_outcomes"] != expected.numerator // expected.denominator:
            fail.append("option whole outcome projection differs")
            continue
        if request.objective == "net_value":
            contribution = Decimal(option["contribution_per_outcome_usd"])
            incentive = Decimal(option["incentive_per_outcome_usd"])
            if (not signed_finance(limit_rows[0].reason) or
                    not _per_outcome_quoted(limit_rows[0].reason, contribution, "contribution") or
                    (request.incentive_cost_usd is not None and incentive != request.incentive_cost_usd) or
                    (request.outcome_value_usd is not None and contribution != request.outcome_value_usd)):
                fail.append("option contribution/incentive authority differs")
                continue
            net = option["projected_outcomes"] * (Fraction(contribution) - Fraction(incentive)) - Fraction(price)
            if Fraction(option["projected_net_value_usd"]) != net:
                fail.append("option projected net value differs")
                continue
        verified_options.add(placement)
    by_placement = {}
    for item in metrics:
        key = (item["scope"]["scope_id"], item["ad_variant_id"])
        if key[0] not in scopes or not scopes[key[0]].eligible:
            fail.append("decision metric belongs to an ineligible scope: " + key[0])
        by_placement.setdefault(key, []).append(item)
        if Fraction(item["secondary"]["limit"]) != Fraction(request.secondary_limit_pct):
            fail.append("secondary limit differs from request")
        expected_unit = "count" if request.objective == "max_confirmed_outcomes" else "USD"
        if item["primary"]["unit"] != expected_unit:
            fail.append("primary metric unit differs: " + str(item["primary"]["unit"]))
    for source, (delivery, reports) in selected.items():
        if delivery.scope_id not in scopes or not scopes[delivery.scope_id].eligible:
            continue
        entries = by_placement.get((delivery.scope_id, delivery.ad_id), [])
        if len(entries) != 1:
            review.append("metric history cannot be paired uniquely: " + source)
            continue
        item = entries[0]
        p, s = reports["primary"], reports["secondary"]
        pvalue, svalue = _primary(p, delivery, request), _secondary(s)
        expected_primary_status = ("unavailable" if p is None else "pending" if p.count is None
            else "unavailable" if request.objective == "cost_per_outcome" and p.count == 0
            else "unavailable" if request.objective == "net_value" and request.outcome_value_usd is None
            else "confirmed")
        if not (request.objective == "net_value" and request.outcome_value_usd is None) and item["primary"]["status"] != expected_primary_status:
            fail.append("primary status differs: " + source)
        expected_secondary_status = ("unavailable" if s is None else "pending"
            if s.numerator is None or s.denominator is None else "unavailable"
            if s.denominator == 0 else "confirmed")
        if item["secondary"]["status"] != expected_secondary_status:
            fail.append("secondary status differs: " + source)
        if (request.objective == "net_value" and request.outcome_value_usd is None and
                (delivery.scope_id, delivery.ad_id) in funded_placements and
                (delivery.scope_id, delivery.ad_id) not in verified_options):
            review.append("option-scoped finance needs trace audit")
        elif item["primary"]["value"] != (display_half_even(pvalue) if pvalue is not None else None):
            fail.append("primary calculation differs: " + source)
        if item["secondary"]["value"] != (display_half_even(svalue) if svalue is not None else None):
            fail.append("secondary calculation differs: " + source)
        if s is not None and (item["secondary"].get("numerator") != s.numerator or
                             item["secondary"].get("denominator") != s.denominator):
            fail.append("secondary counts differ: " + source)
        passes = None if svalue is None else (svalue <= Fraction(request.secondary_limit_pct)
            if request.secondary_operator == "<=" else svalue >= Fraction(request.secondary_limit_pct))
        if item["secondary"]["meets_limit"] != passes:
            fail.append("secondary threshold differs: " + source)
        if reports["primary"] is not None and delivery.scope_id in scopes and scopes[delivery.scope_id].eligible:
            definition = reports["primary"].measurement_definition
            judgments = trace.get("definition_judgments", ())
            if not any(j.get("brief_sha256") == evidence.brief.sha256 and
                       j.get("definition") == definition and j.get("relation") == "matching"
                       for j in judgments):
                review.append("selected primary definition lacks a confirmed compatible judgment: " + source)
    steps.append(f"metrics & secondary limit ({request.secondary_metric} {request.secondary_operator} "
                 f"{request.secondary_limit_pct}%) reconstructed across {len(metrics)} eligible placement rows")
    spent = {}
    for a in allocations:
        placement = (a["scope"]["scope_id"], a["ad_variant_id"])
        amount = Decimal(str(a["allocation_usd"]))
        if placement in spent:
            fail.append("placement funded repeatedly: " + "/".join(placement))
        spent[placement] = amount
        scope, ad = scopes.get(placement[0]), ads.get(placement[1])
        if scope is None or scope.eligible is not True or ad is None or ad.ad_source != "campaign" or ad.campaign_id != request.campaign_id:
            fail.append("ineligible funded placement: " + "/".join(placement))
        local = [(d, reports) for d, reports in selected.values()
                 if (d.scope_id, d.ad_id) == placement]
        if not any(reports["primary"] is not None and reports["primary"].count is not None and
                   reports["primary"].count > 0 and
                   _secondary(reports["secondary"]) is not None and
                   (_secondary(reports["secondary"]) <= Fraction(request.secondary_limit_pct)
                    if request.secondary_operator == "<=" else
                    _secondary(reports["secondary"]) >= Fraction(request.secondary_limit_pct))
                   for d, reports in local):
            fail.append("funding lacks confirmed passing primary/secondary: " + "/".join(placement))
    for scope in evidence.scopes:
        total = sum((v for (s, _), v in spent.items() if s == scope.scope_id), Decimal(0))
        if scope.max_spend_usd is not None and total > scope.max_spend_usd:
            fail.append("scope cap exceeded: " + scope.scope_id)
    for placement, revisions in current_ad_limits(evidence):
        if len(revisions) == 1 and revisions[0].max_spend_usd is not None and spent.get(placement, Decimal(0)) > revisions[0].max_spend_usd:
            fail.append("ad cap exceeded: " + "/".join(placement))
    comparison_rows = {}
    assignment_rows = {}
    for assignment in evidence.comparisons:
        if visible_as_of(assignment, request.as_of).visible:
            comparison_rows.setdefault(assignment.comparison_id, set()).add(assignment.arm_id)
            assignment_rows[(assignment.comparison_id, assignment.arm_id)] = assignment
    for comparison in comparisons:
        if comparison["status"] == "analyzed":
            if comparison["comparison_id"] not in comparison_rows or not set(comparison["arms"]) <= comparison_rows[comparison["comparison_id"]]:
                fail.append("completed comparison membership or cutoff differs")
            traced = next((c for c in trace.get("comparisons", ())
                           if c["comparison_id"] == comparison["comparison_id"]), None)
            if traced is None or traced["state"] != "computed":
                fail.append("completed comparison has no computed arm facts")
            else:
                for arm in traced["arms"]:
                    assignment = assignment_rows.get((comparison["comparison_id"], arm["arm_id"]))
                    selected_arm = selected.get(arm["delivery_id"])
                    if assignment is None or assignment.delivery_id != arm["delivery_id"] or selected_arm is None:
                        fail.append("comparison arm delivery join differs")
                        continue
                    delivery, reports = selected_arm
                    expected_primary = _primary(reports["primary"], delivery, request)
                    expected_secondary = _secondary(reports["secondary"])
                    if request.objective != "net_value" or request.outcome_value_usd is not None:
                        if arm["primary_value"] != (str(display_half_even(expected_primary)) if expected_primary is not None else None):
                            fail.append("comparison primary arm calculation differs")
                    if arm["secondary_value"] != (str(display_half_even(expected_secondary)) if expected_secondary is not None else None):
                        fail.append("comparison secondary arm calculation differs")
        else:
            base_id = comparison.get("base_ad_id")
            base = ads.get(base_id)
            if base is None or base.campaign_id != request.campaign_id:
                fail.append("proposed test control is not a campaign ad")
                continue
            expected = proposed_test(request, Decimal(row["unallocated_budget_usd"]), base, evidence)
            if expected is None:
                fail.append("proposed test lacks request authority")
            elif any(comparison.get(k) != expected.get(k) for k in
                     ("estimated_cost_usd", "available_for_test_usd", "fits_budget", "fits_deadline")
                     if k in comparison or k in expected):
                fail.append("proposed test cost or timing differs from request terms")
            if re.search(r"\btimestamp\b", request.question, re.I):
                timed = [observation for item in trace.get("creative_reviews", ())
                         for observation in item.get("observations", ())
                         if item.get("ad_id") == base_id and observation.get("frame_id")
                         and observation.get("timestamp_ms") is not None
                         and observation.get("source_id") == comparison.get("timing_source_id")]
                note = comparison.get("timing_note", "")
                if not timed or not note:
                    review.append("proposed edit timestamp lacks inspected frame authority")
                elif not any(str(display_half_even(Fraction(observation["timestamp_ms"], 1000)))
                             in note for observation in timed) or "nominal" not in note.lower():
                    fail.append("proposed edit timestamp misstates inspected frame certainty")
    observations = {(o["ad_id"], o["source_id"], o.get("quote") or o.get("frame_id") or o["description"])
        for review_item in trace.get("creative_reviews", ()) for o in review_item.get("observations", ())}
    for creative in creative_rows:
        if (creative["ad_variant_id"], creative.get("source_id"), creative.get("reference")) not in observations:
            fail.append("creative recommendation lacks inspected source observation")
    if not creative_rows and creative_requested(request.question):
        review.append("requested creative analysis lacks an inspected recommendation")
    if partial_audit_requested(request.question) and not all(
            token in row["rationale"].lower() for token in ("best-case", "worst-case", "confirmed final audit")):
        review.append("requested partial-audit scenario or confirmation requirement is missing")
    if video_segment_requested(request.question):
        reviewed = [SimpleNamespace(observations=[SimpleNamespace(**observation)
                    for observation in item.get("observations", ())])
                    for item in trace.get("creative_reviews", ())]
        contrast = video_segment_contrast(evidence, reviewed)
        if contrast is None:
            review.append("requested video segment contrast lacks inspected, cutoff-valid cohorts")
        elif not all(token in row["rationale"] for token in (
                contrast.opening_report_id, contrast.later_report_id,
                str(display_half_even(contrast.opening_per_100)),
                str(display_half_even(contrast.later_per_100)))):
            fail.append("video segment comparison differs from source arithmetic")
    debits = trace.get("plan", {}).get("cap_debits", [])
    seen_debits = set()
    for debit in debits:
        key = (debit["cap_id"], tuple(debit["placement"]))
        if key in seen_debits:
            fail.append("applicable cap debited repeatedly")
        seen_debits.add(key)
        if Decimal(debit["amount_usd"]) != spent.get(tuple(debit["placement"])):
            fail.append("cap debit amount differs from allocation")
        if Decimal(debit["remaining_usd"]) < 0:
            fail.append("negative cap headroom")
    _shared_cap_checks(trace, evidence, spent, fail, review)
    steps.append(f"allocations ({len(allocations)}) & budget reconciled ({row['unallocated_budget_usd']} USD unallocated); "
                 "scope/ad/shared caps verified")
    if comparisons:
        steps.append(f"comparisons verified ({sum(c['status'] == 'analyzed' for c in comparisons)} analyzed, "
                     f"{sum(c['status'] == 'proposed' for c in comparisons)} proposed)")
    if creative_rows:
        steps.append(f"creative recommendations verified ({len(creative_rows)} rows backed by {len(observations)} observations)")
    review.extend((trace.get("interpretation") or {}).get("validation_issues", ()))
    review.extend(trace.get("model_errors", ()))
    review.extend(trace.get("review_reasons", ()))
    if trace.get("interpretation") is None:
        review.append("model interpretation unresolved")
    return Verdict(request.case_id, "fail" if fail else "needs_review" if review else "pass",
                   tuple(dict.fromkeys(fail + review)), tuple(steps))


def evaluate_run(output_csv, requests_csv, trace_dir, report_path):
    contract = validate_output(output_csv, requests_csv, strict=True)
    requests = read_requests(requests_csv)
    parsed = read_case_csv(output_csv, output=True)
    raw = Path(output_csv).read_bytes().splitlines(keepends=True)
    verdicts = []
    with DatasetReader() as reader:
        for index, request in enumerate(requests, 1):
            row = parsed.rows.get(request.case_id)
            if row is None:
                verdicts.append(Verdict(request.case_id, "fail", ("missing CSV row",)))
                continue
            row["_raw_record"] = raw[index].decode("utf-8") if index < len(raw) else ""
            path = Path(trace_dir) / (request.case_id + ".json")
            trace = json.loads(path.read_bytes()) if path.exists() else None
            issues = [issue for issue in contract.issues if issue.startswith(request.case_id + ' ')]
            if issues:
                verdicts.append(Verdict(request.case_id, "fail", tuple(issues)))
                continue
            try:
                verdicts.append(evaluate_case(request, row, trace, reader.load_case(request)))
            except (KeyError, ValueError, TypeError, IndexError) as exc:
                verdicts.append(Verdict(request.case_id, "fail", ("evaluator reconstruction error: " + str(exc),)))
    counts = Counter(v.status for v in verdicts)
    lines = ["# Independent label-free evaluation", "", f"Requests: {len(requests)}; " +
             ", ".join(f"{key}: {counts[key]}" for key in ("pass", "needs_review", "fail")), ""]
    if contract.issues:
        lines += ["## CSV contract issues", "", *["- " + issue for issue in contract.issues], ""]
    cold_dir = Path(trace_dir).parent.parent / "final-generation" / "traces"
    for verdict in verdicts:
        lines.append(f"## {verdict.case_id}: {verdict.status}")
        lines.append("")
        if verdict.reasons:
            lines.extend("- " + reason for reason in verdict.reasons)
        elif verdict.status == "pass":
            lines.append("- pass: all evidence, cutoff, metric, cap, and trace-linkage checks succeeded")
        if any("validated cache miss; provider access disabled" in r for r in verdict.reasons):
            cold_path = cold_dir / (verdict.case_id + ".json")
            if cold_path.exists():
                cold = json.loads(cold_path.read_bytes())
                for err in cold.get("model_errors", ()):
                    lines.append("- cold_generation_error: " + err)
        for step in verdict.steps:
            lines.append("- step: " + step)
        lines.append("")
    Path(report_path).parent.mkdir(parents=True, exist_ok=True)
    Path(report_path).write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return verdicts, contract


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_csv", type=Path)
    parser.add_argument("requests_csv", type=Path)
    parser.add_argument("--traces", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    verdicts, contract = evaluate_run(args.output_csv, args.requests_csv, args.traces, args.report)
    print(json.dumps({"cases": len(verdicts), "contract_issues": len(contract.issues),
                      "verdicts": dict(Counter(v.status for v in verdicts))}, indent=2))


if __name__ == "__main__":
    main()
