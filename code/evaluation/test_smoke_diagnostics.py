"""Offline persistence, failure isolation, and cache-only process replay."""

import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from model import ModelCallError, ModelGateway
from smoke_artifacts import SmokeArtifacts
from test_phase4 import FakeTransport, fake_config, response


class SmokeDiagnosticTests(unittest.TestCase):
    def test_summary_preserves_separate_interval_and_copy_checks_for_one_ad(self):
        from types import SimpleNamespace
        from creative import CreativeReview
        from smoke_phase4 import summarize
        checks = (CreativeReview("ad", "uncertain", "sparse", (), None, ("coverage gap",), "video_interval"),
                  CreativeReview("ad", "clear", "observed", (), None, (), "copy"))
        plan = SimpleNamespace(case_id="fixture", allocations=(), unallocated_budget_usd=10, review_reasons=())
        case = SimpleNamespace(plan=plan, calls=(), review_reasons=(), definition_judgments=(), creative_reviews=checks)
        rows = summarize([case], "offline")["cases"][0]["creative_clearances"]
        self.assertEqual([(r["requirement"], r["clearance"]) for r in rows],
                         [("video_interval", "uncertain"), ("copy", "clear")])
        self.assertEqual(rows[0]["coverage_gaps"], ["coverage gap"])

    def test_warm_pass_never_retries_a_failed_cold_response(self):
        from smoke_phase4 import run_smoke
        from data import DATASET, DatasetReader, read_requests
        request = read_requests(DATASET / "sample_marketing_requests.csv")[0]
        transport = FakeTransport(({"invalid": "interpretation"},))
        with tempfile.TemporaryDirectory() as directory, DatasetReader() as reader:
            result = run_smoke((request,), reader, fake_config(), Path(directory) / "run",
                               transport=transport, max_attempts=1)
            self.assertEqual(transport.calls, 1)
            self.assertEqual(result["cold"]["model_calls"], 1)
            self.assertEqual(result["warm"]["model_calls"], 0)
            journal = (Path(directory) / "run/warm/attempts.jsonl").read_text()
            self.assertNotIn("attempt_started", journal)
            self.assertIn("provider_disabled", journal)

    def test_attempts_are_durable_before_validation_and_invalid_outputs_never_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = SmokeArtifacts(root / "artifacts")
            bad = response("gpt-6.2-sol", {"not": "the schema"})
            transport = FakeTransport((bad, bad))
            gateway = ModelGateway(fake_config(), root / "cache", transport, artifacts=store)
            with self.assertRaises(ModelCallError):
                gateway.call("rationale", {"ledger": "offline"})
            events = [json.loads(line) for line in (store.root / "attempts.jsonl").read_text().splitlines()]
            self.assertEqual([event["event"] for event in events],
                             ["attempt_started", "attempt_received", "attempt_failed"] * 2)
            self.assertEqual(len(list((store.root / "failures").glob("*.json"))), 2)
            self.assertFalse((store.root / "validated").exists())
            self.assertFalse(list((root / "cache").glob("*.json")))
            self.assertEqual(sum(event.get("usage", {}).get("input_tokens", 0) for event in events), 200)
            good = {"fact_ids": ["budget"]}
            transport.values = [good]
            def validate(value):
                durable = (store.root / "attempts.jsonl").read_text()
                self.assertEqual(json.loads(durable.splitlines()[-1])["event"], "attempt_received")
            gateway.call("rationale", {"ledger": "offline"}, validator=validate)
            self.assertEqual(len(list((root / "cache").glob("*.json"))), 1)

    def test_missing_usage_and_failure_redaction_are_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            secret = "local-secret-canary"
            config = replace(fake_config(), api_key=secret)
            bad = response(config.models["rationale"], {"fact_ids": [secret]})
            bad.pop("usage")
            gateway = ModelGateway(config, root / "cache", FakeTransport((bad,)))
            with self.assertRaises(ModelCallError):
                gateway.call("rationale", {})
            self.assertFalse(gateway.records[-1].usage_complete)
            self.assertIsNone(gateway.records[-1].estimated_cost_usd)
            text = "\n".join(path.read_text() for path in root.rglob("*") if path.is_file())
            self.assertNotIn(secret, text)
            events = [json.loads(line) for line in
                      (root / "cache/diagnostics/attempts.jsonl").read_text().splitlines()]
            received = [event for event in events if event["event"] == "attempt_received"]
            self.assertTrue(all(event["usage_state"] == "missing" for event in received))
            self.assertIn("input_tokens", received[0]["missing_usage_fields"])
            self.assertFalse(list((root / "cache").glob("*.json")))

    def test_transport_failure_is_recorded_without_assuming_zero_cost(self):
        class FailingTransport:
            def send(self, **kwargs):
                raise RuntimeError("do not log arbitrary transport exception content")
        with tempfile.TemporaryDirectory() as directory:
            gateway = ModelGateway(fake_config(), Path(directory), FailingTransport())
            with self.assertRaises(ModelCallError):
                gateway.call("rationale", {})
            events = [json.loads(line) for line in
                      (Path(directory) / "diagnostics/attempts.jsonl").read_text().splitlines()]
            self.assertEqual([event["event"] for event in events],
                             ["attempt_started", "attempt_failed"] * 2)
            self.assertTrue(all(event["usage_state"] == "missing" for event in events
                                if event["event"] == "attempt_failed"))
            self.assertIsNone(gateway.records[-1].estimated_cost_usd)

    def test_artifacts_survive_exit_and_new_process_replays_identical_review_plan_offline(self):
        script = r'''
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / "code"))
sys.path.insert(0, str(Path.cwd() / "code/evaluation"))
import urllib.request
from data import DATASET, DatasetReader, read_requests
from smoke_phase4 import run_smoke
from test_phase4 import RuntimeTransport, fake_config
def forbidden(*args, **kwargs):
    raise AssertionError("provider access is disabled")
urllib.request.urlopen = forbidden
class NoTransport:
    send = forbidden
request = sorted(read_requests(DATASET / "sample_marketing_requests.csv"), key=lambda x:x.case_id)[0]
cache_only = sys.argv[2] == "replay"
transport = NoTransport() if cache_only else RuntimeTransport()
if not cache_only:
    transport.uncertain = True
with DatasetReader() as reader:
    result = run_smoke((request,), reader, fake_config(), Path(sys.argv[1]),
                       transport=transport, cache_only=cache_only)
print(json.dumps(result))
'''
        cwd = Path(__file__).resolve().parents[2]
        ignored = cwd / ".smoke_runs"
        ignored.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ignored) as directory:
            root = Path(directory) / "persistent-run"
            def child(mode):
                result = subprocess.run([sys.executable, "-B", "-c", script, str(root), mode],
                                        cwd=cwd, capture_output=True, text=True, check=True)
                return json.loads(result.stdout)
            cold = child("cold")  # child has exited before any artifact assertions
            cases = list((root / "cold/cases").glob("*.json"))
            self.assertEqual(len(cases), 1)
            saved = json.loads(cases[0].read_text())
            self.assertTrue(saved["case"]["plan"]["review_reasons"])
            self.assertEqual(saved["case"]["plan"]["allocations"], [])
            self.assertIsNotNone(saved["case"]["applied_material_gate"])
            self.assertTrue(saved["report_selection"]["deliveries"])
            decisions = [decision for item in saved["report_selection"]["deliveries"]
                         for role in ("primary", "secondary") for decision in item[role]["decisions"]]
            self.assertTrue(any(decision["selected"] for decision in decisions))
            self.assertTrue(any(not decision["selected"] for decision in decisions))
            self.assertTrue(all(decision["source"]["source_id"] for decision in decisions))
            self.assertTrue(list((root / "cold/validated").glob("*.json")))
            warm = child("replay")
            replay_root = Path(warm["artifact_directory"])
            replay = json.loads(next((replay_root / "cache_only/cases").glob("*.json")).read_text())
            self.assertEqual(saved["case"]["plan"], replay["case"]["plan"])
            self.assertEqual(saved["case"]["review_reasons"], replay["case"]["review_reasons"])
            self.assertEqual(saved["report_selection"], replay["report_selection"])
            self.assertEqual(saved["case"]["applied_material_gate"], replay["case"]["applied_material_gate"])
            self.assertEqual(warm["cache_only"]["model_calls"], 0)
            self.assertGreater(warm["cache_only"]["cache_hits"], 0)
            self.assertTrue((root / "summary.json").is_file())
            self.assertEqual(cold["warm"]["model_calls"], 0)

    def test_cache_only_miss_never_calls_provider(self):
        class ForbiddenTransport:
            def send(self, **kwargs):
                self.fail("provider must not be called")
        with tempfile.TemporaryDirectory() as directory:
            gateway = ModelGateway(fake_config(), Path(directory), ForbiddenTransport(), allow_provider=False)
            with self.assertRaisesRegex(ModelCallError, "provider access disabled"):
                gateway.call("rationale", {})
            events = (Path(directory) / "diagnostics/attempts.jsonl").read_text()
            self.assertNotIn("attempt_started", events)


if __name__ == "__main__":
    unittest.main()
