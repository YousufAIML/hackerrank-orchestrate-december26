"""Offline hand-authored validation regressions, not model extraction tests."""
import copy
from dataclasses import replace
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data import DATASET, read_requests, visible_as_of
from interpretation import validate_intent
from creative import prepare_creative, validate_creative
from model import ModelCallError
from test_phase4 import valid_intent
import test_release_mapping_validation as release_tests


class InstructionAttachmentTests(unittest.TestCase):
    release = release_tests.ReleaseMappingValidationTests.release
    citation = release_tests.ReleaseMappingValidationTests.citation
    mapping = release_tests.ReleaseMappingValidationTests.mapping
    runtime = release_tests.ReleaseMappingValidationTests.runtime
    minimum_response = release_tests.ReleaseMappingValidationTests.minimum_response

    @classmethod
    def setUpClass(cls):
        cls.requests = (*read_requests(DATASET / "sample_marketing_requests.csv"), *read_requests())

    def test_superseded_pending_report_cannot_establish_unproven_status(self):
        evidence = self.release("before funding an unproven option")
        raw, delivery = self.minimum_response(evidence)
        old = next(row for row in evidence.outcomes if row.delivery_id == delivery.delivery_id and row.count is None)
        confirmed = max((row for row in evidence.outcomes if row.delivery_id == delivery.delivery_id and
                         row.event == evidence.request.success_event and row.count is not None and
                         visible_as_of(row, evidence.request.as_of).visible), key=lambda row: row.reported_on)
        self.assertGreater(confirmed.reported_on, old.reported_on)
        forged = copy.deepcopy(raw)
        policy = forged["minimum_qualifying_counts"][0]["unproven_interpretation"]
        policy.update(kind="explicit_current_designation", record_ids=[old.report_id])
        with self.assertRaisesRegex(ModelCallError, "pending history alone is insufficient"):
            validate_intent(forged, evidence)
        held = self.runtime(evidence, raw)
        candidate = next(item for item in held.plan.candidates if item.placement == (delivery.scope_id, delivery.ad_id))
        self.assertEqual(candidate.facts[0].qualifying_count, confirmed.count)
        self.assertIn("unproven applicability unresolved", " ".join(candidate.diagnostics))
        self.assertTrue(candidate.eligible)

    def test_explicit_count_definition_uses_selected_confirmation_instead_of_history(self):
        original = self.release("before funding an unproven option")
        definition = "An option is unproven only while its count is below 5 confirmed outcomes."
        # Synthetic policy added only to the in-memory fixture; the release files remain unmodified.
        evidence = replace(original, request=replace(original.request, question=original.request.question + " " + definition))
        raw, delivery = self.minimum_response(evidence)
        policy = raw["minimum_qualifying_counts"][0]["unproven_interpretation"]
        policy.update(kind="defined_count_rule", citation=self.citation(evidence, definition), count_cutoff=5)
        result = self.runtime(evidence, raw)
        candidate = next(item for item in result.plan.candidates if item.placement == (delivery.scope_id, delivery.ad_id))
        self.assertGreaterEqual(candidate.facts[0].qualifying_count, 5)
        self.assertTrue(candidate.eligible)
        self.assertFalse(any("unproven" in reason for reason in candidate.reasons))

    def latest_response(self, evidence, instruction, metric_quote="return audit"):
        scope = next(row for row in evidence.scopes if row.region == "California")
        report = next(row for row in evidence.secondary if row.metric == evidence.request.secondary_metric)
        raw = valid_intent(evidence)
        raw["record_mappings"] = [
            self.mapping(evidence, "market", "scope", "California", [("region", "California", "California")], [scope.scope_id]),
            self.mapping(evidence, "audit", "metric", metric_quote,
                         [("metric", report.metric, metric_quote)], [report.report_id])]
        raw["snapshot_hints"] = [{"kind": "latest_secondary", "value": "latest", "unit": "publication",
            "metric": report.metric, "target": {"mapping_ids": ["market", "audit"], "kind": "scope", "scope_id": scope.scope_id, "ad_id": None},
            "citation": self.citation(evidence, instruction), "attachment": {
                "context": self.citation(evidence, evidence.request.question), "metric_mapping_id": "audit",
                "metric_quote": metric_quote, "instruction_quote": instruction, "target_mapping_ids": ["market"]}}]
        return raw

    def test_mapped_latest_video_is_not_latest_secondary_audit_authority(self):
        original = self.release("before funding an unproven option")
        question = "For California, use the latest video. The return audit is available."
        evidence = replace(original, request=replace(original.request, question=question))
        bad = self.latest_response(evidence, "use the latest video.")
        with self.assertRaisesRegex(ModelCallError, "media/inventory instruction cannot authorize"):
            validate_intent(bad, evidence)
        question = "For California, use the latest return audit."
        supported = replace(original, request=replace(original.request, question=question))
        good = self.latest_response(supported, "use the latest return audit.")
        self.assertTrue(validate_intent(good, supported).snapshot.hints[0].attachment)

    def test_mapped_snapshot_cannot_borrow_another_markets_instruction(self):
        original = self.release("An IKEA reviewer copied the 30 Chicago kit requests")
        question = "New York City has a return audit. For Chicago, use the latest return audit."
        evidence = replace(original, request=replace(original.request, question=question))
        scope = next(row for row in evidence.scopes if row.region == "New York City")
        report = next(row for row in evidence.secondary if row.metric == evidence.request.secondary_metric)
        raw = valid_intent(evidence)
        raw["record_mappings"] = [
            self.mapping(evidence, "new-york", "scope", "New York City", [("region", "New York City", "New York City")], [scope.scope_id]),
            self.mapping(evidence, "audit", "metric", "return audit", [("metric", report.metric, "return audit")], [report.report_id])]
        raw["snapshot_hints"] = [{"kind": "latest_secondary", "value": "latest", "unit": "publication",
            "metric": report.metric, "target": {"mapping_ids": ["new-york", "audit"], "kind": "scope", "scope_id": scope.scope_id, "ad_id": None},
            "citation": self.citation(evidence, "use the latest return audit."), "attachment": {
                "context": self.citation(evidence, question), "metric_mapping_id": "audit", "metric_quote": "return audit",
                "instruction_quote": "use the latest return audit.", "target_mapping_ids": ["new-york"]}}]
        with self.assertRaisesRegex(ModelCallError, "another or a narrower market"):
            validate_intent(raw, evidence)

    def test_strict_time_downgrade_is_rejected_through_validate_intent(self):
        evidence = self.release("cite the specific timestamp")
        evidence = replace(evidence, request=replace(evidence.request,
            question=evidence.request.question + " Booking requires an exact playback timestamp."))
        segment = next(row for row in evidence.video_segments if visible_as_of(row, evidence.request.as_of).visible)
        delivery = next(row for row in evidence.deliveries if row.delivery_id == segment.delivery_id)
        ad = next(row for row in evidence.ads if row.ad_id == delivery.ad_id)
        frames, _ = prepare_creative(evidence, ad, DATASET)
        frame = frames[0]
        scope = next(row for row in evidence.scopes if row.scope_id == delivery.scope_id)
        video_ads = [row for row in evidence.ads if row.media_path and row.media_path.endswith(".mp4") and
                     any(d.ad_id == row.ad_id for d in evidence.deliveries)]
        raw = valid_intent(evidence)
        raw["record_mappings"] = [
            self.mapping(evidence, "market", "scope", "California", [("region", scope.region, "California")], [scope.scope_id]),
            self.mapping(evidence, "clips", "ad", "actual clips", [("media_type", "video", "actual clips")], [row.ad_id for row in video_ads])]
        quote = "cite the specific timestamp, image detail, or line of copy"
        raw["creative_checks"] = [{"ad_id": ad.ad_id, "target": {"mapping_ids": ["market", "clips"], "kind": "placement", "scope_id": scope.scope_id, "ad_id": ad.ad_id},
            "purpose": "current_booking", "requirement": "video_frame", "start_ms": frame.timestamp_ms, "end_ms": frame.timestamp_ms,
            "strict_time": False, "time_record_ids": [segment.segment_report_id], "condition": "none",
            "citation": self.citation(evidence, quote)}]
        with self.assertRaisesRegex(ModelCallError, "source requires strict timing"):
            validate_intent(raw, evidence)
        # Citing a different, less precise fragment cannot erase the source requirement either.
        raw["creative_checks"][0]["citation"] = self.citation(evidence, "Look at the framing of the actual clips")
        with self.assertRaisesRegex(ModelCallError, "source requires strict timing"):
            validate_intent(raw, evidence)
        raw["creative_checks"][0]["strict_time"] = True
        parsed = validate_intent(raw, evidence)
        response = {"clearance": "clear", "reason": "sampled visual detail", "observations": [{"ad_id": ad.ad_id,
            "source_id": frame.source_id, "frame_id": frame.frame_id, "quote": None, "description": "approximate visual observation"}]}
        review = validate_creative(response, ad, frames, check=parsed.creative_checks[0])
        self.assertEqual(review.clearance, "uncertain")
        self.assertEqual(review.observations[0].timestamp_certainty, "approximate")
        self.assertIn("nominal timing is insufficient", " ".join(review.coverage_gaps))


if __name__ == "__main__":
    unittest.main()
