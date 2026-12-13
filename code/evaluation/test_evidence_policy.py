"""Offline policy regressions with synthetic rows and cached runtime judgments."""
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
import tempfile
from unittest.mock import patch

from test_phase2b import SyntheticEvidence
from test_phase4 import fake_config, response
import test_saved_interpretations as saved
from agent import definition_payload
from evidence import DefinitionJudgment, Supersession, SnapshotIntent, select_snapshots
from interpretation import validate_definition, validate_intent
from model import ModelCallError, ModelGateway
from metrics import compute_metrics
from creative import prepare_creative, validate_creative
from data import DATASET


class EvidencePolicyTests(SyntheticEvidence):
    def judgment(self, definition, relation="matching", rank=1, key="cohort", **kwargs):
        return DefinitionJudgment(self.brief.sha256, definition, relation, key, rank, "fixture", **kwargs)

    def selection(self, rows, judgments):
        rows = [replace(r, source=replace(r.source, source_id=r.report_id)) for r in rows]
        e = self.evidence(outcomes=tuple(rows))
        selected = select_snapshots(e, SnapshotIntent(), tuple(judgments)).deliveries[0]
        ids = [d.source.source_id for d in selected.primary.decisions]
        self.assertCountEqual(ids, [r.report_id for r in rows])
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(d.reason for d in selected.primary.decisions))
        return selected

    def test_older_uncertain_pending_needs_supported_reconciliation(self):
        old = self.outcome("open", None, definition="Qualification review open")
        final = self.outcome("final", 20, reported_on=self.request.as_of,
                             definition="Final reconciled qualifying outcomes")
        old = replace(old, reported_on=self.request.as_of - timedelta(days=1))
        unknown = self.judgment(old.measurement_definition, "uncertain", 0)
        authoritative = self.judgment(final.measurement_definition)
        self.assertEqual(self.selection((old, final), (unknown, authoritative)).primary.state, "needs_review")
        edge = Supersession(old.report_id, final.report_id, final.measurement_definition, "same cohort reconciliation")
        authoritative = replace(authoritative, supersessions=(edge,))
        selected = self.selection((old, final), (unknown, authoritative))
        self.assertEqual(selected.primary.report.report_id, "final")
        self.assertIn("supersession", selected.primary.decisions[0].reason)
        # The independently validated reconciliation also resolves this older
        # row when its own model response is absent or rejected.
        self.assertEqual(self.selection((old, final), (authoritative,)).primary.report.report_id, "final")

    def test_newer_authoritative_pending_replaces_count_without_fallback(self):
        old = self.outcome("count", 20, definition="Final outcomes")
        old = replace(old, reported_on=self.request.as_of - timedelta(days=1))
        pending = replace(old, report_id="pending", count=None, reported_on=self.request.as_of,
                          measurement_definition="Authoritative replacement cohort audit")
        a = self.judgment(old.measurement_definition)
        b = self.judgment(pending.measurement_definition, rank=2,
            supersessions=(Supersession(old.report_id, pending.report_id,
                                       pending.measurement_definition, "authoritative same-cohort replacement"),))
        selected = self.selection((old, pending), (a, b))
        self.assertEqual(selected.primary.report.report_id, "pending")
        self.assertEqual(compute_metrics(selected, self.request).primary_status, "pending")

    def test_incompatible_cohort_and_competing_definitions(self):
        signed = self.outcome("signed", 20, definition="Signed cohort")
        competing = replace(signed, report_id="other", measurement_definition="Different cohort")
        a = self.judgment(signed.measurement_definition)
        b = self.judgment(competing.measurement_definition, "incompatible", 10, "other")
        self.assertEqual(self.selection((signed, competing), (a, b)).primary.report.report_id, "signed")
        b = replace(b, relation="matching", authority_rank=1)
        self.assertEqual(self.selection((signed, competing), (a, b)).primary.state, "ambiguous")
        older = replace(signed, reported_on=self.request.as_of - timedelta(days=1))
        false_merge = replace(b, supersessions=(Supersession(older.report_id, competing.report_id,
                                competing.measurement_definition, "claimed replacement"),))
        self.assertEqual(self.selection((older, competing), (a, false_merge)).primary.state, "ambiguous")
        b = replace(b, relation="uncertain", authority_rank=0)
        self.assertEqual(self.selection((signed, competing), (a, b)).primary.state, "needs_review")
        # A newer timestamp cannot itself dismiss an unresolved distinct cohort.
        competing = replace(competing, reported_on=self.request.as_of - timedelta(days=1))
        self.assertEqual(self.selection((signed, competing), (a, b)).primary.state, "needs_review")

    def test_all_compatible_reports_retained_on_conflict_or_review(self):
        a = self.outcome("a", 20, definition="cohort")
        b = replace(a, report_id="b", count=21)
        self.assertEqual(self.selection((a, b), (self.judgment("cohort"),)).primary.state, "ambiguous")
        unknown = replace(a, report_id="unknown", measurement_definition="unknown")
        self.selection((a, b, unknown), (self.judgment("cohort"),))
        earlier = replace(a, report_id="earlier", reported_on=self.request.as_of - timedelta(days=1))
        self.selection((earlier, a, b), (self.judgment("cohort"),))


class ReleasePolicyTests(unittest.TestCase):
    load = saved.SavedInterpretationTests.load
    setUpClass = classmethod(saved.SavedInterpretationTests.setUpClass.__func__)

    def draft(self, evidence, definition=None):
        return {"relation": "matching", "series_key": "requested-outcomes", "authority_rank": 1,
                "reason": "requested qualifying outcome with intact client lineage",
                "brief_quote": evidence.brief.text[evidence.brief.text.index("Qualifying outcome"):][:120],
                "definition_quote": definition, "inherit_brief": definition is None, "supersessions": []}

    def test_null_annotation_lineage_contradiction_and_runtime_caching(self):
        _, evidence = self.load("city")
        raw = self.draft(evidence)
        payload = definition_payload(evidence, None)
        class Transport:
            calls = 0
            def send(self, **kwargs):
                self.calls += 1
                return response(kwargs["model"], raw)
        transport = Transport()
        with tempfile.TemporaryDirectory() as folder:
            gateway = ModelGateway(fake_config(), Path(folder), transport, max_attempts=1)
            with patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")):
                output = gateway.call("definition", payload, validator=lambda v: validate_definition(v, evidence, None))
                offline = ModelGateway(fake_config(), Path(folder), allow_provider=False)
                self.assertEqual(offline.call("definition", payload,
                    validator=lambda v: validate_definition(v, evidence, None)), output)
                self.assertEqual(transport.calls, 1)
                self.assertTrue(offline.records[-1].cache_hit)
                changed = {**payload, "as_of": "changed"}
                with self.assertRaisesRegex(ModelCallError, "provider access disabled"):
                    offline.call("definition", changed)
        judgment = validate_definition(raw, evidence, None)
        selected = select_snapshots(evidence, SnapshotIntent(), (judgment,))
        self.assertTrue(all(r.primary.report for r in selected.deliveries))
        self.assertFalse(any(r.primary.report for r in select_snapshots(
            replace(evidence, ads=tuple(replace(a, ad_source="peer") for a in evidence.ads)),
            SnapshotIntent(), (judgment,)).deliveries))
        target = evidence.outcomes[0]
        contradictory = replace(target, report_id="contradiction", stage="outcome",
            event=evidence.request.success_event, measurement_definition="incompatible cohort")
        rival = DefinitionJudgment(evidence.brief.sha256, contradictory.measurement_definition,
                                    "incompatible", "other", 1, "different cohort")
        altered = replace(evidence, outcomes=(*evidence.outcomes, contradictory))
        local = select_snapshots(altered, SnapshotIntent(), (judgment, rival)).deliveries
        self.assertTrue(any(s.primary.state == "needs_review" for s in local))
        bad = {**raw, "inherit_brief": False}
        with self.assertRaisesRegex(ModelCallError, "explicit brief inheritance"):
            validate_definition(bad, evidence, None)

    def test_timestamp_citation_allows_visual_samples_but_actual_requirements_block(self):
        raw, evidence = self.load("video")
        for check in raw["creative_checks"]:
            check.update(requirement="visual_frames", strict_time=False)
        parsed = validate_intent(raw, evidence)
        check = parsed.creative_checks[0]
        ad = next(a for a in evidence.ads if a.ad_id == check.ad_id)
        frames, _ = prepare_creative(evidence, ad, DATASET)
        frame = frames[0]
        result = validate_creative({"clearance": "clear", "reason": "sample supports visual criterion",
            "observations": [{"ad_id": ad.ad_id, "source_id": frame.source_id, "frame_id": frame.frame_id,
                              "quote": None, "description": "visible detail"}]}, ad, frames, check=check)
        self.assertEqual(result.clearance, "clear")
        self.assertEqual(result.observations[0].timestamp_certainty, "approximate")
        self.assertEqual(result.inspection_scope, "sampled_frames_only")
        self.assertEqual(result.unassessed, ("unseen video intervals", "audio"))
        for requirement in (" An exact playback timestamp is required.", " Check every frame throughout the clip."):
            altered = replace(evidence, request=replace(evidence.request,
                question=evidence.request.question + requirement))
            with self.assertRaises(ModelCallError):
                validate_intent(raw, altered)

    def test_supersession_source_dates_ids_and_lineage_are_validated(self):
        _, evidence = self.load("minimum")
        final = next(r for r in evidence.outcomes if r.measurement_definition and r.count is not None
                     and r.event == evidence.request.success_event)
        old = next(r for r in evidence.outcomes if r.delivery_id == final.delivery_id and r.count is None)
        raw = self.draft(evidence, final.measurement_definition)
        raw["supersessions"] = [{"older_report_id": old.report_id, "newer_report_id": final.report_id,
                                "quote": final.measurement_definition, "reason": "final reconciliation of same cohort"}]
        validate_definition(raw, evidence, final.measurement_definition)
        for field, value in (("older_report_id", "invented"), ("newer_report_id", old.report_id),
                             ("quote", "invented quote")):
            changed = {**raw, "supersessions": [{**raw["supersessions"][0], field: value}]}
            with self.assertRaisesRegex(ModelCallError, "supersession"):
                validate_definition(changed, evidence, final.measurement_definition)
        for altered_final in (replace(final, reported_on=evidence.request.as_of + timedelta(days=1)),
                              replace(final, delivery_id="different-delivery")):
            altered = replace(evidence, outcomes=tuple(altered_final if r == final else r for r in evidence.outcomes))
            with self.assertRaisesRegex(ModelCallError, "supersession"):
                validate_definition(raw, altered, final.measurement_definition)
