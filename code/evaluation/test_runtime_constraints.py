"""Offline regressions for scoped runtime constraints and fact-bound explanations."""
import tempfile
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from test_phase3 import PlanningFixture
from test_phase4 import RuntimeTransport, fake_config, response, valid_intent
from agent import run_case
from creative import Frame, validate_creative
from data import DATASET
from evidence import DefinitionJudgment, select_snapshots
from interpretation import CreativeCheck, validate_intent
from model import ModelCallError, ModelGateway
from planning import PlanningIntent, TextAuthority
from rationale import rationale_facts, render_rationale, validate_rationale
from source_rules import CountMinimum, Target


class RuntimeConstraintTests(PlanningFixture):
    def two(self, question):
        return self.evidence((self.history("scope_a", "ad_a", "d1", "10", 9),
                              self.history("scope_b", "ad_b", "d2", "10", 10)),
                             (self.scope("scope_a"), self.scope("scope_b")),
                             (self.ad("ad_a"), self.ad("ad_b")), question=question)

    def citation(self, evidence, quote=None):
        return {"source_id": evidence.request.case_id, "quote": quote or evidence.request.question}

    def test_minimum_immediately_below_and_at_threshold(self):
        evidence = self.two("All current placements require at least 10 qualifying qualified per placement.")
        evidence = replace(evidence, scopes=tuple(replace(scope, max_spend_usd=Decimal(50))
                                                for scope in evidence.scopes))
        raw = valid_intent(evidence)
        raw["minimum_qualifying_counts"] = [{"minimum": 10, "event": "qualified", "count_grain": "placement",
            "target": {"mapping_ids": [], "kind": "case", "scope_id": None, "ad_id": None}, "citation": self.citation(evidence)}]
        intent = validate_intent(raw, evidence).planning
        baseline = self.plan(evidence)
        self.assertTrue(all(candidate.eligible for candidate in baseline.candidates))
        self.assertEqual(len(baseline.allocations), 2)
        plan = self.plan(evidence, intent)
        self.assertEqual([(item.placement, item.amount_usd) for item in plan.allocations],
                         [(("scope_b", "ad_b"), Decimal(50))])
        self.assertEqual(plan.unallocated_budget_usd, Decimal(50))
        self.assertIn("below minimum 10", " ".join(plan.candidates[0].reasons))
        self.assertTrue(plan.candidates[1].eligible)
        self.assertEqual([item.facts[0].qualifying_count for item in plan.candidates], [9, 10])

    def test_minimum_uses_selected_count_and_does_not_pool_or_trust_invented_authority(self):
        question = "scope_a ad_a requires at least 10 qualifying qualified per placement."
        evidence = self.two(question)
        rule = CountMinimum(10, "qualified", "placement", Target("placement", "scope_a", "ad_a"),
                            TextAuthority(evidence.request.case_id, question))
        invented = replace(rule, authority=TextAuthority("invented", question))
        blocked = self.plan(evidence, PlanningIntent(minimum_counts=(invented,)))
        self.assertIn("authority needs review", " ".join(blocked.candidates[0].reasons))
        self.assertTrue(blocked.candidates[1].eligible)
        # An older larger report cannot supply the minimum when the selected replacement is nine.
        from datetime import timedelta
        older = replace(evidence.outcomes[0], report_id="older", count=100,
                        reported_on=evidence.request.as_of - timedelta(days=1))
        evidence = replace(evidence, outcomes=(older, *evidence.outcomes))
        selected = self.plan(evidence, PlanningIntent(minimum_counts=(rule,)))
        self.assertEqual(selected.candidates[0].facts[0].qualifying_count, 9)
        self.assertFalse(selected.candidates[0].eligible)
        aggregate = replace(rule, count_grain="scope")
        review = self.plan(evidence, PlanningIntent(minimum_counts=(aggregate,)))
        self.assertIn("verified non-overlap", " ".join(review.candidates[0].reasons))
        pending = replace(evidence, outcomes=tuple(replace(row, count=None, settles_on=evidence.request.as_of + timedelta(days=1))
                          if row.delivery_id == "d1" else row for row in evidence.outcomes))
        pending_plan = self.plan(pending, PlanningIntent(minimum_counts=(rule,)))
        self.assertFalse(pending_plan.candidates[0].eligible)
        self.assertIn("selected confirmed count", " ".join(pending_plan.candidates[0].reasons))

    def runtime(self, evidence, raw):
        class Reader:
            dataset = DATASET
            def load_case(self, request):
                return evidence
        class Transport(RuntimeTransport):
            def send(self, **kwargs):
                from model_prompts import PROMPTS
                if kwargs["prompt"] == PROMPTS["interpret"]:
                    return response(kwargs["model"], raw)
                if kwargs["prompt"] == PROMPTS["creative"]:
                    return response(kwargs["model"], {"clearance": "uncertain", "reason": "not observed",
                                                       "observations": []})
                return super().send(**kwargs)
        with tempfile.TemporaryDirectory() as directory:
            return run_case(evidence.request, Reader(), ModelGateway(fake_config(), Path(directory), Transport()))

    def test_optional_future_creative_uncertainty_leaves_current_spending_available(self):
        evidence = self.two("For scope_a ad_a, an optional future creative test should inspect audio.")
        raw = valid_intent(evidence)
        raw["creative_checks"] = [{"ad_id": "ad_a", "target": {"mapping_ids": [], "kind": "placement", "scope_id": "scope_a", "ad_id": "ad_a"},
            "purpose": "future_test", "requirement": "audio", "start_ms": None, "end_ms": None,
            "strict_time": False, "time_record_ids": [], "condition": "none",
            "citation": self.citation(evidence)}]
        result = self.runtime(evidence, raw)
        self.assertTrue(result.plan.allocations)
        self.assertEqual(result.plan.unallocated_budget_usd, 0)
        self.assertEqual(result.applied_material_gate.state, "clear")
        self.assertEqual(result.creative_reviews[0].clearance, "uncertain")
        self.assertIn("audio is not inspected", result.creative_reviews[0].coverage_gaps)
        # An explicit optional-future source cannot become a current hold just by relabeling it.
        raw["creative_checks"][0]["purpose"] = "current_booking"
        relabeled = self.runtime(evidence, raw)
        self.assertEqual(relabeled.plan.allocations, result.plan.allocations)
        self.assertEqual(relabeled.intent.creative_checks[0].purpose, "future_test")

    def test_current_creative_uncertainty_is_local(self):
        evidence = self.two("For scope_a ad_a, current booking requires an audio check.")
        raw = valid_intent(evidence)
        raw["creative_checks"] = [{"ad_id": "ad_a", "target": {"mapping_ids": [], "kind": "placement", "scope_id": "scope_a", "ad_id": "ad_a"},
            "purpose": "current_booking", "requirement": "audio", "start_ms": None, "end_ms": None,
            "strict_time": False, "time_record_ids": [], "condition": "none",
            "citation": self.citation(evidence)}]
        result = self.runtime(evidence, raw)
        self.assertEqual([item.placement for item in result.plan.allocations], [("scope_b", "ad_b")])
        self.assertFalse(result.plan.candidates[0].eligible)
        self.assertTrue(result.plan.candidates[1].eligible)
        self.assertIn("audio is not inspected", " ".join(result.plan.review_reasons))

    def test_casewide_hold_requires_explicit_casewide_source(self):
        evidence = self.two("For scope_a ad_a, current booking requires review.")
        raw = valid_intent(evidence)
        raw["material_gate"]["state"] = "needs_review"
        with self.assertRaisesRegex(ModelCallError, "applicability"):
            validate_intent(raw, evidence)
        global_evidence = self.two("The entire current booking requires review.")
        raw = valid_intent(global_evidence)
        raw["material_gate"]["state"] = "needs_review"
        result = self.runtime(global_evidence, raw)
        self.assertFalse(result.plan.allocations)
        self.assertEqual(result.applied_material_gate.state, "needs_review")
        local_raw = valid_intent(evidence)
        local_raw["material_gate"].update(state="needs_review",
            target={"mapping_ids": [], "kind": "placement", "scope_id": "scope_a", "ad_id": "ad_a"})
        local = self.runtime(evidence, local_raw)
        self.assertEqual([item.placement for item in local.plan.allocations], [("scope_b", "ad_b")])
        self.assertEqual(local.applied_material_gate.state, "clear")

    def test_snapshot_window_requires_days_metric_and_applicable_source(self):
        evidence = self.two("For scope_a ad_a, error_rate uses a 7-day window; scope_b ad_b costs $7.")
        raw = valid_intent(evidence)
        hint = {"kind": "secondary_window", "value": "7", "metric": "error_rate", "unit": "days",
                "target": {"mapping_ids": [], "kind": "placement", "scope_id": "scope_a", "ad_id": "ad_a"},
                "citation": self.citation(evidence)}
        parsed = validate_intent({**raw, "snapshot_hints": [hint]}, evidence)
        self.assertEqual(parsed.snapshot.hints[0].value, "7")
        for changes in ({"unit": "USD"}, {"metric": "other_rate"}, {"value": "8"},
                        {"target": {"mapping_ids": [], "kind": "placement", "scope_id": "scope_b", "ad_id": "ad_b"}}):
            with self.subTest(changes=changes), self.assertRaises(ModelCallError):
                validate_intent({**raw, "snapshot_hints": [{**hint, **changes}]}, evidence)
        money = self.two("For scope_a ad_a, error_rate audit costs $7.")
        with self.assertRaises(ModelCallError):
            validate_intent({**valid_intent(money), "snapshot_hints": [{**hint, "citation": self.citation(money)}]}, money)
        # The seven-day hint must not change another placement's fourteen-day report.
        evidence = replace(evidence, secondary=(evidence.secondary[0], replace(evidence.secondary[1], window_days=14)))
        judgment = DefinitionJudgment(evidence.brief.sha256, "qualifying cohort", "matching", "cohort", 0, "fixture")
        selected = select_snapshots(evidence, parsed.snapshot, (judgment,))
        self.assertEqual([item.secondary.report.window_days for item in selected.deliveries], [7, 14])

    def test_latest_hint_cannot_borrow_a_video_latest_instruction(self):
        evidence = self.two("For scope_a ad_a, latest video is optional; error_rate is available.")
        hint = {"kind": "latest_secondary", "value": "latest", "metric": "error_rate", "unit": "publication",
                "target": {"mapping_ids": [], "kind": "placement", "scope_id": "scope_a", "ad_id": "ad_a"},
                "citation": self.citation(evidence)}
        with self.assertRaises(ModelCallError):
            validate_intent({**valid_intent(evidence), "snapshot_hints": [hint]}, evidence)
        supported = self.two("For scope_a ad_a, use the latest error_rate audit.")
        hint["citation"] = self.citation(supported)
        self.assertEqual(validate_intent({**valid_intent(supported), "snapshot_hints": [hint]},
                                        supported).snapshot.hints[0].value, "latest")

    def test_rationale_cannot_swap_amounts_metrics_or_signs(self):
        ledger = {"budget_usd": "100", "unallocated_budget_usd": "40", "objective": "net_value",
            "secondary_metric": "error_rate", "allocations": [{"scope_id": "scope_a", "ad_id": "ad_a", "amount_usd": "60"}],
            "candidates": [{"scope_id": "scope_a", "ad_id": "ad_a", "facts": [{"delivery_ids": ["d1"],
                "primary_display": "-5.00", "primary_status": "confirmed", "secondary_display_pct": "2.00",
                "secondary_status": "confirmed"}]}]}
        ledger["rationale_facts"], ledger["required_fact_ids"] = rationale_facts(ledger)
        value = {"fact_ids": list(ledger["rationale_facts"])}
        rendered = render_rationale(value, ledger)
        for expected in ("Budget: $100.", "allocation: $60.", "Unallocated budget: $40.",
                         "net_value: -5.00", "error_rate: 2.00%"):
            self.assertIn(expected, rendered)
        for wrong in ("Budget: $60; allocation: $100.", "net_value: 2.00; error_rate: -5.00%.",
                      "net_value: +5.00."):
            with self.subTest(wrong=wrong), self.assertRaises(ModelCallError):
                validate_rationale({"fact_ids": value["fact_ids"], "text": wrong}, ledger)
        with self.assertRaises(ModelCallError):
            validate_rationale({"fact_ids": [*ledger["required_fact_ids"], "metric:scope_a:ad_a:0:+5.00"]}, ledger)

    def test_sparse_frames_do_not_clear_unseen_interval_or_audio(self):
        evidence = self.two("scope_a ad_a requires a video check.")
        ad = evidence.ads[0]
        frame = Frame("frame", "segment", 1000, "a" * 64, "b" * 64, "data:omitted")
        observation = {"clearance": "clear", "reason": "one visible frame",
                       "observations": [{"ad_id": ad.ad_id, "source_id": "segment", "quote": None,
                                         "frame_id": "frame", "description": "visible details"}]}
        check = CreativeCheck(ad.ad_id, Target("placement", "scope_a", "ad_a"), "current_booking",
                              "video_interval", 0, 2000, TextAuthority(evidence.request.case_id, evidence.request.question))
        interval = validate_creative(observation, ad, (frame,), check=check)
        self.assertEqual(interval.clearance, "uncertain")
        self.assertTrue(interval.coverage_gaps)
        missing_frame = validate_creative(observation, ad, (frame,), check=replace(check, requirement="video_frame", start_ms=2000))
        self.assertEqual(missing_frame.clearance, "uncertain")
        exact = validate_creative(observation, ad, (frame,), check=replace(check, requirement="video_frame", start_ms=1000, end_ms=1000))
        self.assertEqual(exact.clearance, "uncertain")
        approximate = validate_creative(observation, ad, (frame,), check=replace(check,
            requirement="video_frame", start_ms=1000, end_ms=1000, strict_time=False))
        self.assertEqual(approximate.clearance, "clear")
        audio = validate_creative(observation, ad, (frame,), check=replace(check, requirement="audio"))
        self.assertEqual(audio.clearance, "uncertain")
        self.assertIn("audio is not inspected", audio.coverage_gaps)
