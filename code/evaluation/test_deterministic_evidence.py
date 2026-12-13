"""Offline Phase 4 evidence checks. No live gateway or sample labels."""
from dataclasses import replace
from datetime import timedelta

import test_saved_interpretations as saved
from agent import _interpret_payload
from creative import inspect_creative
from data import DATASET, visible_assignments
from interpretation import validate_intent
from test_phase4 import wire_intent
from model import ModelCallError
from record_mappings import parse_mappings
from test_phase3 import PlanningFixture


class DeterministicEvidenceTests(PlanningFixture):
    load = saved.SavedInterpretationTests.load
    setUpClass = classmethod(saved.SavedInterpretationTests.setUpClass.__func__)

    def test_membership_uses_visible_assignment_and_delivery_not_confirmed_count(self):
        raw, evidence = self.load("video")
        payload = _interpret_payload(evidence)
        joined = [r["fields"] for r in payload["record_catalog"] if r["kind"] == "comparison_assignment"]
        self.assertEqual(len(joined), 2)
        self.assertEqual({a["ad_id"] for a in joined}, {c["ad_id"] for c in raw["creative_checks"]})
        self.assertTrue(all(a["complete"] for a in joined))
        citation = next(m for m in raw["record_mappings"] if m["kind"] == "ad")["citation"]
        for row in joined:
            arm = row["arm"]
            selector = arm["comparison_id"] + "/" + arm["arm_id"]
            mapping = {"mapping_id": "arm", "kind": "ad", "judgment": "matching", "citation": citation,
                       "criteria": [{"field": "comparison_arm", "value": selector, "citation": citation}],
                       "record_ids": [arm["comparison_id"], arm["delivery_id"]]}
            resolution, = parse_mappings([mapping], evidence)
            self.assertEqual(resolution.candidate_ids, (row["ad_id"],))
            mapping["record_ids"].pop()
            with self.assertRaisesRegex(ModelCallError, "delivery witnesses"):
                parse_mappings([mapping], evidence)
        future = evidence.request.as_of + timedelta(days=1)
        for altered in (
            replace(evidence, comparisons=(replace(evidence.comparisons[0], reported_on=future),
                                           evidence.comparisons[1])),
            replace(evidence, deliveries=(replace(evidence.deliveries[0], delivery_date=future),
                                          *evidence.deliveries[1:])),
            replace(evidence, comparisons=(evidence.comparisons[0], evidence.comparisons[0]))):
            self.assertFalse(any(a.complete for a in visible_assignments(altered)))
            self.assertFalse(any("comparison_arm" in fields for fields in
                                 _interpret_payload(altered)["mapping_catalog"]["ad"].values()))

    def test_overlap_and_adjacency_pass_but_gap_future_and_mixed_delivery_fail(self):
        raw, evidence = self.load("video")
        self.assertEqual(len(validate_intent(raw, evidence).creative_checks), 2)
        first, middle, last, *others = evidence.video_segments
        overlap = replace(middle, segment_start_ms=first.segment_end_ms - 1)
        def with_middle(row):
            return replace(evidence, video_segments=(last, first, row, *others))
        validate_intent(raw, with_middle(overlap))
        second = replace(evidence.deliveries[0], delivery_id="other-history")
        for altered in (
            with_middle(replace(middle, segment_start_ms=first.segment_end_ms + 1)),
            with_middle(replace(middle, reported_on=evidence.request.as_of + timedelta(days=1))),
            replace(with_middle(replace(middle, delivery_id=second.delivery_id)),
                    deliveries=(*evidence.deliveries, second)),
            replace(evidence, video_segments=(first, middle, *others))):
            with self.assertRaises(ModelCallError):
                validate_intent(raw, altered)

    def test_inspection_sees_current_placement_only_and_cannot_clear_sparse_intervals(self):
        raw, evidence = self.load("video")
        captured = []
        class Capture:
            def call(self, role, payload, **kwargs):
                captured.append(payload)
                frame = payload["frames"][0]
                kwargs["validator"]({"clearance": "clear", "reason": "offline fixture", "observations": [{
                    "ad_id": payload["ad_id"], "frame_id": frame["frame_id"], "source_id": frame["source_id"],
                    "description": "sampled frame", "quote": None}]})
        for check in validate_intent(raw, evidence).creative_checks:
            ad = next(a for a in evidence.ads if a.ad_id == check.ad_id)
            review = inspect_creative(evidence, ad, DATASET, Capture(), check=check)
            inventory, = captured[-1]["active_inventory"]
            self.assertEqual(inventory["ad_id"], ad.ad_id)
            self.assertIn("Signed trafficking handoff", inventory["reason"])
            self.assertEqual({s["segment_report_id"] for s in captured[-1]["served_segments"]},
                             set(check.time_record_ids))
            self.assertEqual(review.clearance, "uncertain")
            self.assertEqual(review.observations[0].timestamp_certainty, "approximate")
            self.assertIn("continuous", " ".join(review.coverage_gaps))
            self.assertIn("nominal", " ".join(review.coverage_gaps))

    def test_minimum_boundary_and_independent_gates(self):
        raw, original = self.load("minimum")
        rule = raw["minimum_qualifying_counts"][0]
        n = rule["minimum"]
        plan_intent = validate_intent(raw, original).planning
        # Single compatible series per delivery isolates the funding boundary.
        def scenario(count, failed=False):
            evidence = replace(original, outcomes=tuple(
                replace(row, count=count, measurement_definition="qualifying cohort")
                for row in original.outcomes if row.event == original.request.success_event),
                secondary=tuple(replace(row, numerator=row.denominator if failed else 0) for row in original.secondary))
            return evidence
        passes = self.plan(scenario(n), plan_intent)
        self.assertTrue(passes.allocations)
        self.assertTrue(all(c.diagnostics for c in passes.candidates))
        for count in (None, n - 1):
            held = self.plan(scenario(count), plan_intent)
            self.assertFalse(held.allocations)
            self.assertIn("unproven applicability", " ".join(held.review_reasons))
        self.assertFalse(self.plan(scenario(n, True), plan_intent).allocations)
        raw["material_gate"]["citations"].append({"source_id": original.request.case_id,
                                                   "quote": original.request.question})
        separate = validate_intent(raw, original).planning
        self.assertEqual(separate.material_gate.state, "needs_review")
        self.assertFalse(self.plan(scenario(n), separate).allocations)

    def test_descriptive_ambiguity_remains_material_when_bound_to_a_restriction(self):
        raw, evidence = self.load("city")
        for item in (raw["material_gate"], *raw["restrictions"]):
            item["target"]["mapping_ids"] = ["chicago_by_city"]
        parsed = validate_intent(raw, evidence)
        self.assertTrue(all(r.target.review_reason for r in parsed.restrictions))
        self.assertTrue(all(len(r.target.scope_candidates) == 2 for r in parsed.restrictions))
