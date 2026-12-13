"""Offline structured-reference validation and production resolution regressions."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import run_case
from creative import CreativeReview
from data import DATASET, DatasetReader, read_requests
from interpretation import validate_intent
from model import ModelCallError, ModelGateway, validate_schema
from model_prompts import PROMPTS, SCHEMAS
from test_phase3 import PlanningFixture
from test_phase4 import RuntimeTransport, fake_config, response, valid_intent, wire_intent
import test_saved_interpretations as saved


class CreativeAssociationTests(PlanningFixture):
    def fixture(self):
        question = ("scope_a ad_a current booking requires copy inspection and independent audio, "
                    "copy approval and booking authorization.")
        evidence = self.evidence((self.history("scope_a", "ad_a", "d", "10", 10),),
                                 (self.scope("scope_a"),), (self.ad("ad_a"),), question=question)
        raw = valid_intent(evidence)
        target = {"kind": "placement", "scope_id": "scope_a", "ad_id": "ad_a", "mapping_ids": []}
        citation = {"source_id": evidence.request.case_id, "quote": question}
        raw["creative_checks"] = [{"check_id": "inspect-copy", "ad_id": "ad_a", "target": target,
            "purpose": "current_booking", "requirement": "copy", "start_ms": None, "end_ms": None,
            "strict_time": False, "time_record_ids": [], "condition": "none", "citation": citation}]
        raw["restrictions"] = [{"kind": "pending_creative_inspection", "state": "uncertain",
            "reason": "copy inspection pending", "target": target, "purpose": "current_booking",
            "citation": citation, "inspection_check_id": "inspect-copy", "inspection_requirement": "copy"}]
        return evidence, raw

    def runtime(self, evidence, raw):
        validate_schema(raw, SCHEMAS["interpret"])
        class Reader:
            dataset = DATASET
            def load_case(self, request):
                return evidence
        class Transport(RuntimeTransport):
            def send(self, **kwargs):
                if kwargs["prompt"] == PROMPTS["interpret"]:
                    return response(kwargs["model"], raw)
                return super().send(**kwargs)
        def inspect(*args, check, **kwargs):
            return CreativeReview(check.ad_id, "clear", "copy inspected", (), None, requirement=check.requirement,
                                  requirement_id=check.requirement_id)
        with tempfile.TemporaryDirectory() as directory, patch("agent.inspect_creative", inspect), patch(
                "urllib.request.urlopen", side_effect=AssertionError("network forbidden")):
            result = run_case(evidence.request, Reader(),
                             ModelGateway(fake_config(), Path(directory), Transport()))
        self.assertFalse(any(c.errors for c in result.calls))
        return result

    def test_clear_linked_check_resolves_only_its_pending_restriction(self):
        evidence, raw = self.fixture()
        result = self.runtime(evidence, raw)
        restriction, = result.intent.restrictions
        check, = result.intent.creative_checks
        self.assertEqual(restriction.inspection_check_id, check.check_id)
        self.assertEqual(restriction.resolution_requirement_id, check.requirement_id)
        self.assertNotEqual(restriction.requirement_id, check.requirement_id)
        self.assertIn(restriction.requirement_id, result.creative_reviews[0].resolved_restriction_ids)
        self.assertTrue(result.plan.allocations)
        self.assertEqual(result.plan.unallocated_budget_usd, 0)

    def test_independent_audio_copy_and_booking_restrictions_survive(self):
        for kind in ("audio_approval", "copy_approval", "booking_authorization"):
            with self.subTest(kind=kind):
                evidence, raw = self.fixture()
                raw["restrictions"].append({**raw["restrictions"][0], "kind": kind, "reason": kind,
                    "inspection_check_id": None, "inspection_requirement": None})
                result = self.runtime(evidence, raw)
                independent = result.intent.restrictions[1]
                self.assertIsNone(independent.resolution_requirement_id)
                self.assertNotIn(independent.requirement_id, result.creative_reviews[0].resolved_restriction_ids)
                self.assertFalse(result.plan.allocations)
                self.assertIn(kind, " ".join(result.plan.candidates[0].reasons))

    def test_missing_and_legacy_references_never_infer_links(self):
        for legacy in (False, True):
            evidence, raw = self.fixture()
            restriction = raw["restrictions"][0]
            if legacy:
                restriction.pop("inspection_check_id")
                restriction.pop("inspection_requirement")
                parsed = validate_intent(raw, evidence)
                self.assertIsNone(parsed.restrictions[0].resolution_requirement_id)
                raw = wire_intent(raw)  # current-schema fixture, original prose unchanged
            else:
                restriction["inspection_check_id"] = None
            result = self.runtime(evidence, raw)
            self.assertFalse(result.plan.allocations)
            self.assertIn("copy inspection pending", " ".join(result.plan.candidates[0].reasons))

    def test_fabricated_mismatched_or_business_links_are_rejected(self):
        evidence, raw = self.fixture()
        variants = [
            {"inspection_check_id": "fabricated"},
            {"inspection_requirement": "audio"},
            {"inspection_requirement": None},
            {"purpose": "future_test"},
            {"kind": "booking_authorization"},
            {"kind": "copy_approval"},
            {"kind": "audio_approval"},
            {"state": "blocked"},
            {"citation": {"source_id": evidence.request.case_id, "quote": "scope_a ad_a"}},
            {"target": {"kind": "scope", "scope_id": "scope_a", "ad_id": None, "mapping_ids": []}},
        ]
        for fields in variants:
            changed = copy.deepcopy(raw)
            changed["restrictions"][0].update(fields)
            with self.subTest(fields=fields), self.assertRaises(ModelCallError):
                validate_intent(changed, evidence)
        changed = copy.deepcopy(raw)
        changed["creative_checks"][0]["check_id"] = "different"
        with self.assertRaisesRegex(ModelCallError, "undeclared check"):
            validate_intent(changed, evidence)
        changed = copy.deepcopy(raw)
        changed["creative_checks"].append(copy.deepcopy(changed["creative_checks"][0]))
        with self.assertRaisesRegex(ModelCallError, "unique"):
            validate_intent(changed, evidence)
        changed = copy.deepcopy(raw)
        changed["restrictions"][0].update(state="clear", inspection_check_id=None)
        with self.assertRaisesRegex(ModelCallError, "must remain uncertain"):
            validate_intent(changed, evidence)


class LegacyAssociationTests(unittest.TestCase):
    load = saved.SavedInterpretationTests.load
    setUpClass = classmethod(saved.SavedInterpretationTests.setUpClass.__func__)

    def test_original_saved_video_restrictions_stay_unassociated(self):
        raw, evidence = self.load("video")
        original = copy.deepcopy(raw)
        parsed = validate_intent(raw, evidence)
        self.assertEqual(raw, original)
        self.assertTrue(parsed.creative_checks)
        self.assertTrue(all(c.check_id is None for c in parsed.creative_checks))
        self.assertTrue(all(r.inspection_check_id is None and r.resolution_requirement_id is None
                            for r in parsed.restrictions))

    def test_clear_and_review_gate_require_prose_citations(self):
        raw, evidence = self.load("video")
        for state in ("clear", "needs_review"):
            changed = copy.deepcopy(raw)
            changed["material_gate"].update(state=state, citations=[])
            with self.assertRaises(ModelCallError):
                validate_intent(changed, evidence)
        changed["material_gate"]["citations"] = [{"source_id": evidence.request.case_id,
                                                "quote": '"secondary_limit_pct":"10"'}]
        with self.assertRaisesRegex(ModelCallError, "prose"):
            validate_intent(changed, evidence)

    def test_fresh_saved_draft_empty_gate_citations_remain_rejected(self):
        path = Path(__file__).parent / "fixtures/creative_association_missing_gate.json"
        raw = json.loads(path.read_bytes())
        original = copy.deepcopy(raw)
        source = raw["creative_checks"][0]["citation"]["source_id"]
        request = next(r for r in read_requests() if r.case_id == source)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
        with self.assertRaisesRegex(ModelCallError, "minItems"):
            validate_schema(raw["material_gate"]["citations"],
                            SCHEMAS["interpret"]["properties"]["material_gate"]["properties"]["citations"])
        with self.assertRaisesRegex(ModelCallError, "material gate needs cited prose"):
            validate_intent(raw, evidence)
        self.assertEqual(raw, original)
        # Preserve the rejected response unchanged. No citation is inserted.
