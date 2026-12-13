"""Independent evaluator must retain unresolved semantics and aggregate cap checks."""
import json
import sys
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent import AgentCase
from booking import BookingContract
from data import DATASET, DatasetReader, read_requests
from evidence import DefinitionJudgment, SnapshotIntent, select_snapshots
from evaluation.main import evaluate_case
from main import plan_case
from planning import MaterialGateJudgment, PlanningIntent
from reporting import _metric_row, csv_record, row_from_case, write_trace
from source_rules import Target, TextAuthority


class EvaluatorAuthorityTests(unittest.TestCase):
    def case(self):
        request = next(r for r in read_requests(DATASET / "sample_marketing_requests.csv")
                       if "Chicago holiday pickup slot" in r.question)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
            judgment = DefinitionJudgment(evidence.brief.sha256, None, "matching",
                "release qualifying outcome", 1, "hand-authored release cohort", True)
            planning = PlanningIntent(material_gate=MaterialGateJudgment("clear", "sourced", (request.case_id,)),
                booking=BookingContract("divisible", TextAuthority(request.case_id, request.question),
                                        target=Target("case")))
            plan = plan_case(request, reader, definition_judgments=(judgment,), planning_intent=planning)
        return evidence, plan, judgment

    def evaluation(self, evidence, plan, judgment):
        case = AgentCase(plan, (judgment,), (), (), "Source-based decision.", (), ())
        row = row_from_case(evidence, case)
        record = csv_record(row)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "trace.json"
            selected = select_snapshots(evidence, SnapshotIntent(), (judgment,))
            write_trace(path, evidence, case, 1, record, {"report_selection": asdict(selected)})
            trace = json.loads(path.read_bytes())
        return dict(row, _raw_record=record.decode()), trace

    def test_selected_primary_without_validated_semantic_judgment_needs_review(self):
        evidence, plan, judgment = self.case()
        row, trace = self.evaluation(evidence, plan, judgment)
        trace["definition_judgments"] = []
        verdict = evaluate_case(evidence.request, row, trace, evidence)
        self.assertEqual(verdict.status, "needs_review")
        self.assertTrue(any("selected primary definition lacks" in r for r in verdict.reasons))

    def test_metrics_cover_eligible_scopes_without_requiring_ineligible_histories(self):
        evidence, plan, judgment = self.case()
        row, trace = self.evaluation(evidence, plan, judgment)
        verdict = evaluate_case(evidence.request, row, trace, evidence)
        self.assertFalse(any("metric history cannot be paired" in reason for reason in verdict.reasons))
        excluded = next(candidate for candidate in plan.candidates
                        if not next(scope for scope in evidence.scopes
                                    if scope.scope_id == candidate.placement[0]).eligible)
        metrics = json.loads(row["decision_metrics_json"])
        metrics.extend(_metric_row(excluded, evidence.request))
        row["decision_metrics_json"] = json.dumps(metrics)
        bad = evaluate_case(evidence.request, row, trace, evidence)
        self.assertEqual(bad.status, "fail")
        self.assertTrue(any("decision metric belongs to an ineligible scope" in reason
                            for reason in bad.reasons))

    def test_shared_cap_omission_and_overspend_are_not_unconditional_passes(self):
        evidence, plan, judgment = self.case()
        placement = plan.allocations[0].placement
        quote = f"The shared cap for {placement[0]} {placement[1]} is USD 10."
        request = replace(evidence.request, question=evidence.request.question + " " + quote)
        evidence = replace(evidence, request=request)
        row, trace = self.evaluation(evidence, plan, judgment)
        missing = evaluate_case(request, row, trace, evidence)
        self.assertEqual(missing.status, "needs_review")
        self.assertIn("shared-cap wording lacks a validated aggregate authority", missing.reasons)
        trace["interpretation"] = {"planning": {"shared_caps": [{
            "cap_id": "shared-signed", "members": [list(placement)], "max_spend_usd": "10",
            "effective_on": request.as_of.isoformat(), "reported_on": request.as_of.isoformat(),
            "authority": {"source_id": request.case_id, "quote": quote, "bindings": []}}]}}
        exceeded = evaluate_case(request, row, trace, evidence)
        self.assertEqual(exceeded.status, "fail")
        self.assertIn("shared cap exceeded: shared-signed", exceeded.reasons)
        trace["interpretation"]["planning"]["shared_caps"][0]["authority"]["source_id"] = "invented"
        unsupported = evaluate_case(request, row, trace, evidence)
        self.assertEqual(unsupported.status, "fail")
        self.assertTrue(any("shared cap authority invalid" in r for r in unsupported.reasons))


if __name__ == "__main__":
    unittest.main()
