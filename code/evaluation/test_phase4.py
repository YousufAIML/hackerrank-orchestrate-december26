"""Offline Phase 4 schema, provenance, media, cache, and runtime checks."""

import json
import copy
import sys
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import model
from agent import CREATIVE_CUE, _judgment_conflict, _validate_rationale, run_case
from creative import Frame, prepare_creative, validate_creative
from data import DATASET, DatasetReader, read_requests
from evidence import DefinitionJudgment, SnapshotIntent, select_snapshots
from interpretation import request_payload, validate_definition, validate_intent
from model import ModelCallError, ModelConfig, ModelGateway, validate_schema
from model_prompts import PROMPTS, SCHEMAS


def wire_intent(value):
    """Fill nullable associations in hand-authored current-schema fixtures only."""
    value = copy.deepcopy(value)
    value.setdefault("booking", {"mode": "divisible", "target": value["material_gate"]["target"],
        "citation": value["material_gate"]["citations"][0] if value["material_gate"]["citations"] else
                    {"source_id": "fixture", "quote": "fixture"},
        "max_options": None, "option_limit_ids": []})
    for term in value["monetary_terms"]:
        term.setdefault("placement", None)
        term.setdefault("option_id", None)
    for index, item in enumerate(value["creative_checks"]):
        item.setdefault("check_id", "fixture-check-" + str(index))
    for item in value["restrictions"]:
        item.setdefault("inspection_check_id", None)
        item.setdefault("inspection_requirement", None)
    return value


def response(model_name, value, input_tokens=100, output_tokens=20):
    if isinstance(value, dict) and "creative_checks" in value:
        value = wire_intent(value)
    return {"status": "completed", "model": model_name,
            "output": [{"type": "message", "content": [
                {"type": "output_text", "text": json.dumps(value)}]}],
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                      "input_tokens_details": {"cached_tokens": 0}}}


def fake_config(model_name="gpt-6.2-sol"):
    roles = ("interpret", "definition", "creative_image", "creative_video", "rationale")
    return ModelConfig("openai", {role: model_name for role in roles},
                       {role: "medium" for role in roles}, "")


def valid_intent(evidence):
    return {"booking": {"mode": "divisible", "target": {"kind": "case", "scope_id": None, "ad_id": None, "mapping_ids": []},
                       "citation": {"source_id": evidence.request.case_id, "quote": evidence.request.question},
                       "max_options": None, "option_limit_ids": []},
            "record_mappings": [], "material_gate": {"state": "clear", "reason": "no unresolved material restriction",
                              "target": {"mapping_ids": [], "kind": "case", "scope_id": None, "ad_id": None},
                              "purpose": "current_booking",
                              "citations": [{"source_id": evidence.request.case_id,
                                             "quote": evidence.request.question[:24]}]},
            "restrictions": [],
            "snapshot_hints": [], "minimum_qualifying_counts": [],
            "monetary_terms": [], "shared_caps": [], "fixed_options": [],
            "exclusive_groups": [], "blocked_placements": [], "creative_checks": []}


class FakeTransport:
    def __init__(self, values):
        self.values = list(values)
        self.calls = 0

    def send(self, *, model, **kwargs):
        self.calls += 1
        value = self.values[min(self.calls - 1, len(self.values) - 1)]
        return value if isinstance(value, dict) and "status" in value else response(model, value)


class RuntimeTransport:
    def __init__(self):
        self.calls = 0
        self.uncertain = False

    def send(self, *, model, prompt, content, **kwargs):
        self.calls += 1
        payload = json.loads(content[0]["text"])
        if prompt == PROMPTS["interpret"]:
            request = payload["request"]
            value = {"record_mappings": [], "material_gate": {"state": "clear", "reason": "reviewed request",
                                       "target": {"mapping_ids": [], "kind": "case", "scope_id": None, "ad_id": None},
                                       "purpose": "current_booking",
                                       "citations": [{"source_id": request["source_id"],
                                                      "quote": request["question"][:24]}]},
                     "restrictions": [],
                     "snapshot_hints": [], "minimum_qualifying_counts": [],
                     "monetary_terms": [], "shared_caps": [], "fixed_options": [],
                     "exclusive_groups": [], "blocked_placements": [], "creative_checks": []}
        elif prompt == PROMPTS["definition"]:
            definition = payload["measurement_definition"]
            value = {"relation": "uncertain" if self.uncertain else "matching",
                     "series_key": repr(definition), "authority_rank": 0,
                     "reason": "brief review", "brief_quote": payload["brief"][:24],
                     "definition_quote": definition[:24] if definition is not None else None,
                     "inherit_brief": definition is None and not self.uncertain, "supersessions": []}
        elif prompt == PROMPTS["rationale"]:
            value = {"fact_ids": payload["required_fact_ids"]}
        else:
            quote = payload["ad_copy"] or payload["cta"] or ""
            frame = payload["frames"][0] if payload["frames"] else None
            value = {"clearance": "clear" if frame or quote else "uncertain",
                     "reason": "inspected supplied creative",
                     "observations": [{"ad_id": payload["ad_id"],
                                       "source_id": frame["source_id"] if frame else payload["ad_id"],
                                       "quote": None if frame else quote,
                                       "frame_id": frame["frame_id"] if frame else None,
                                       "description": "supplied asset or copy inspected"}] if frame or quote else []}
        return response(model, value)


class Phase4OfflineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.requests = read_requests(DATASET / "sample_marketing_requests.csv")

    def evidence(self):
        with DatasetReader() as reader:
            return reader.load_case(self.requests[0])

    def test_schema_rejects_wrong_types_extra_keys_and_malformed_response(self):
        evidence = self.evidence()
        good = valid_intent(evidence)
        validate_schema(good, SCHEMAS["interpret"])
        for bad in ({**good, "unexpected": 1}, {**good, "restrictions": "none"}):
            with self.assertRaises(ModelCallError):
                validate_schema(bad, SCHEMAS["interpret"])
        broken = {"status": "completed", "model": "gpt-6.2-sol",
                  "output": [{"type": "message", "content": [
                      {"type": "output_text", "text": "{bad json"}]}], "usage": {}}
        with tempfile.TemporaryDirectory() as directory:
            transport = FakeTransport((broken, broken))
            gateway = ModelGateway(fake_config(), Path(directory), transport)
            with self.assertRaisesRegex(ModelCallError, "malformed JSON"):
                gateway.call("interpret", {"request": evidence.request.case_id})
            self.assertEqual(transport.calls, 2)
            self.assertEqual(gateway.records[-1].attempts, 2)

    def test_unsupported_citations_values_units_and_dates_do_not_clear_intent(self):
        evidence = self.evidence()
        base = valid_intent(evidence)
        invalid = dict(base)
        invalid["material_gate"] = {**base["material_gate"],
                                    "citations": [{"source_id": "invented", "quote": "made up"}]}
        with self.assertRaises(ModelCallError):
            validate_intent(invalid, evidence)
        for term in ({"kind": "contribution", "value_usd": "99", "unit": "USD",
                      "citation": base["material_gate"]["citations"][0]},
                     {"kind": "contribution", "value_usd": "10", "unit": "units",
                      "citation": base["material_gate"]["citations"][0]}):
            with self.subTest(term=term["unit"]):
                with self.assertRaises(ModelCallError):
                    validate_intent({**base, "monetary_terms": [term]}, evidence)
        quote = base["material_gate"]["citations"][0]
        placement = {"scope_id": evidence.deliveries[0].scope_id,
                     "ad_id": evidence.deliveries[0].ad_id}
        cap = {"cap_id": "draft", "members": [placement], "max_spend_usd": "10",
               "effective_on": "2026-06-01", "reported_on": "2026-06-01", "citation": quote}
        with self.assertRaises(ModelCallError):
            validate_intent({**base, "shared_caps": [cap]}, evidence)

    def test_structured_request_field_span_is_valid_but_invented_field_is_not(self):
        evidence = self.evidence()
        base = valid_intent(evidence)
        fields = model.canonical(request_payload(evidence.request)).decode("utf-8")
        quote = '"secondary_limit_pct":"' + str(evidence.request.secondary_limit_pct) + '"'
        self.assertIn(quote, fields)
        cited = {**base, "material_gate": {**base["material_gate"], "citations": [
            *base["material_gate"]["citations"], {"source_id": evidence.request.case_id, "quote": quote}]}}
        parsed = validate_intent(cited, evidence)
        self.assertTrue(any(span.container == "request.fields" for span in parsed.spans))
        invented = {**cited, "material_gate": {**cited["material_gate"], "citations": [
            *base["material_gate"]["citations"], {"source_id": evidence.request.case_id, "quote": '"secondary_limit_pct":"999"'}]}}
        with self.assertRaises(ModelCallError):
            validate_intent(invented, evidence)

    def test_uncertain_restriction_and_definition_block_clearance(self):
        evidence = self.evidence()
        evidence = replace(evidence, request=replace(evidence.request,
                           question=evidence.request.question + " All current placements require review."))
        base = valid_intent(evidence)
        restriction = {"kind": "creative", "state": "uncertain", "reason": "asset not checked",
                       "target": {"mapping_ids": [], "kind": "case", "scope_id": None, "ad_id": None},
                       "purpose": "current_booking", "citation": {
                           "source_id": evidence.request.case_id, "quote": "All current placements require review."}}
        parsed = validate_intent({**base, "restrictions": [restriction]}, evidence)
        self.assertEqual(parsed.planning.restrictions[0].state, "uncertain")
        definition = next(row.measurement_definition for row in evidence.outcomes
                          if row.event == evidence.request.success_event and row.stage == "outcome")
        judgment = validate_definition({"relation": "uncertain", "series_key": "unresolved",
                                        "authority_rank": 0, "reason": "cohort unclear",
                                        "brief_quote": evidence.brief.text[:24],
                                        "definition_quote": definition[:24] if definition else None},
                                       evidence, definition)
        selected = select_snapshots(evidence, SnapshotIntent(), (judgment,))
        self.assertTrue(any(item.primary.state == "needs_review" for item in selected.deliveries))

    def test_conflicting_series_authority_cannot_enter_planner(self):
        evidence = self.evidence()
        first = DefinitionJudgment(evidence.brief.sha256, "definition A", "matching",
                                   "shared series", 1, "cited brief and definition")
        second = DefinitionJudgment(evidence.brief.sha256, "definition B", "matching",
                                    "shared series", 2, "cited brief and definition")
        self.assertIsNone(_judgment_conflict((first, second)))
        self.assertIsNotNone(_judgment_conflict((first, replace(second, definition=first.definition))))

    def test_cache_reuses_valid_outputs_and_invalidates_versions_assets_and_model(self):
        value = {"fact_ids": ["budget"]}
        transport = FakeTransport((value,))
        with tempfile.TemporaryDirectory() as directory:
            gateway = ModelGateway(fake_config(), Path(directory), transport)
            payload = {"ledger": "one"}
            gateway.call("rationale", payload, asset_hashes=("asset-a",))
            gateway.call("rationale", payload, asset_hashes=("asset-a",))
            self.assertEqual(transport.calls, 1)
            self.assertTrue(gateway.records[-1].cache_hit)
            self.assertEqual(gateway.records[-1].estimated_cost_usd, Decimal(0))
            gateway.call("rationale", payload, asset_hashes=("asset-b",))
            gateway.call("rationale", {"ledger": "two"}, asset_hashes=("asset-a",))
            self.assertEqual(transport.calls, 3)
            other = ModelGateway(fake_config("gpt-6.1-terra"), Path(directory), transport)
            other.call("rationale", payload, asset_hashes=("asset-a",))
            self.assertEqual(transport.calls, 4)
            old_prompt, old_schema = model.PROMPT_VERSION, model.SCHEMA_VERSION
            try:
                model.PROMPT_VERSION = old_prompt + "-changed"
                gateway.call("rationale", payload, asset_hashes=("asset-a",))
                model.SCHEMA_VERSION = old_schema + "-changed"
                gateway.call("rationale", payload, asset_hashes=("asset-a",))
            finally:
                model.PROMPT_VERSION, model.SCHEMA_VERSION = old_prompt, old_schema
            self.assertEqual(transport.calls, 6)

    def test_cached_response_is_revalidated(self):
        value = {"fact_ids": ["budget"]}
        transport = FakeTransport((value,))
        with tempfile.TemporaryDirectory() as directory:
            gateway = ModelGateway(fake_config(), Path(directory), transport)
            gateway.call("rationale", {"ledger": "one"})
            key = gateway.records[-1].cache_key
            path = Path(directory) / (key + ".json")
            saved = json.loads(path.read_text(encoding="utf-8"))
            saved["value"] = {"fact_ids": "wrong type"}
            path.write_text(json.dumps(saved), encoding="utf-8")
            gateway.call("rationale", {"ledger": "one"})
            self.assertEqual(transport.calls, 2)
            self.assertFalse(gateway.records[-1].cache_hit)

    def test_actual_image_and_video_frames_and_unsupported_creative_citations(self):
        evidence = self.evidence()
        image_ad = next(ad for ad in evidence.ads if ad.media_path and ad.media_path.endswith(".jpg"))
        frames, asset_hash = prepare_creative(evidence, image_ad, DATASET)
        self.assertEqual(len(frames), 1)
        self.assertEqual(len(asset_hash), 64)
        bad = {"clearance": "clear", "reason": "claimed inspection",
               "observations": [{"ad_id": image_ad.ad_id, "source_id": image_ad.ad_id,
                                 "quote": None, "frame_id": "invented-frame", "description": "claim"}]}
        with self.assertRaises(ModelCallError):
            validate_creative(bad, image_ad, frames)
        copy = image_ad.ad_copy or image_ad.cta
        valid_copy = {"clearance": "clear", "reason": "copy inspected",
                      "observations": [{"ad_id": image_ad.ad_id, "source_id": image_ad.ad_id,
                                        "quote": copy, "frame_id": None, "description": "quoted copy"}]}
        self.assertEqual(validate_creative(valid_copy, image_ad, frames).clearance, "clear")
        wrong_source = {**valid_copy, "observations": [{**valid_copy["observations"][0],
                                                         "source_id": "ad_copy"}]}
        with self.assertRaises(ModelCallError):
            validate_creative(wrong_source, image_ad, frames)
        with self.assertRaises(ModelCallError):
            validate_creative({"clearance": "blocked", "reason": "unsupported block",
                               "observations": []}, image_ad, frames)
        video_ad = next(ad for ad in evidence.ads if ad.media_path and ad.media_path.endswith(".mp4"))
        frames, _ = prepare_creative(evidence, video_ad, DATASET)
        self.assertTrue(frames)
        self.assertTrue(all(frame.timestamp_ms is not None for frame in frames))
        segments = {item.segment_report_id: item for item in evidence.video_segments}
        for frame in frames:
            if frame.source_id in segments:
                segment = segments[frame.source_id]
                self.assertLessEqual(segment.segment_start_ms, frame.timestamp_ms)
                self.assertLessEqual(frame.timestamp_ms, segment.segment_end_ms)

    def test_rationale_rejects_unknown_numbers_and_ids(self):
        ledger = {"rationale_facts": {"budget": "Budget: $55."}, "required_fact_ids": ["budget"]}
        _validate_rationale({"fact_ids": ["budget"]}, ledger)
        with self.assertRaises(ModelCallError):
            _validate_rationale({"text": "Allocate $999.", "source_ids": []}, ledger)
        with self.assertRaises(ModelCallError):
            _validate_rationale({"text": "Use outcome-report_999.", "source_ids": []}, ledger)
        with self.assertRaises(ModelCallError):
            _validate_rationale({"text": "Use campaign_999.", "source_ids": []}, ledger)

    def test_runtime_path_and_warm_cache_without_sample_answers(self):
        request = next(item for item in self.requests if not CREATIVE_CUE.search(item.question))
        transport = RuntimeTransport()
        with tempfile.TemporaryDirectory() as directory, DatasetReader() as reader:
            gateway = ModelGateway(fake_config(), Path(directory), transport)
            cold = run_case(request, reader, gateway)
            first_calls = transport.calls
            warm = run_case(request, reader, gateway)
            self.assertGreater(first_calls, 0)
            self.assertEqual(transport.calls, first_calls)
            self.assertEqual(cold.plan.allocations, warm.plan.allocations)
            self.assertIsNotNone(cold.intent)
            self.assertTrue(cold.intent.spans)
            self.assertTrue(all(record.cache_hit for record in warm.calls))


if __name__ == "__main__":
    unittest.main()
