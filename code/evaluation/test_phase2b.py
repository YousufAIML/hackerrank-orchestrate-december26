"""Phase 2b evidence, cutoff, snapshot, and arithmetic contracts."""

import csv
import json
import sqlite3
import subprocess
import sys
import unittest
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_UP, localcontext
from fractions import Fraction
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from data import (DATASET, AdLimit, CaseEvidence, ComparisonArm, DatasetReader, Delivery,
                  OutcomeReport, SecondaryReport, Source, VideoSegment, read_requests, visible_as_of)
from evidence import DefinitionJudgment, SnapshotIntent, select_snapshots
from check_submission_archives import ROOT as REPO_ROOT, check_archives, env_entries
from output_validator import METRIC_STATUSES
from metrics import (MetricIntent, PoolAuthority, compute_metrics, display_half_even,
                     pool_metrics, sum_decimal_exact)


class SyntheticEvidence(unittest.TestCase):
    def setUp(self):
        self.request = replace(read_requests(DATASET / "sample_marketing_requests.csv")[0],
                               as_of=date(2026, 6, 5), success_event="verified_event",
                               secondary_metric="quality_rate", secondary_limit_pct=Decimal("12.5"))
        with DatasetReader() as reader:
            self.brief = reader.load_brief(self.request.campaign_id)
        self.delivery = Delivery("delivery_a", "scope_a", date(2026, 6, 5), 100, 10, 10, 0,
                                 Decimal("100"), "ad_a", Source("delivery_report.sqlite", "delivery_report", "delivery_a"))

    def outcome(self, report_id="outcome_a", count=8, reported_on=date(2026, 6, 5),
                definition="verified distinct customer", delivery_id="delivery_a"):
        return OutcomeReport(report_id, delivery_id, "verified_event", "outcome", count,
                             reported_on, date(2026, 6, 9), definition,
                             Source("outcome_reports.sqlite", "outcome_reports", report_id))

    def secondary(self, report_id="secondary_a", numerator=1, denominator=8,
                  reported_on=date(2026, 6, 5), delivery_id="delivery_a", window=7):
        return SecondaryReport(report_id, delivery_id, "quality_rate", numerator, denominator,
                               window, reported_on, date(2026, 6, 9),
                               Source("secondary_reports.sqlite", "secondary_reports", report_id))

    def evidence(self, outcomes=None, secondary=None, deliveries=None):
        return CaseEvidence(self.request, self.brief, (), (),
                            tuple(deliveries if deliveries is not None else (self.delivery,)),
                            tuple(outcomes if outcomes is not None else (self.outcome(),)),
                            tuple(secondary if secondary is not None else (self.secondary(),)),
                            (), (), ())

    def judgments(self, *definitions):
        return tuple(DefinitionJudgment(self.brief.sha256, definition, "matching", definition or "null-series",
                                        0, "Injected qualifying-cohort judgment") for definition in definitions)

    def select(self, evidence=None, intent=SnapshotIntent(), judgments=None):
        evidence = evidence or self.evidence()
        if judgments is None:
            judgments = self.judgments("verified distinct customer")
        return select_snapshots(evidence, intent, judgments).deliveries[0]


class CutoffAndLoadingTests(SyntheticEvidence):
    def test_inclusive_cutoff_for_every_dated_record_type(self):
        cutoff = self.request.as_of
        outcome = self.outcome()
        secondary = self.secondary()
        limit = AdLimit("limit_a", "scope_a", "ad_a", Decimal(20), 4, cutoff, cutoff,
                        "signed capacity", Source("ad_limits.sqlite", "ad_limits", "limit_a"))
        comparison = ComparisonArm("comparison_a", "arm_a", "delivery_a", None, None, None, cutoff,
                                   Source("ab_tests.sqlite", "ab_tests", "comparison_a"))
        segment = VideoSegment("segment_a", "delivery_a", 0, 1000, 10, 5, 1, cutoff,
                               Source("video_segment_metrics.sqlite", "video_segment_metrics", "segment_a"))
        for record in (self.delivery, outcome, secondary, limit, comparison, segment):
            with self.subTest(record=record.source.source_id):
                self.assertTrue(visible_as_of(record, cutoff).visible)
        self.assertFalse(visible_as_of(replace(self.delivery, delivery_date=cutoff + timedelta(days=1)), cutoff).visible)
        self.assertFalse(visible_as_of(replace(outcome, reported_on=cutoff + timedelta(days=1)), cutoff).visible)
        self.assertFalse(visible_as_of(replace(secondary, reported_on=cutoff + timedelta(days=1)), cutoff).visible)
        self.assertFalse(visible_as_of(replace(comparison, reported_on=cutoff + timedelta(days=1)), cutoff).visible)
        self.assertFalse(visible_as_of(replace(segment, reported_on=cutoff + timedelta(days=1)), cutoff).visible)
        self.assertFalse(visible_as_of(replace(limit, reported_on=cutoff + timedelta(days=1)), cutoff).visible)
        self.assertEqual(visible_as_of(replace(limit, effective_on=cutoff + timedelta(days=1)), cutoff).reason,
                         "effective_on after as_of")
        self.assertTrue(visible_as_of(replace(outcome, settles_on=cutoff + timedelta(days=10)), cutoff).visible)
        with self.assertRaises(ValueError):
            visible_as_of(replace(outcome, reported_on=None), cutoff)

    def test_future_publication_is_kept_in_provenance_but_not_selected(self):
        future = self.outcome("outcome_future", 90, date(2026, 6, 6))
        selected = self.select(self.evidence(outcomes=(self.outcome(), future),
                                             secondary=(self.secondary(), self.secondary("secondary_future", 0, 8,
                                                                                         date(2026, 6, 6)))))
        self.assertEqual(selected.primary.report.report_id, "outcome_a")
        self.assertEqual(selected.secondary.report.report_id, "secondary_a")
        self.assertIn("reported_on after as_of", [d.reason for d in selected.primary.decisions])
        self.assertIn("reported_on after as_of", [d.reason for d in selected.secondary.decisions])

    def test_real_reader_is_typed_source_addressable_and_read_only(self):
        requests = read_requests(DATASET / "sample_marketing_requests.csv")
        self.assertEqual(len(requests), 37)
        with DatasetReader() as reader:
            cases = tuple(reader.load_case(request) for request in requests)
            self.assertTrue(all(case.request.case_id == case.scopes[0].case_id for case in cases))
            self.assertTrue(all(case.brief.sha256 and case.deliveries and case.outcomes for case in cases))
            self.assertTrue(all(report.source.path == "outcome_reports.sqlite" for case in cases for report in case.outcomes))
            with self.assertRaises(sqlite3.OperationalError):
                reader._connection("case_scopes").execute("DELETE FROM case_scopes")

    def test_all_scored_cases_load_and_real_future_limits_stay_inactive(self):
        requests = read_requests()
        self.assertEqual(len(requests), 500)
        future_terms = 0
        with DatasetReader() as reader:
            for request in requests:
                case = reader.load_case(request)
                self.assertEqual(case.request.case_id, request.case_id)
                for limit in case.ad_limits:
                    if limit.reported_on <= request.as_of < limit.effective_on:
                        future_terms += 1
                        self.assertEqual(visible_as_of(limit, request.as_of).reason, "effective_on after as_of")
        self.assertGreater(future_terms, 0)


class SnapshotTests(SyntheticEvidence):
    def test_signed_numeric_count_beats_newer_incompatible_dashboard(self):
        signed = self.outcome("signed", 23, date(2026, 6, 4), "verified distinct customer")
        dashboard = self.outcome("dashboard", 27, date(2026, 6, 5), "rolling raw submissions")
        judgment = DefinitionJudgment(self.brief.sha256, dashboard.measurement_definition,
                                      "incompatible", "raw-dashboard", 0, "includes duplicates")
        selected = self.select(self.evidence(outcomes=(signed, dashboard)),
                               judgments=self.judgments(signed.measurement_definition) + (judgment,))
        self.assertEqual(selected.primary.report.report_id, "signed")
        self.assertEqual(selected.primary.report.count, 23)
        self.assertIn("incompatible definition", " ".join(d.reason for d in selected.primary.decisions))

    def test_unjudged_and_equal_authority_series_do_not_silently_resolve(self):
        one = self.outcome("one", 4, definition="qualifying series A")
        two = self.outcome("two", 5, definition="qualifying series B")
        evidence = self.evidence(outcomes=(one, two))
        selection = self.select(evidence, judgments=()).primary
        self.assertEqual(selection.state, "needs_review")
        selection = self.select(evidence, judgments=self.judgments(one.measurement_definition)).primary
        self.assertEqual(selection.state, "needs_review")
        selection = self.select(evidence, judgments=self.judgments(one.measurement_definition,
                                                                  two.measurement_definition)).primary
        self.assertEqual(selection.state, "ambiguous")
        selection = self.select(evidence, intent=SnapshotIntent(primary_series_key=one.measurement_definition),
                                judgments=self.judgments(one.measurement_definition,
                                                         two.measurement_definition)).primary
        self.assertEqual(selection.report.report_id, "one")

    def test_explicit_latest_pending_audit_replaces_prior_numeric_snapshot(self):
        old = self.secondary("old_numeric", 85, 98, date(2026, 6, 3))
        latest = self.secondary("new_pending", None, 98, date(2026, 6, 5))
        evidence = self.evidence(secondary=(old, latest))
        selected = self.select(evidence, intent=SnapshotIntent(latest_secondary_published=True))
        self.assertEqual(selected.secondary.report.report_id, "new_pending")
        self.assertIn("explicit latest", selected.secondary.reason)
        self.assertIn("superseded", " ".join(d.reason for d in selected.secondary.decisions))
        facts = compute_metrics(selected, self.request)
        self.assertEqual(facts.secondary_status, "pending")
        self.assertIsNone(facts.secondary_pct)
        self.assertIsNone(facts.secondary_meets_limit)
        self.assertFalse(facts.secondary_funding_gate)
        self.assertEqual(self.select(evidence).secondary.report.report_id, "new_pending")

    def test_different_secondary_windows_need_instructed_window(self):
        evidence = self.evidence(secondary=(self.secondary(window=3), self.secondary("seven_day", window=7)))
        self.assertEqual(self.select(evidence).secondary.state, "ambiguous")
        selected = self.select(evidence, SnapshotIntent(secondary_window_days=7))
        self.assertEqual(selected.secondary.report.report_id, "seven_day")


class MetricTests(SyntheticEvidence):
    def test_zero_is_confirmed_but_null_is_pending(self):
        selected = self.select(self.evidence(outcomes=(self.outcome(count=0),),
                                             secondary=(self.secondary(numerator=0),)))
        facts = compute_metrics(selected, self.request)
        self.assertEqual(facts.qualifying_count, 0)
        self.assertEqual(facts.qualifying_status, "confirmed")
        self.assertEqual(facts.primary_status, "unavailable")  # 100 / 0 is undefined.
        self.assertIsNone(facts.cost_per_outcome_usd)
        self.assertEqual(facts.secondary_pct, Fraction(0))
        self.assertEqual(facts.secondary_status, "confirmed")
        self.assertTrue(facts.secondary_funding_gate)
        pending = compute_metrics(self.select(self.evidence(outcomes=(self.outcome(count=None),),
                                                               secondary=(self.secondary(numerator=None),))), self.request)
        self.assertEqual(pending.qualifying_status, "pending")
        self.assertEqual(pending.secondary_status, "pending")
        self.assertIsNone(pending.secondary_meets_limit)
        self.assertFalse(pending.secondary_funding_gate)

    def test_zero_denominators_and_exact_boundary(self):
        zero = compute_metrics(self.select(self.evidence(secondary=(self.secondary(denominator=0),))), self.request)
        self.assertEqual(zero.secondary_status, "unavailable")
        self.assertIsNone(zero.secondary_pct)
        self.assertFalse(zero.secondary_funding_gate)
        selected = self.select()
        equal = compute_metrics(selected, self.request)
        self.assertEqual(equal.secondary_pct, Fraction(25, 2))
        self.assertTrue(equal.secondary_meets_limit)
        self.assertTrue(equal.secondary_funding_gate)
        below = compute_metrics(selected, replace(self.request, secondary_limit_pct=Decimal("12.499")))
        self.assertFalse(below.secondary_meets_limit)
        at_least = compute_metrics(selected, replace(self.request, secondary_operator=">=", secondary_limit_pct=Decimal("12.5")))
        self.assertTrue(at_least.secondary_meets_limit)
        strict = compute_metrics(selected, replace(self.request, secondary_operator="<"))
        self.assertFalse(strict.secondary_meets_limit)

    def test_exact_primary_and_explicit_half_even_display(self):
        selected = self.select(self.evidence(outcomes=(self.outcome(count=8),)))
        facts = compute_metrics(selected, self.request)
        self.assertEqual(facts.cost_per_outcome_usd, Fraction(25, 2))
        self.assertEqual(facts.qualifying_yield_per_usd, Fraction(2, 25))
        self.assertEqual(display_half_even(Fraction(1, 8), 2), Decimal("0.12"))
        self.assertEqual(display_half_even(Fraction(3, 8), 2), Decimal("0.38"))
        self.assertEqual(display_half_even(Fraction(-1, 8), 2), Decimal("-0.12"))
        self.assertEqual(display_half_even(Fraction(79, 8), 2), Decimal("9.88"))
        self.assertEqual(display_half_even(Fraction(25, 2), 0), Decimal("12"))
        net_request = replace(self.request, objective="net_value", outcome_value_usd=Decimal("26"))
        net = compute_metrics(selected, net_request)
        self.assertEqual(net.net_contribution_usd, Fraction(108))
        count_request = replace(self.request, objective="max_confirmed_outcomes")
        self.assertEqual(compute_metrics(selected, count_request).primary_value, Fraction(8))
        conflicting = compute_metrics(selected, net_request, MetricIntent(contribution_per_outcome_usd=Decimal("30")))
        self.assertEqual(conflicting.review_state, "needs_review")
        self.assertEqual(conflicting.primary_status, "unavailable")
        self.assertIsNone(conflicting.net_contribution_usd)
        self.assertIsNone(conflicting.primary_value)
        self.assertFalse(conflicting.secondary_funding_gate)
        self.assertIn("populated request", conflicting.review_reason)
        matching = compute_metrics(selected, net_request, MetricIntent(contribution_per_outcome_usd=Decimal("26")))
        self.assertEqual(matching.net_contribution_usd, Fraction(108))
        unpopulated = compute_metrics(selected, replace(net_request, outcome_value_usd=None),
                                      MetricIntent(contribution_per_outcome_usd=Decimal("30")))
        self.assertEqual(unpopulated.net_contribution_usd, Fraction(140))
        incentive_conflict = compute_metrics(selected, replace(net_request, incentive_cost_usd=Decimal("2")),
                                             MetricIntent(incentive_per_outcome_usd=Decimal("3")))
        self.assertEqual(incentive_conflict.review_state, "needs_review")
        self.assertEqual(incentive_conflict.primary_status, "unavailable")

    def test_unresolved_review_keeps_output_contract_metric_statuses(self):
        selected = self.select()
        request = replace(self.request, objective="net_value", outcome_value_usd=Decimal("26"))
        facts = compute_metrics(selected, request, MetricIntent(contribution_per_outcome_usd=Decimal("30")))
        self.assertEqual(facts.review_state, "needs_review")
        self.assertIsNotNone(facts.review_reason)
        self.assertIsNone(facts.primary_value)
        self.assertEqual(facts.primary_status, "unavailable")
        self.assertIn(facts.primary_status, METRIC_STATUSES)
        self.assertIn(facts.secondary_status, METRIC_STATUSES)
        self.assertFalse(facts.secondary_funding_gate)
        self.assertNotIn("needs_review", (facts.qualifying_status, facts.primary_status, facts.secondary_status))

    def test_decimal_context_cannot_change_half_even_display_or_spend_sum(self):
        amounts = (Decimal("123456789.125"), Decimal("0.005"), Decimal("-0.010"))
        for rounding in (ROUND_UP, ROUND_DOWN):
            with self.subTest(rounding=rounding), localcontext() as context:
                context.prec = 2
                context.rounding = rounding
                self.assertEqual(display_half_even(Fraction(1, 8), 2), Decimal("0.12"))
                self.assertEqual(display_half_even(Fraction(3, 8), 2), Decimal("0.38"))
                self.assertEqual(display_half_even(Fraction(79, 8), 2), Decimal("9.88"))
                self.assertEqual(sum_decimal_exact(amounts), Decimal("123456789.120"))

    def test_compatible_pool_and_overlapping_or_mismatched_histories(self):
        second_delivery = replace(self.delivery, delivery_id="delivery_b", delivery_date=date(2026, 6, 4),
                                  spend_usd=Decimal("50"), source=Source("delivery_report.sqlite", "delivery_report", "delivery_b"))
        evidence = self.evidence(deliveries=(self.delivery, second_delivery),
                                 outcomes=(self.outcome(), self.outcome("outcome_b", 4, delivery_id="delivery_b")),
                                 secondary=(self.secondary(), self.secondary("secondary_b", 0, 4, delivery_id="delivery_b")))
        selected = select_snapshots(evidence, SnapshotIntent(), self.judgments("verified distinct customer")).deliveries
        missing = pool_metrics(selected, self.request, evidence)
        self.assertEqual(missing.status, "needs_review")
        self.assertEqual(len(missing.delivery_facts), 2)
        self.assertIsNone(missing.pooled)
        self.assertIn("missing", missing.review_reason)
        invented = pool_metrics(selected, self.request, evidence,
                                PoolAuthority(True, "claimed disjoint", ("assignment-a", "assignment-b")))
        self.assertEqual(invented.status, "needs_review")
        self.assertIn("absent from case evidence", invented.review_reason)
        self.assertIsNone(invented.pooled)
        authority = PoolAuthority(True, "claimed disjoint", ("delivery_a", "delivery_b"))
        unsupported = pool_metrics(selected, self.request, evidence, authority)
        self.assertEqual(unsupported.status, "needs_review")
        self.assertIn("machine-verifiable", unsupported.review_reason)
        self.assertEqual(tuple(f.qualifying_count for f in unsupported.delivery_facts), (8, 4))
        denied = pool_metrics(selected, self.request, evidence,
                              PoolAuthority(False, "overlapping assigned cohorts", ("delivery_a",)))
        self.assertIn("missing", denied.review_reason)
        different = replace(selected[1], primary=replace(selected[1].primary, series_key="other-cohort"))
        self.assertIn("series differ", pool_metrics((selected[0], different), self.request,
                                                  evidence, authority).review_reason)


class RealSampleMetricTests(unittest.TestCase):
    def test_all_worked_delivery_metrics_match_with_injected_compatibility(self):
        requests = read_requests(DATASET / "sample_marketing_requests.csv")
        with (DATASET / "sample_output.csv").open(encoding="utf-8", newline="") as stream:
            expected = {row["case_id"]: json.loads(row["decision_metrics_json"]) for row in csv.DictReader(stream)}
        checked = 0
        with DatasetReader() as reader:
            for request in requests:
                evidence = reader.load_case(request)
                definitions = {row.measurement_definition for row in evidence.outcomes
                               if row.event == request.success_event and row.stage == "outcome"}
                judgments = tuple(DefinitionJudgment(evidence.brief.sha256, definition, "matching",
                                                     repr(definition), 0, "sample-fixture qualifying cohort")
                                  for definition in definitions)
                selected = select_snapshots(evidence, SnapshotIntent(), judgments).deliveries
                by_placement = {(item.delivery.scope_id, item.delivery.ad_id): item for item in selected}
                for item in expected[request.case_id]:
                    key = (item["scope"]["scope_id"], item["ad_variant_id"])
                    self.assertIn(key, by_placement, request.case_id)
                    facts = compute_metrics(by_placement[key], request)
                    primary = item["primary"]
                    secondary = item["secondary"]
                    self.assertEqual(facts.primary_status, primary["status"], (request.case_id, key))
                    self.assertEqual(facts.secondary_status, secondary["status"], (request.case_id, key))
                    self.assertEqual(facts.secondary_meets_limit, secondary["meets_limit"], (request.case_id, key))
                    self.assertEqual(display_half_even(facts.primary_value),
                                     Decimal(str(primary["value"])) if primary["value"] is not None else None,
                                     (request.case_id, key))
                    self.assertEqual(display_half_even(facts.secondary_pct),
                                     Decimal(str(secondary["value"])) if secondary["value"] is not None else None,
                                     (request.case_id, key))
                    checked += 1
        self.assertEqual(checked, sum(len(rows) for rows in expected.values()))

    def test_real_citations_do_not_claim_unproved_non_overlap(self):
        requests = {request.case_id: request for request in read_requests(DATASET / "sample_marketing_requests.csv")}
        with DatasetReader() as reader:
            scope_id = reader._rows("delivery_report", "SELECT scope_id FROM delivery_report WHERE delivery_id=?",
                                    ("delivery_86",))[0]["scope_id"]
            case_id = reader._rows("case_scopes", "SELECT case_id FROM case_scopes WHERE scope_id=?",
                                   (scope_id,))[0]["case_id"]
            request = requests[case_id]
            evidence = reader.load_case(request)
            judgments = tuple(DefinitionJudgment(evidence.brief.sha256, definition, "matching",
                                                 repr(definition), 0, "injected sample interpretation")
                              for definition in {row.measurement_definition for row in evidence.outcomes
                                                 if row.event == request.success_event and row.stage == "outcome"})
            selected = select_snapshots(evidence, SnapshotIntent(), judgments).deliveries
            pair = tuple(item for item in selected if item.delivery.delivery_id in ("delivery_86", "delivery_94"))
            result = pool_metrics(pair, request, evidence,
                                  PoolAuthority(True, "different countries", ("delivery_86", "delivery_94"), True))
            self.assertEqual(result.status, "needs_review")
            self.assertIsNone(result.pooled)
            self.assertEqual(tuple(f.qualifying_count for f in result.delivery_facts), (18, 19))
            self.assertIn("machine-verifiable", result.review_reason)


class EnvironmentArchiveTests(unittest.TestCase):
    def test_local_env_is_ignored_without_reading_its_contents(self):
        self.assertTrue((REPO_ROOT / ".env").is_file())
        result = subprocess.run(("git", "check-ignore", "-q", ".env"), cwd=REPO_ROOT,
                                check=False, capture_output=True)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(check_archives(REPO_ROOT), [])

    def test_archive_gate_rejects_nested_env(self):
        def archive(members):
            stream = BytesIO()
            with ZipFile(stream, "w") as output:
                for name, content in members.items():
                    output.writestr(name, content)
            return stream.getvalue()
        clean = archive({"code/main.py": "pass"})
        nested = archive({"private/.env": "secret-placeholder"})
        self.assertEqual(env_entries(clean, "code.zip"), [])
        self.assertEqual(env_entries(archive({"agent-trace.zip": nested}), "chat_transcript.zip"),
                         ["chat_transcript.zip:agent-trace.zip:private/.env"])


class RealScoredSnapshotTests(unittest.TestCase):
    """Pin the release's conflicting and pending histories without case-ID switches."""

    @staticmethod
    def _request_for_delivery(reader, delivery_id, requests):
        scope_id = reader._rows("delivery_report", "SELECT scope_id FROM delivery_report WHERE delivery_id=?",
                                (delivery_id,))[0]["scope_id"]
        case_id = reader._rows("case_scopes", "SELECT case_id FROM case_scopes WHERE scope_id=?",
                               (scope_id,))[0]["case_id"]
        return requests[case_id]

    def test_real_signed_reconciliation_precedes_newer_incompatible_export(self):
        requests = {request.case_id: request for request in read_requests()}
        with DatasetReader() as reader:
            for delivery_id, expected_id in (("delivery_923", "outcome-report_1879"),
                                             ("delivery_1061", "outcome-report_2200")):
                with self.subTest(delivery_id=delivery_id):
                    request = self._request_for_delivery(reader, delivery_id, requests)
                    evidence = reader.load_case(request)
                    rows = [row for row in evidence.outcomes if row.delivery_id == delivery_id
                            and row.event == request.success_event and row.stage == "outcome"]
                    definitions = {row.measurement_definition for row in rows}
                    judgments = tuple(DefinitionJudgment(
                        evidence.brief.sha256, definition,
                        "incompatible" if any(row.measurement_definition == definition and
                                              row.report_id.startswith("outcome-report_521") for row in rows)
                        else "matching",
                        "dashboard" if any(row.measurement_definition == definition and
                                           row.report_id.startswith("outcome-report_521") for row in rows)
                        else "signed-cohort",
                        0, "injected brief and cohort review")
                        for definition in definitions)
                    selected = select_snapshots(evidence, SnapshotIntent(), judgments).deliveries
                    target = next(item for item in selected if item.delivery.delivery_id == delivery_id)
                    self.assertEqual(target.primary.report.report_id, expected_id)
                    self.assertTrue(any("incompatible definition" in d.reason for d in target.primary.decisions))

    def test_real_latest_pending_audit_defers_its_funding_gate(self):
        requests = {request.case_id: request for request in read_requests()}
        with DatasetReader() as reader:
            request = self._request_for_delivery(reader, "delivery_947", requests)
            evidence = reader.load_case(request)
            judgments = tuple(DefinitionJudgment(evidence.brief.sha256, definition, "matching",
                                                 repr(definition), 0, "injected brief review")
                              for definition in {row.measurement_definition for row in evidence.outcomes
                                                 if row.event == request.success_event and row.stage == "outcome"})
            selected = select_snapshots(evidence, SnapshotIntent(latest_secondary_published=True), judgments).deliveries
            target = next(item for item in selected if item.delivery.delivery_id == "delivery_947")
            self.assertEqual(target.secondary.report.report_id, "secondary-report_2517")
            self.assertEqual(target.secondary.report.numerator, None)
            facts = compute_metrics(target, request)
            self.assertEqual(facts.secondary_status, "pending")
            self.assertFalse(facts.secondary_funding_gate)
