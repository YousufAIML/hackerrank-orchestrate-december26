"""Unchanged sanitized pilot outputs, never inserted into the validated cache."""
import copy
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data import DATASET, DatasetReader, read_requests
from interpretation import validate_intent
from model import ModelCallError


class PilotRepairTests(unittest.TestCase):
    def load(self, name):
        raw = json.loads((Path(__file__).parent / "fixtures/pilot_phase4" / (name + ".json")).read_bytes())
        source = raw["material_gate"]["citations"][0]["source_id"]
        requests = (*read_requests(DATASET / "sample_marketing_requests.csv"), *read_requests())
        with DatasetReader() as reader:
            return raw, reader.load_case(next(r for r in requests if r.case_id == source))

    def test_active_inventory_citations_validate_without_changing_outputs(self):
        for name in ("video_inventory", "still_inventory"):
            raw, evidence = self.load(name)
            original = copy.deepcopy(raw)
            parsed = validate_intent(raw, evidence)
            self.assertEqual(raw, original)
            self.assertTrue(parsed.creative_checks)
            later = evidence.request.as_of + timedelta(days=1)
            future = replace(evidence, ad_limits=tuple(replace(row, effective_on=later)
                                                      for row in evidence.ad_limits))
            with self.assertRaises(ModelCallError):
                validate_intent(raw, future)
            unrelated = replace(evidence, ad_limits=tuple(replace(row, ad_id="unrelated")
                                                         for row in evidence.ad_limits))
            with self.assertRaises(ModelCallError):
                validate_intent(raw, unrelated)

    def test_latest_audit_protocol_aliases_do_not_authorize_wrong_units(self):
        raw, evidence = self.load("latest_audit")
        original = copy.deepcopy(raw)
        hint, = validate_intent(raw, evidence).snapshot.hints
        self.assertEqual((hint.value, hint.unit), ("latest", "publication"))
        self.assertEqual(raw, original)
        report, report_evidence = self.load("latest_audit_report")
        self.assertEqual(validate_intent(report, report_evidence).snapshot.hints[0].unit, "publication")
        raw["snapshot_hints"][0]["unit"] = "USD"
        with self.assertRaises(ModelCallError):
            validate_intent(raw, evidence)

    def test_omitted_fixed_options_cannot_enter_divisible_planner(self):
        for name in ("case_54_missing_options", "case_59_missing_options"):
            raw, evidence = self.load(name)
            self.assertFalse(raw["fixed_options"])
            with self.assertRaisesRegex(ModelCallError, "divisible funding forbidden"):
                validate_intent(raw, evidence)
