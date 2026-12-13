"""Offline regressions from sanitized phase4-4 output_text. No gateway or cache."""
import copy
from dataclasses import replace
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from citations import SECONDARY_FIELDS, request_payload, resolve_citation
from data import DATASET, DatasetReader, read_requests, visible_as_of
from interpretation import validate_intent, validate_video_bounds
from model import ModelCallError, canonical, validate_schema
from model_prompts import SCHEMAS
from test_phase4 import wire_intent
from record_mappings import bind_mappings, parse_mappings
from source_rules import Target


FIXTURES = Path(__file__).parent / "fixtures/rejected_interpretations"
HASHES = {
    "city": "e669c2cfc21a1645ad878a6ee63234d2ea297e0cba6e7b1ebb80ff7d0ad0d583",
    "minimum": "06656cf6ad6c07f3fadf13b43278c8a09c840762d11832b3c78ec1418aa720fe",
    "video": "b7ba3f80862c2e080dc6edd28f98e3213728ebe55e8cb38381a4d74d0b8266fd",
}


class SavedInterpretationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.requests = {r.case_id: r for r in (
            *read_requests(DATASET / "sample_marketing_requests.csv"), *read_requests())}

    def load(self, name):
        text = (FIXTURES / (name + ".json")).read_text(encoding="utf-8")
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), HASHES[name])
        draft = json.loads(text)
        key = draft["material_gate"]["citations"][0]["source_id"]
        with DatasetReader() as reader:
            return draft, reader.load_case(self.requests[key])

    def test_original_city_both_overlaps_require_references(self):
        raw, evidence = self.load("city")
        mappings = parse_mappings(raw["record_mappings"], evidence)
        with self.assertRaisesRegex(ModelCallError, "reported_chicago_scope.*chicago_by_city"):
            validate_intent(raw, evidence)
        for item in (raw["material_gate"], *raw["restrictions"]):
            with self.assertRaisesRegex(ModelCallError, "requires one supporting mapping reference"):
                bind_mappings(mappings, item, evidence.request)

    def test_separate_city_variant_explicit_refs_preserve_ambiguity(self):
        draft, evidence = self.load("city")
        for item in (draft["material_gate"], *draft["restrictions"]):
            item["target"]["mapping_ids"] = ["reported_chicago_scope"]
        validate_schema(wire_intent(draft), SCHEMAS["interpret"])
        intent = validate_intent(draft, evidence)
        self.assertEqual([m.mapping_id for m in intent.restrictions[0].target.bindings],
                         ["reported_chicago_scope"])
        ambiguous = next(r for r in intent.mappings if r.reason)
        self.assertEqual(len(ambiguous.candidate_ids), 2)
        self.assertFalse(any(r.target.review_reason for r in intent.restrictions))
        for refs in ([], ["unknown"], ["new_york_by_city"], ["qualifying_request_event"],
                     ["reported_chicago_scope"] * 2, ["reported_chicago_scope", "chicago_by_city"]):
            draft["material_gate"]["target"]["mapping_ids"] = refs
            with self.subTest(refs=refs), self.assertRaises(ModelCallError):
                validate_intent(draft, evidence)
        draft["material_gate"]["target"]["mapping_ids"] = ["chicago_by_city"]
        target = validate_intent(draft, evidence).restrictions[0].target
        self.assertEqual(target.scope_candidates, ambiguous.candidate_ids)
        self.assertTrue(target.review_reason)

    def test_original_minimum_real_request_witness_keeps_conditional_rule(self):
        raw, evidence = self.load("minimum")
        original = copy.deepcopy(raw)
        intent = validate_intent(raw, evidence)
        self.assertEqual(raw, original)
        case = next(m for m in intent.mappings if m.mapping.kind == "case")
        self.assertEqual(case.mapping.record_ids, (evidence.request.source.source_id,))
        self.assertEqual(case.candidate_ids, (evidence.request.case_id,))
        self.assertEqual(intent.planning.material_gate.state, "clear")
        self.assertFalse(intent.planning.restrictions)
        rule, = intent.planning.minimum_counts
        self.assertEqual((rule.minimum, rule.unproven_interpretation.kind), (9, "unresolved"))
        self.assertEqual([m.kind for m in rule.target.bindings], ["case", "event"])
        body = canonical(request_payload(evidence.request)).decode()
        self.assertEqual({span.fields for span in intent.spans if span.fields},
                         {("campaign_id",), ("success_event",), ("secondary_metric",)})
        for span in intent.spans:
            if span.fields:
                self.assertEqual(body[span.start:span.end], span.text)

    def test_witness_cannot_be_fabricated_borrowed_or_used_for_event(self):
        raw, evidence = self.load("minimum")
        other = next(r for r in self.requests.values() if r.case_id != evidence.request.case_id)
        for kind, witness in (("case", "invented"), ("case", other.case_id),
                              ("case", evidence.scopes[0].scope_id), ("event", evidence.request.case_id)):
            changed = copy.deepcopy(raw)
            next(m for m in changed["record_mappings"] if m["kind"] == kind)["record_ids"] = [witness]
            with self.subTest(kind=kind, witness=witness), self.assertRaises(ModelCallError):
                validate_intent(changed, evidence)
        case = next(m for m in raw["record_mappings"] if m["kind"] == "case")
        case["criteria"] = []
        case["citation"]["quote"] = evidence.request.question
        with self.assertRaisesRegex(ModelCallError, "supporting record IDs"):
            validate_intent(raw, evidence)

    def test_fields_are_typed_and_cannot_authorize_unrelated_claims(self):
        raw, evidence = self.load("minimum")
        request = evidence.request
        for quote in (request.secondary_metric, request.success_event[:-1],
                      '"budget_usd":"' + str(request.budget_usd) + '"'):
            bad = copy.deepcopy(raw)
            event = next(m for m in bad["record_mappings"] if m["kind"] == "event")
            event["criteria"][0]["citation"]["quote"] = quote
            with self.subTest(quote=quote), self.assertRaises(ModelCallError):
                validate_intent(bad, evidence)
        for item in (raw["minimum_qualifying_counts"][0], raw["restrictions"][0]):
            old = item["citation"]["quote"]
            item["citation"]["quote"] = request.secondary_metric
            with self.assertRaises(ModelCallError):
                validate_intent(raw, evidence)
            item["citation"]["quote"] = old
        raw["material_gate"]["citations"][0]["quote"] = '"secondary_limit_pct":"10"'
        with self.assertRaisesRegex(ModelCallError, "prose"):
            validate_intent(raw, evidence)

    def test_money_requires_its_own_field_even_when_two_values_are_equal(self):
        raw, evidence = self.load("minimum")
        request = replace(evidence.request, outcome_value_usd=Decimal("160"))
        evidence = replace(evidence, request=request)
        term = {"kind": "contribution", "unit": "USD", "value_usd": "160",
                "citation": {"source_id": request.case_id, "quote": '"outcome_value_usd":"160"'}}
        raw["monetary_terms"] = [term]
        validate_intent(raw, evidence)
        for quote in ('"budget_usd":"160"', '160', '"outcome_value_usd":"16"'):
            term["citation"]["quote"] = quote
            with self.subTest(quote=quote), self.assertRaises(ModelCallError):
                validate_intent(raw, evidence)

    def test_original_video_both_intervals_span_multiple_segments(self):
        raw, evidence = self.load("video")
        intent = validate_intent(raw, evidence)
        self.assertEqual(len(intent.creative_checks), 2)
        self.assertTrue(all(c.strict_time for c in intent.creative_checks))
        mappings = parse_mappings(raw["record_mappings"], evidence)
        arms = next(m for m in mappings if m.mapping.kind == "ad")
        self.assertIn("ambiguous ad mapping", arms.reason)
        self.assertEqual(len(arms.candidate_ids), 3)
        self.assertEqual(len(raw["creative_checks"]), 2)
        for item in raw["creative_checks"]:
            selected = bind_mappings(mappings, item, evidence.request)
            self.assertIn(arms, selected)
            target = Target(**item["target"])
            proof = resolve_citation(evidence, **item["citation"])
            validate_video_bounds(evidence, item, target, proof)
            rows = sorted((s for s in evidence.video_segments if s.segment_report_id in item["time_record_ids"]),
                          key=lambda s: s.segment_start_ms)
            self.assertEqual(len(rows), len(item["time_record_ids"]))
            self.assertTrue(all(visible_as_of(s, evidence.request.as_of).visible for s in rows))
            self.assertEqual({s.delivery_id for s in rows}, {d.delivery_id for d in evidence.deliveries
                              if (d.scope_id, d.ad_id) == (target.scope_id, target.ad_id)})
            self.assertEqual((rows[0].segment_start_ms, rows[-1].segment_end_ms),
                             (item["start_ms"], item["end_ms"]))
            self.assertTrue(all(a.segment_end_ms == b.segment_start_ms for a, b in zip(rows, rows[1:])))

    def test_secondary_guardrail_requires_complete_typed_fields(self):
        raw, evidence = self.load("video")
        guard = next(i for i in raw["restrictions"] if i["kind"] == "secondary_metric_guardrail")
        citation = guard["citation"]
        span = resolve_citation(evidence, **citation, fields=SECONDARY_FIELDS)
        self.assertEqual(span.fields, SECONDARY_FIELDS)
        with self.assertRaises(ModelCallError):
            resolve_citation(evidence, **citation)
        for quote in (citation["quote"].replace("<=", ">="), evidence.request.secondary_metric,
                      citation["quote"].split(",")[0]):
            with self.assertRaises(ModelCallError):
                resolve_citation(evidence, citation["source_id"], quote, fields=SECONDARY_FIELDS)

    def test_explicit_event_reference_never_imports_other_semantic_bindings(self):
        raw, evidence = self.load("minimum")
        case = next(m for m in raw["record_mappings"] if m["kind"] == "case")
        event = next(m for m in raw["record_mappings"] if m["kind"] == "event")
        metric = next(m for m in raw["record_mappings"] if m["kind"] == "metric")
        for item in (raw["material_gate"], *raw["restrictions"]):
            item["target"]["mapping_ids"] = [case["mapping_id"]]
        target = raw["minimum_qualifying_counts"][0]["target"]
        target["mapping_ids"] = [case["mapping_id"], event["mapping_id"]]
        validate_schema(wire_intent(raw), SCHEMAS["interpret"])
        result = validate_intent(raw, evidence)
        self.assertEqual([b.mapping_id for b in result.planning.minimum_counts[0].target.bindings],
                         target["mapping_ids"])
        target["mapping_ids"][1] = metric["mapping_id"]
        with self.assertRaisesRegex(ModelCallError, "subject kinds"):
            validate_intent(raw, evidence)
