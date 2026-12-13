"""OFFLINE VALIDATION TESTS: unmodified release wording, hand-authored model responses.

These exercise mapping validation and orchestration, not real model extraction.
No release request, brief, table, or asset is edited.
"""
import copy
from dataclasses import replace
from pathlib import Path
import re
import tempfile
import unittest
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from data import DATASET, DatasetReader, read_requests, visible_as_of
from agent import run_case
from creative import prepare_creative, validate_creative
from interpretation import CreativeCheck, validate_intent
from model import ModelCallError, ModelGateway, validate_schema
from model_prompts import PROMPTS, SCHEMAS
from rationale import validate_rationale
from source_rules import Target, TextAuthority
from test_phase4 import RuntimeTransport, fake_config, response, valid_intent, wire_intent


class ReleaseMappingValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.requests = (*read_requests(DATASET / "sample_marketing_requests.csv"), *read_requests())

    def release(self, phrase):
        request = next(row for row in self.requests if phrase in row.question)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
        self.assertEqual(evidence.request.question, request.question)
        return evidence

    def citation(self, evidence, quote):
        if quote in evidence.request.question:
            return {"source_id": evidence.request.case_id, "quote": quote}
        self.assertIn(quote, evidence.brief.text)
        return {"source_id": evidence.brief.source.source_id, "quote": quote}

    def mapping(self, evidence, name, kind, quote, criteria, record_ids):
        return {"mapping_id": name, "kind": kind, "citation": self.citation(evidence, quote),
            "criteria": [{"field": field, "value": value, "citation": self.citation(evidence, span)}
                         for field, value, span in criteria],
            "record_ids": list(record_ids), "judgment": "matching"}

    def runtime(self, evidence, intent, *, allow_validation_failures=False):
        intent = wire_intent(intent)
        validate_schema(intent, SCHEMAS["interpret"])
        class HandAuthoredTransport(RuntimeTransport):
            def send(self, **kwargs):
                if kwargs["prompt"] == PROMPTS["interpret"]:
                    return response(kwargs["model"], intent)
                if kwargs["prompt"] == PROMPTS["creative"]:
                    return response(kwargs["model"], {"clearance": "uncertain",
                        "reason": "hand-authored uncertainty; no extraction claim", "observations": []})
                if kwargs["prompt"] == PROMPTS["definition"]:
                    import json
                    payload = json.loads(kwargs["content"][0]["text"])
                    definition = payload["measurement_definition"]
                    return response(kwargs["model"], {"relation": "matching", "series_key": "hand-authored cohort",
                        "authority_rank": 0, "reason": "explicit offline cohort fixture, not model extraction",
                        "brief_quote": payload["brief"][:24], "definition_quote": definition if definition else None,
                        "inherit_brief": definition is None, "supersessions": []})
                # Definition compatibility is an explicit fixture judgment, as in prior offline tests.
                return super().send(**kwargs)
        class Reader:
            dataset = DATASET
            def load_case(self, request):
                if request != evidence.request:
                    raise AssertionError("wrong release request")
                return evidence
        with tempfile.TemporaryDirectory() as directory, patch("urllib.request.urlopen",
                side_effect=AssertionError("network forbidden in offline mapping validation")):
            gateway = ModelGateway(fake_config(), Path(directory), HandAuthoredTransport())
            result = run_case(evidence.request, Reader(), gateway)
            # Failures must be application reviews, never an accidental provider/schema fallback.
            if not allow_validation_failures:
                self.assertFalse(any(record.errors for record in result.calls))
            return result

    def test_release_city_alone_retains_all_audiences_and_independent_spending(self):
        evidence = self.release("An IKEA reviewer copied the 30 Chicago kit requests")
        chicago = [scope for scope in evidence.scopes if scope.region == "Chicago"]
        self.assertGreater(len(chicago), 1)
        intent = valid_intent(evidence)
        intent["record_mappings"] = [self.mapping(evidence, "city", "scope", "Chicago",
            [("region", "Chicago", "Chicago")], [scope.source.source_id for scope in chicago])]
        result = self.runtime(evidence, intent)
        resolution = result.intent.mappings[0]
        self.assertEqual(set(resolution.candidate_ids), {scope.scope_id for scope in chicago})
        self.assertIn("ambiguous scope mapping", resolution.reason)
        self.assertTrue(result.plan.allocations)
        baseline = self.runtime(evidence, valid_intent(evidence))
        self.assertEqual(result.plan.allocations, baseline.plan.allocations)
        self.assertTrue(any(c.eligible and c.placement[0] in resolution.candidate_ids
                            for c in result.plan.candidates))
        self.assertFalse(any("ambiguous scope mapping" in reason for reason in result.plan.review_reasons))
        # Naming only the preferred eligible record does not remove the other city's scope.
        narrowed = copy.deepcopy(intent)
        narrowed["record_mappings"][0]["record_ids"] = [next(scope.scope_id for scope in chicago if scope.eligible)]
        parsed = validate_intent(narrowed, evidence)
        self.assertEqual(parsed.mappings[0].candidate_ids, resolution.candidate_ids)

    def test_release_mapping_rejects_invented_ids_hidden_id_selectors_and_missing_witnesses(self):
        evidence = self.release("An IKEA reviewer copied the 30 Chicago kit requests")
        intent = valid_intent(evidence)
        scope = next(scope for scope in evidence.scopes if scope.region == "New York City")
        mapped = self.mapping(evidence, "market", "scope", "New York", [("region", scope.region, "New York")],
                              [scope.scope_id])
        intent["record_mappings"] = [mapped]
        self.assertEqual(validate_intent(intent, evidence).mappings[0].candidate_ids, (scope.scope_id,))
        # The same record-backed authority is accepted by caps/fixed-option source checks without IDs in prose.
        from planning import _quote
        parsed = validate_intent(intent, evidence)
        authority = TextAuthority(evidence.request.case_id, evidence.request.question,
                                  (parsed.mappings[0].mapping,))
        self.assertNotIn(scope.scope_id, authority.quote)
        self.assertTrue(_quote(evidence, authority, evidence.request.budget_usd, (scope.scope_id,)))
        self.assertFalse(_quote(evidence, authority, evidence.request.budget_usd + 1, (scope.scope_id,)))
        for records in ([], ["invented-scope"]):
            bad = copy.deepcopy(intent)
            bad["record_mappings"][0]["record_ids"] = records
            with self.subTest(records=records), self.assertRaisesRegex(ModelCallError, "supporting record IDs"):
                validate_intent(bad, evidence)
        missing = copy.deepcopy(intent)
        missing["record_mappings"][0]["record_ids"] = []
        held = self.runtime(evidence, missing, allow_validation_failures=True)
        self.assertFalse(held.plan.allocations)
        self.assertIn("supporting record IDs", " ".join(held.review_reasons))
        self.assertIn("case authorization is unresolved or blocked", held.rationale)
        bad = copy.deepcopy(intent)
        bad["record_mappings"][0]["criteria"] = [{"field": "scope_id", "value": scope.scope_id,
                                                   "citation": self.citation(evidence, "Chicago")}]
        with self.assertRaisesRegex(ModelCallError, "explicit source reference"):
            validate_intent(bad, evidence)
        bad = copy.deepcopy(intent)
        bad["record_mappings"][0]["criteria"] = [{"field": "audience", "value": scope.audience,
                                                   "citation": self.citation(evidence, "Chicago")}]
        with self.assertRaisesRegex(ModelCallError, "market name alone"):
            validate_intent(bad, evidence)

    def test_future_effective_or_published_release_records_cannot_witness_a_mapping(self):
        # Discover a real future row by its dates, without changing a release record or using case IDs.
        with DatasetReader() as reader:
            for request in self.requests:
                evidence = reader.load_case(request)
                future = next((row for row in evidence.ad_limits if not visible_as_of(row, request.as_of).visible), None)
                if future is not None:
                    break
            else:
                self.fail("release fixture must contain a future limit")
        intent = valid_intent(evidence)
        intent["record_mappings"] = [self.mapping(evidence, "unsupported-date", "scope",
            evidence.request.question, [], [future.limit_id])]
        with self.assertRaisesRegex(ModelCallError, "unknown/future supporting record IDs"):
            validate_intent(intent, evidence)

    def minimum_response(self, evidence):
        quote = re.search(r"Require at least \d+ confirmed outcomes before funding an unproven option\.",
                          evidence.request.question).group()
        pending = next(row for row in evidence.outcomes if row.event == evidence.request.success_event and
                       row.count is None and visible_as_of(row, evidence.request.as_of).visible)
        delivery = next(row for row in evidence.deliveries if row.delivery_id == pending.delivery_id)
        scope = next(row for row in evidence.scopes if row.scope_id == delivery.scope_id)
        event_quote = evidence.request.question[evidence.request.question.index("Count one"):]
        intent = valid_intent(evidence)
        intent["record_mappings"] = [
            self.mapping(evidence, "only-market", "scope", quote, [], [scope.scope_id]),
            self.mapping(evidence, "unproven", "ad", "unproven option",
                [("qualification_history", "previously_pending", "unproven option")], [pending.report_id]),
            self.mapping(evidence, "outcome", "event", event_quote,
                [("event", evidence.request.success_event, event_quote)], [pending.report_id])]
        intent["minimum_qualifying_counts"] = [{"minimum": int(re.search(r"\d+", quote).group()),
            "event": evidence.request.success_event, "count_grain": "placement", "condition": "unproven_option",
            "target": {"mapping_ids": ["only-market", "unproven", "outcome"], "kind": "placement", "scope_id": scope.scope_id, "ad_id": delivery.ad_id},
            "citation": self.citation(evidence, quote), "unproven_interpretation": {"kind": "unresolved",
                "citation": self.citation(evidence, quote), "record_ids": [], "count_cutoff": None}}]
        return intent, delivery

    def test_release_minimum_maps_natural_outcome_and_preserves_unproven_applicability(self):
        evidence = self.release("before funding an unproven option")
        intent, delivery = self.minimum_response(evidence)
        result = self.runtime(evidence, intent)
        rule = result.intent.planning.minimum_counts[0]
        self.assertTrue(rule.target.matches((delivery.scope_id, delivery.ad_id)))
        others = [row for row in evidence.deliveries if row.ad_id != delivery.ad_id]
        self.assertTrue(others)
        self.assertTrue(all(not rule.target.matches((row.scope_id, row.ad_id)) for row in others))
        candidate = next(row for row in result.plan.candidates if row.placement == (delivery.scope_id, delivery.ad_id))
        self.assertEqual(candidate.facts[0].primary_status, "confirmed")
        self.assertGreaterEqual(candidate.facts[0].qualifying_count, rule.minimum)
        self.assertTrue(candidate.eligible)
        self.assertIn("unproven applicability unresolved", " ".join(candidate.diagnostics))
        bad = copy.deepcopy(intent)
        bad["minimum_qualifying_counts"][0]["condition"] = "all"
        with self.assertRaisesRegex(ModelCallError, "minimum qualifying count"):
            validate_intent(bad, evidence)

    def test_release_natural_language_day_window_maps_to_metric_records(self):
        evidence = self.release("caps the seven-day uninstall rate")
        quote = "seven-day uninstall rate"
        report = next(row for row in evidence.secondary if row.metric == evidence.request.secondary_metric)
        intent = valid_intent(evidence)
        intent["record_mappings"] = [
            self.mapping(evidence, "booking", "case", evidence.request.question, [], [evidence.brief.source.source_id]),
            self.mapping(evidence, "quality", "metric", quote,
                         [("metric", report.metric, quote)], [report.report_id])]
        intent["snapshot_hints"] = [{"kind": "secondary_window", "value": "7", "unit": "days",
            "metric": report.metric, "target": {"mapping_ids": ["booking", "quality"], "kind": "case", "scope_id": None, "ad_id": None},
            "citation": self.citation(evidence, quote), "attachment": {"context": self.citation(evidence, quote),
                "metric_mapping_id": "quality", "metric_quote": quote, "instruction_quote": quote,
                "target_mapping_ids": ["booking"]}}]
        result = self.runtime(evidence, intent)
        self.assertEqual(result.intent.snapshot.hints[0].value, "7")
        self.assertTrue(result.plan.allocations)
        for changes in ({"value": "8"}, {"unit": "USD"},
                        {"target": {"kind": "case", "scope_id": evidence.scopes[0].scope_id, "ad_id": None}}):
            bad = copy.deepcopy(intent)
            bad["snapshot_hints"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ModelCallError):
                validate_intent(bad, evidence)

    def test_release_optional_followup_zero_condition_keeps_current_funding(self):
        evidence = self.release("Recommend a follow-up creative test")
        quote = re.search(r"Recommend a follow-up creative test[^.]+\.", evidence.request.question).group()
        ad_id = re.search(r"ad_\d+", quote).group()
        zero = next(row for row in evidence.outcomes if row.event == evidence.request.success_event and row.count == 0)
        delivery = next(row for row in evidence.deliveries if row.delivery_id == zero.delivery_id)
        intent = valid_intent(evidence)
        intent["record_mappings"] = [
            self.mapping(evidence, "cohort", "scope", quote, [("outcome_count", "0", quote)], [zero.report_id]),
            self.mapping(evidence, "variant", "ad", ad_id, [("ad_id", ad_id, ad_id)], [ad_id])]
        intent["creative_checks"] = [{"ad_id": ad_id, "purpose": "future_test", "requirement": "copy",
            "target": {"mapping_ids": ["cohort", "variant"], "kind": "placement", "scope_id": delivery.scope_id, "ad_id": ad_id},
            "start_ms": None, "end_ms": None, "strict_time": False, "time_record_ids": [],
            "condition": "confirmed_zero", "citation": self.citation(evidence, quote)}]
        result = self.runtime(evidence, intent)
        self.assertTrue(result.plan.allocations)
        self.assertEqual(result.applied_material_gate.state, "clear")
        self.assertEqual(result.creative_reviews[0].clearance, "uncertain")
        self.assertEqual(result.intent.creative_checks[0].condition, "confirmed_zero")
        bad = copy.deepcopy(intent)
        bad["creative_checks"][0]["condition"] = "none"
        with self.assertRaisesRegex(ModelCallError, "must not be omitted"):
            validate_intent(bad, evidence)

    def test_release_strict_timestamp_rejects_nominal_but_retains_visual_observation(self):
        evidence = self.release("cite the specific timestamp")
        segment = next(row for row in evidence.video_segments if visible_as_of(row, evidence.request.as_of).visible)
        served = next(row for row in evidence.deliveries if row.delivery_id == segment.delivery_id)
        ad = next(row for row in evidence.ads if row.ad_id == served.ad_id)
        frames, _ = prepare_creative(evidence, ad, DATASET)
        frame = frames[0]
        self.assertEqual(frame.timestamp_basis, "nominal_frame_index")
        self.assertEqual(frame.timestamp_certainty, "approximate")
        quote = "cite the specific timestamp, image detail, or line of copy"
        delivery = next(row for row in evidence.deliveries if row.ad_id == ad.ad_id)
        check = CreativeCheck(ad.ad_id, Target("placement", delivery.scope_id, ad.ad_id), "current_booking",
            "video_frame", frame.timestamp_ms, frame.timestamp_ms,
            TextAuthority(evidence.request.case_id, quote), strict_time=True)
        hand_authored = {"clearance": "clear", "reason": "visible detail in a sampled frame",
            "observations": [{"ad_id": ad.ad_id, "source_id": frame.source_id, "frame_id": frame.frame_id,
                              "quote": None, "description": "hand-authored visual observation only"}]}
        strict = validate_creative(hand_authored, ad, frames, check=check)
        self.assertEqual(strict.clearance, "uncertain")
        self.assertIn("nominal timing is insufficient", " ".join(strict.coverage_gaps))
        self.assertEqual(strict.observations[0].timestamp_certainty, "approximate")
        approximate = validate_creative(hand_authored, ad, frames, check=replace(check, strict_time=False))
        self.assertEqual(approximate.clearance, "clear")
        self.assertEqual(approximate.observations, strict.observations)

    def test_rationale_requires_hold_reasons_and_funded_gate_results(self):
        evidence = self.release("An IKEA reviewer copied the 30 Chicago kit requests")
        result = self.runtime(evidence, valid_intent(evidence))
        from agent import _ledger
        ledger = _ledger(evidence, result.plan, result.comparisons, result.creative_reviews)
        required = ledger["required_fact_ids"]
        self.assertTrue(any(key.startswith("hold:") for key in required))
        for allocation in result.plan.allocations:
            prefix = f"metric:{allocation.placement[0]}:{allocation.placement[1]}:"
            self.assertTrue(any(key.startswith(prefix) and key.endswith(":primary") for key in required))
            self.assertTrue(any(key.startswith(prefix) and key.endswith(":secondary") for key in required))
            self.assertTrue(any(key.startswith(prefix) and key.endswith(":gate") for key in required))
        for key in required:
            if key.startswith(("hold:", "metric:")):
                with self.subTest(omitted=key), self.assertRaises(ModelCallError):
                    validate_rationale({"fact_ids": [item for item in required if item != key]}, ledger)
        self.assertNotIn("None%", result.rationale)


if __name__ == "__main__":
    unittest.main()
