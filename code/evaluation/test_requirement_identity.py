"""Offline requirement isolation and per-series recency regressions."""
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
import tempfile
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import apply_creative_judgment, creative_hold, run_case
from creative import CreativeReview
from data import DATASET
from evidence import DefinitionJudgment, SnapshotIntent, select_snapshots
from interpretation import CreativeCheck, validate_intent
from metrics import compute_metrics
from model import ModelCallError, ModelGateway
from model_prompts import PROMPTS
from source_rules import SourcedRestriction, Target, TextAuthority
from test_phase2b import SyntheticEvidence
from test_phase3 import PlanningFixture
from test_phase4 import RuntimeTransport, fake_config, response, valid_intent


class RequirementIdentityTests(PlanningFixture):
    def test_clear_copy_preserves_video_or_audio_in_both_processing_orders(self):
        question = "scope_a ad_a current booking requires copy, video and audio at 0 ms and 1000 ms."
        evidence = self.evidence(
            (self.history("scope_a", "ad_a", "a", "10", 10),
             self.history("scope_b", "ad_b", "b", "10", 10)),
            (self.scope("scope_a"), self.scope("scope_b")),
            (self.ad("ad_a"), self.ad("ad_b")), question=question)
        raw = valid_intent(evidence)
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
            return CreativeReview(check.ad_id, "clear" if check.requirement == "copy" else "uncertain",
                check.requirement + " judgment", (), None, (), check.requirement,
                requirement_id=check.requirement_id)
        for unresolved in ("video_interval", "audio"):
            for order in (("copy", unresolved), (unresolved, "copy")):
                with self.subTest(order=order):
                    raw["creative_checks"] = [{
                        "ad_id": "ad_a", "target": {"kind": "placement", "scope_id": "scope_a",
                            "ad_id": "ad_a", "mapping_ids": []},
                        "purpose": "current_booking", "requirement": requirement,
                        "start_ms": 0 if requirement == "video_interval" else None,
                        "end_ms": 1000 if requirement == "video_interval" else None,
                        "strict_time": True, "time_record_ids": [], "condition": "none",
                        "citation": {"source_id": evidence.request.case_id, "quote": question}}
                        for requirement in order]
                    with tempfile.TemporaryDirectory() as directory, patch("agent.inspect_creative", inspect), patch(
                            "urllib.request.urlopen", side_effect=AssertionError("network forbidden")):
                        case = run_case(evidence.request, Reader(),
                            ModelGateway(fake_config(), Path(directory), Transport()))
                    self.assertEqual(len({c.requirement_id for c in case.intent.creative_checks}), 2)
                    self.assertTrue(all(c.requirement_id for c in case.intent.creative_checks))
                    self.assertEqual([a.placement for a in case.plan.allocations], [("scope_b", "ad_b")])
                    held = next(c for c in case.plan.candidates if c.placement == ("scope_a", "ad_a"))
                    self.assertIn(unresolved + " judgment", " ".join(held.reasons))
                    self.assertNotIn("copy judgment", " ".join(held.reasons))
                    self.assertFalse(any(call.errors for call in case.calls))

    def test_identity_does_not_clear_unlinked_or_other_obligations(self):
        authority = TextAuthority(self.request.case_id, "same instruction")
        target = Target("placement", "scope_a", "ad_a")
        copy = CreativeCheck("ad_a", target, "current_booking", "copy", None, None, authority,
                             requirement_id="copy")
        other = replace(copy, requirement_id="independent-copy")
        unlinked = SourcedRestriction(target, "current_booking", "uncertain", "independent", authority)
        review = CreativeReview("ad_a", "clear", "passed", (), None, requirement="copy", requirement_id="copy")
        remaining = apply_creative_judgment(
            [creative_hold(copy, "pending"), creative_hold(other, "independent pending"), unlinked], copy, review)
        self.assertEqual({r.requirement_id for r in remaining}, {"independent-copy", None})
        with self.assertRaisesRegex(ModelCallError, "identify its requirement"):
            apply_creative_judgment(remaining, other, review)

    def test_identical_requirements_get_distinct_execution_ids(self):
        question = "scope_a ad_a current booking requires copy."
        evidence = self.evidence((self.history("scope_a", "ad_a", "a", "10", 10),),
                                 (self.scope("scope_a"),), (self.ad("ad_a"),), question=question)
        raw = valid_intent(evidence)
        check = {"ad_id": "ad_a", "target": {"kind": "placement", "scope_id": "scope_a", "ad_id": "ad_a"},
                 "purpose": "current_booking", "requirement": "copy", "start_ms": None, "end_ms": None,
                 "strict_time": False, "time_record_ids": [], "condition": "none",
                 "citation": {"source_id": evidence.request.case_id, "quote": question}}
        raw["creative_checks"] = [check, check]
        parsed = validate_intent(raw, evidence)
        self.assertNotEqual(parsed.creative_checks[0].requirement_id, parsed.creative_checks[1].requirement_id)
        self.assertEqual(parsed.creative_checks, validate_intent(raw, evidence).creative_checks)
        raw["restrictions"] = [{"kind": "independent_creative", "state": "uncertain", "reason": "not checked",
            "target": check["target"], "purpose": "current_booking", "citation": check["citation"]}]
        parsed = validate_intent(raw, evidence)
        restriction, = parsed.restrictions
        self.assertTrue(restriction.requirement_id.startswith("restriction:"))
        self.assertNotIn(restriction.requirement_id, {c.requirement_id for c in parsed.creative_checks})


class SeriesRecencyTests(SyntheticEvidence):
    def test_older_high_rank_count_never_replaces_newer_low_rank_pending(self):
        old = self.outcome("old_numeric", 20, self.request.as_of - timedelta(days=1), "older definition")
        pending = self.outcome("new_pending", None, self.request.as_of, "newer definition")
        judgments = (
            DefinitionJudgment(self.brief.sha256, old.measurement_definition, "matching", "same cohort", 9, "fixture"),
            DefinitionJudgment(self.brief.sha256, pending.measurement_definition, "matching", "same cohort", 1, "fixture"))
        selected = select_snapshots(self.evidence(outcomes=(old, pending)), SnapshotIntent(), judgments).deliveries[0]
        self.assertEqual(selected.primary.state, "needs_review")
        self.assertIsNone(selected.primary.report)
        decisions = {d.source.source_id: d for d in selected.primary.decisions}
        self.assertIn("superseded", decisions[old.report_id].reason)
        self.assertIn("inconsistent same-series authority ranks", decisions[pending.report_id].reason)
        self.assertFalse(any(d.selected for d in decisions.values()))
        facts = compute_metrics(selected, self.request)
        self.assertIsNone(facts.qualifying_count)
        self.assertEqual(facts.primary_status, "unavailable")
        # Once the rank inconsistency is explicitly corrected, the pending row wins.
        corrected = (judgments[0], replace(judgments[1], authority_rank=9))
        pending_selection = select_snapshots(self.evidence(outcomes=(old, pending)),
                                            SnapshotIntent(), corrected).deliveries[0]
        self.assertEqual(pending_selection.primary.report.report_id, pending.report_id)
        self.assertEqual(compute_metrics(pending_selection, self.request).primary_status, "pending")
