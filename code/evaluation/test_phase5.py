"""Production CSV and independent-evaluator checks on release requests."""
import csv
import copy
import json
import sys
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent import AgentCase
from data import DATASET, DatasetReader, current_ad_limits, read_requests
from evidence import SnapshotIntent, select_snapshots
from evaluation.main import evaluate_case
from main import plan_case
from output_validator import CaseValidation, validate_output
from reporting import HEADER, csv_record, row_from_case, write_trace
from test_feasibility import proposed_test
from model import ModelCallError, ModelConfig, ModelGateway
from interpretation import validate_intent
from smoke_artifacts import SmokeArtifacts
from usage import summarize_attempts


class Phase5OfflineTests(unittest.TestCase):
    def test_saved_optional_peer_check_stays_local_and_current_check_does_not(self):
        draft = json.loads((Path(__file__).parent / "fixtures/pilot_case33_optional_peer.json")
                           .read_text(encoding="utf-8"))
        request = next(r for r in read_requests(DATASET / "sample_marketing_requests.csv")
                       if "borrow that angle" in r.question)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
            parsed = validate_intent(draft, evidence)
            self.assertEqual(parsed.planning.material_gate.state, "clear")
            self.assertFalse(parsed.creative_checks)
            self.assertEqual(len(parsed.validation_issues), 1)
            self.assertIn("future creative test not inspected", parsed.validation_issues[0])
            current = copy.deepcopy(draft)
            current["creative_checks"][0]["purpose"] = "current_booking"
            with self.assertRaisesRegex(ModelCallError, "mapping references"):
                validate_intent(current, evidence)

    def test_saved_optional_video_without_bounds_cannot_clear_current_requirement(self):
        draft = json.loads((Path(__file__).parent / "fixtures/pilot_case34_optional_timing.json")
                           .read_text(encoding="utf-8"))
        request = next(r for r in read_requests(DATASET / "sample_marketing_requests.csv")
                       if "CTA clicks per 100 playbacks" in r.question)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
            parsed = validate_intent(draft, evidence)
            self.assertFalse(parsed.creative_checks)
            self.assertIn("invalid video bounds", parsed.validation_issues[0])
            current = copy.deepcopy(draft)
            current["creative_checks"][0]["purpose"] = "current_booking"
            with self.assertRaisesRegex(ModelCallError, "invalid video bounds"):
                validate_intent(current, evidence)

    def test_saved_request_secondary_guardrail_is_case_wide_without_mapping(self):
        draft = json.loads((Path(__file__).parent / "fixtures/pilot_case636_request_guardrail.json")
                           .read_text(encoding="utf-8"))
        request = next(r for r in read_requests(DATASET / "sample_marketing_requests.csv")
                       if "Northeast rollout cap" in r.question)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
            parsed = validate_intent(draft, evidence)
            guardrails = [r for r in parsed.restrictions if r.kind == "secondary_metric_guardrail"]
            self.assertEqual(len(guardrails), 1)
            self.assertEqual(guardrails[0].target.kind, "case")
            bad = copy.deepcopy(draft)
            guardrail = next(r for r in bad["restrictions"]
                             if r["kind"] == "secondary_metric_guardrail")
            guardrail["citation"]["quote"] = guardrail["citation"]["quote"].replace('"6"', '"9"')
            with self.assertRaisesRegex(ModelCallError, "different field|citation lacks"):
                validate_intent(bad, evidence)

    def test_saved_signed_block_citations_bind_their_own_placements(self):
        # This interpretation draft was rejected during the cold sample run.
        # The active signed row already identifies its scope/ad join, while an
        # unrelated case mapping must not become its placement selector.
        fixture = Path(__file__).parent / "fixtures/pilot_case17_signed_blocks.json"
        draft = json.loads(fixture.read_text(encoding="utf-8"))
        request = next(r for r in read_requests(DATASET / "sample_marketing_requests.csv")
                       if "which message can travel" in r.question)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
            parsed = validate_intent(draft, evidence)
            self.assertEqual(len(parsed.planning.blocked_placements), 3)
            self.assertEqual(set(parsed.planning.blocked_placements),
                {(row.scope_id, row.ad_id) for row in evidence.ad_limits})
            invented = copy.deepcopy(draft)
            invented["blocked_placements"][0]["citation"]["source_id"] = "ad-limit_invented"
            with self.assertRaisesRegex(ModelCallError, "unknown or inapplicable citation source"):
                validate_intent(invented, evidence)
            wrong_row = copy.deepcopy(draft)
            wrong_row["blocked_placements"][0]["citation"]["source_id"] = (
                draft["blocked_placements"][1]["citation"]["source_id"])
            with self.assertRaisesRegex(ModelCallError, "unknown or inapplicable citation source"):
                validate_intent(wrong_row, evidence)

    def test_bounded_feedback_preserves_invalid_attempt_and_reuses_valid_cache(self):
        class Transport:
            def __init__(self):
                self.prompts = []

            def send(self, *, model, prompt, **kwargs):
                self.prompts.append(prompt)
                return {"status": "completed", "model": model,
                    "output": [{"type": "message", "content": [{"type": "output_text",
                               "text": json.dumps({"fact_ids": ["fact"]})}]}],
                    "usage": {"input_tokens": 100, "output_tokens": 10,
                              "input_tokens_details": {"cached_tokens": 0,
                                                       "cache_write_tokens": 80},
                              "output_tokens_details": {"reasoning_tokens": 3}}}

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            config = ModelConfig("openai", {"rationale": "gpt-6.1-terra"},
                                 {"rationale": "low"}, "")
            transport = Transport()
            gateway = ModelGateway(config, path / "cache", transport,
                artifacts=SmokeArtifacts(path / "diagnostics", ()), max_attempts=2)
            calls = 0
            def validator(value):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise ModelCallError("unsupported source citation")
            self.assertEqual(gateway.call("rationale", {"required_fact_ids": ["fact"]}, validator=validator),
                             {"fact_ids": ["fact"]})
            self.assertEqual(len(transport.prompts), 2)
            self.assertIn("unsupported source citation", transport.prompts[1])
            self.assertEqual(len(list((path / "diagnostics/failures").glob("*.json"))), 1)
            self.assertEqual(gateway.records[0].attempts, 2)
            cold_attempts = len(transport.prompts)
            disabled = ModelGateway(config, path / "cache", transport,
                artifacts=SmokeArtifacts(path / "warm", ()), allow_provider=False, max_attempts=1)
            self.assertEqual(disabled.call("rationale", {"required_fact_ids": ["fact"]}),
                             {"fact_ids": ["fact"]})
            self.assertEqual(len(transport.prompts), cold_attempts)
            self.assertTrue(disabled.records[0].cache_hit)
            usage = summarize_attempts(path / "diagnostics/attempts.jsonl", 1)
            self.assertEqual(usage["totals"]["attempts"], 2)
            self.assertEqual(usage["totals"]["failed"], 1)
            self.assertEqual(usage["totals"]["validated"], 1)
            self.assertEqual(usage["totals"]["reasoning_tokens"], 6)
            self.assertEqual(usage["totals"]["cache_write_tokens"], 160)

    def test_release_secondary_limit_is_88_and_validator_rejects_85(self):
        request = next(r for r in read_requests() if "audited QR sessions" in r.question)
        self.assertEqual(str(request.secondary_limit_pct), "88")
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
            plan = plan_case(request, reader)
        case = AgentCase(plan, (), (), (), "Decision requires evidence review.", (), ())
        row = row_from_case(evidence, case)
        metrics = json.loads(row["decision_metrics_json"])
        self.assertTrue(metrics)
        self.assertTrue(all(item["secondary"]["limit"] == 88 for item in metrics))
        changed = json.loads(row["decision_metrics_json"])
        changed[0]["secondary"]["limit"] = 85
        row["decision_metrics_json"] = json.dumps(changed)
        issues = []
        CaseValidation(request.case_id, issues).check_row(row, {
            "objective": request.objective, "secondary_metric": request.secondary_metric,
            "secondary_operator": request.secondary_operator,
            "secondary_limit_pct": "88", "question": request.question}, request.budget_usd)
        self.assertTrue(any("must match request secondary_limit_pct" in issue for issue in issues))

    def test_test_cost_is_code_computed_from_per_arm_request_terms(self):
        requests = [r for r in read_requests(DATASET / "sample_marketing_requests.csv")
                    if "$25" in r.question and "arm" in r.question]
        self.assertEqual(len(requests), 2)
        with DatasetReader() as reader:
            for request in requests:
                evidence = reader.load_case(request)
                proposal = proposed_test(request, request.budget_usd, evidence.ads[0])
                self.assertIsNotNone(proposal)
                self.assertEqual(proposal["per_arm_usd"], 25)
                self.assertEqual(proposal["estimated_cost_usd"], 50)
                self.assertEqual(proposal["fits_budget"], 50 <= request.budget_usd)
                self.assertIn("$25", proposal["price_quote"])

    def test_recommended_future_test_without_price_does_not_invent_one(self):
        request = next(r for r in read_requests(DATASET / "sample_marketing_requests.csv")
                       if "CTA clicks per 100 playbacks" in r.question)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
            ad = next(a for a in evidence.ads if a.ad_source == "campaign")
            proposal = proposed_test(request, request.budget_usd, ad, evidence)
        self.assertEqual(proposal["status"], "proposed")
        self.assertEqual(proposal["source_id"], request.case_id)
        self.assertNotIn("estimated_cost_usd", proposal)
        self.assertNotIn("fits_budget", proposal)

    def test_followup_and_testable_sentence_requests_create_unpriced_proposals(self):
        requests = [r for r in read_requests(DATASET / "sample_marketing_requests.csv")
                    if "testable sentence" in r.question or "follow-up that can isolate" in r.question]
        self.assertEqual(len(requests), 2)
        with DatasetReader() as reader:
            for request in requests:
                evidence = reader.load_case(request)
                ad = next(a for a in evidence.ads if a.ad_source == "campaign")
                proposal = proposed_test(request, request.budget_usd, ad, evidence)
                self.assertEqual(proposal["status"], "proposed")
                self.assertNotIn("estimated_cost_usd", proposal)

    def test_signed_test_notes_compute_fee_capacity_and_result_date(self):
        requests = [r for r in read_requests() if "signed" in r.question.lower() and
                    ("placement quote" in r.question.lower() or
                     "signed quote" in r.question.lower() or
                     "production note" in r.question.lower()) and
                    ("test" in r.question.lower() or "experiment" in r.question.lower())]
        with DatasetReader() as reader:
            proposals = []
            for request in requests:
                evidence = reader.load_case(request)
                proposed = proposed_test(request, request.budget_usd, evidence.ads[0], evidence)
                if proposed is not None and "price_source_id" in proposed:
                    proposals.append(proposed)
        self.assertGreaterEqual(len(proposals), 3)
        self.assertIn(50, [p["estimated_cost_usd"] for p in proposals])
        self.assertIn(46, [p["estimated_cost_usd"] for p in proposals])
        self.assertTrue(all(p["delivery_days"] == 1 and p["review_days"] == 2
                            and p["capacity_sufficient"] for p in proposals))
        self.assertTrue(all(p["fits_deadline"] for p in proposals))

    def test_trace_hash_and_evaluator_detect_mutated_limit(self):
        request = read_requests(DATASET / "sample_marketing_requests.csv")[0]
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
            plan = plan_case(request, reader)
        case = AgentCase(plan, (), (), (), "Decision requires evidence review.", (), ())
        row = row_from_case(evidence, case)
        record = csv_record(row)
        with tempfile.TemporaryDirectory() as temp:
            trace_path = Path(temp) / "trace.json"
            selected = select_snapshots(evidence, SnapshotIntent(), ())
            write_trace(trace_path, evidence, case, 1, record, {"report_selection": asdict(selected)})
            trace = json.loads(trace_path.read_bytes())
            self.assertEqual(trace["row"], record.decode())
            parsed = dict(row, _raw_record=record.decode())
            verdict = evaluate_case(request, parsed, trace, evidence)
            self.assertEqual(verdict.status, "needs_review")
            parsed["_raw_record"] = parsed["_raw_record"].replace(request.case_id, "case_invented", 1)
            verdict = evaluate_case(request, parsed, trace, evidence)
            self.assertEqual(verdict.status, "fail")
            self.assertTrue(any("linkage" in reason for reason in verdict.reasons))

    def test_evaluator_accepts_active_signed_limit_reference(self):
        with DatasetReader() as reader:
            request = next(r for r in read_requests(DATASET / "sample_marketing_requests.csv")
                           if current_ad_limits(reader.load_case(r)))
            evidence = reader.load_case(request)
            limit = next(row for _, revisions in current_ad_limits(evidence) for row in revisions)
            plan = plan_case(request, reader)
        case = AgentCase(plan, (), (), (), "Decision requires evidence review.", (), ())
        row = row_from_case(evidence, case)
        refs = json.loads(row["evidence_refs_json"])
        refs.append({"source_id": limit.limit_id, "detail": "Active signed placement limit"})
        row["evidence_refs_json"] = json.dumps(refs)
        record = csv_record(row)
        with tempfile.TemporaryDirectory() as temp:
            trace_path = Path(temp) / "trace.json"
            selected = select_snapshots(evidence, SnapshotIntent(), ())
            write_trace(trace_path, evidence, case, 1, record, {"report_selection": asdict(selected)})
            verdict = evaluate_case(request, dict(row, _raw_record=record.decode()),
                                    json.loads(trace_path.read_bytes()), evidence)
        self.assertFalse(any("unknown evidence ID" in reason for reason in verdict.reasons))

    def test_evaluator_flags_requested_creative_analysis_without_inspection(self):
        request = next(r for r in read_requests(DATASET / "sample_marketing_requests.csv")
                       if "testable sentence" in r.question)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
            plan = plan_case(request, reader)
        case = AgentCase(plan, (), (), (), "Decision requires evidence review.", (), ())
        row = row_from_case(evidence, case)
        record = csv_record(row)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "trace.json"
            selected = select_snapshots(evidence, SnapshotIntent(), ())
            write_trace(path, evidence, case, 1, record, {"report_selection": asdict(selected)})
            verdict = evaluate_case(request, dict(row, _raw_record=record.decode()),
                                    json.loads(path.read_bytes()), evidence)
        self.assertEqual(verdict.status, "needs_review")
        self.assertIn("requested creative analysis lacks an inspected recommendation", verdict.reasons)


if __name__ == "__main__":
    unittest.main()
