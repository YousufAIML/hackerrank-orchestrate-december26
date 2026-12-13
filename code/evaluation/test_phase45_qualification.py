"""Release-backed qualification regressions; no sample answers enter planning."""
import json
import sys
import unittest
import tempfile
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent import AgentCase, inspect_requested_advice
from booking import BookingContract, indivisible_authorized
from data import DATASET, DatasetReader, read_requests, current_ad_limits
from evidence import DefinitionJudgment
from interpretation import validate_intent
from main import plan_case
from model import ModelCallError
from planning import MaterialGateJudgment, PlanningIntent
from planning import Allocation
from creative import CreativeObservation, CreativeReview, prepare_creative, validate_creative
from creative_requests import creative_requested
from comparisons import comparison_facts
from evidence import SnapshotIntent, select_snapshots
from metrics import MetricIntent
from reporting import csv_record, row_from_case, write_trace
from scenarios import partial_audit_scenario, requested_scenarios, video_segment_contrast
from source_rules import Target, TextAuthority
from test_feasibility import proposed_test


class ReleaseQualificationTests(unittest.TestCase):
    def request(self, phrase):
        return next(r for r in read_requests(DATASET / "sample_marketing_requests.csv")
                    if phrase in r.question)

    def evidence_plan(self, request, reader, blocked=()):
        evidence = reader.load_case(request)
        definitions = {r.measurement_definition for r in evidence.outcomes
                       if r.event == request.success_event and r.stage == "outcome"}
        judgments = tuple(DefinitionJudgment(evidence.brief.sha256, definition, "matching",
            "release qualifying outcome", 1, "hand-authored release qualification",
            inherit_brief=definition is None) for definition in definitions)
        planning = PlanningIntent(blocked_placements=blocked,
            material_gate=MaterialGateJudgment("clear", "No case-wide hold", (request.case_id,)),
            booking=BookingContract("divisible", TextAuthority(request.case_id, request.question),
                                    target=Target("case")))
        plan = plan_case(request, reader, definition_judgments=judgments, planning_intent=planning)
        return evidence, plan, judgments

    def test_slot_and_cap_language_do_not_authorize_whole_blocks(self):
        slot = self.request("Chicago holiday pickup slot")
        capped = self.request("Northeast Copilot rollout fully booked")
        self.assertFalse(indivisible_authorized(slot.question))
        self.assertFalse(indivisible_authorized(capped.question))
        self.assertTrue(indivisible_authorized(next(r for r in read_requests()
            if "No partial blocks" in r.question).question))
        self.assertTrue(indivisible_authorized(next(r for r in read_requests()
            if "full-budget alternatives" in r.question).question))
        with DatasetReader() as reader:
            draft = json.loads((Path(__file__).parent / "fixtures/qualification_case_03.json").read_bytes())
            parsed = validate_intent(draft, reader.load_case(slot))
            self.assertEqual(parsed.planning.booking.mode, "divisible")
            self.assertIn("booking-mode uncertainty resolved", parsed.validation_issues[0])
            for fixture in ("qualification_case_637_uncertain.json",
                            "qualification_case_637_projection_hold.json"):
                draft = json.loads((Path(__file__).parent / "fixtures" / fixture).read_bytes())
                with self.assertRaisesRegex(ModelCallError, "unauthorized historical projection"):
                    validate_intent(draft, reader.load_case(capped))
            invented_block = json.loads((Path(__file__).parent / "fixtures/qualification_case_637.json")
                                        .read_bytes())
            with self.assertRaisesRegex(ModelCallError, "whole-block source authority"):
                validate_intent(invented_block, reader.load_case(capped))

    def test_chicago_booking_uses_qualifying_units_and_exact_late_tolerance(self):
        request = self.request("Chicago holiday pickup slot")
        with DatasetReader() as reader:
            evidence, plan, judgments = self.evidence_plan(request, reader)
        self.assertEqual([a.amount_usd for a in plan.allocations], [73])
        self.assertEqual(plan.unallocated_budget_usd, 112)
        funded = plan.allocations[0].placement
        fact = next(c.facts[0] for c in plan.candidates if c.placement == funded)
        self.assertEqual((fact.qualifying_count, fact.secondary_numerator,
                          fact.secondary_denominator), (15, 1, 24))
        row = row_from_case(evidence, AgentCase(plan, judgments, (), (), "Sourced decision.", (), ()))
        self.assertIn("at most 1", row["rationale"])
        self.assertIn("cohort of 24", row["rationale"])
        self.assertIn("6%", row["rationale"])

    def test_london_cap_refill_and_independent_booking_survive_local_block(self):
        request = self.request("retailer will take part")
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
            draft = json.loads((Path(__file__).parent / "fixtures/qualification_case_16.json")
                               .read_bytes())
            with self.assertRaisesRegex(ModelCallError, "case-wide material hold lacks"):
                validate_intent(draft, evidence)
            _, plan, _ = self.evidence_plan(request, reader)
            self.assertEqual([a.amount_usd for a in plan.allocations], [30, 89, 45])
            self.assertEqual(plan.unallocated_budget_usd, 36)
            first = plan.allocations[0].placement
            _, local, _ = self.evidence_plan(request, reader, blocked=(first,))
        self.assertTrue(local.allocations)
        self.assertNotIn(first, {a.placement for a in local.allocations})
        self.assertTrue(any(a.placement[0] != first[0] for a in local.allocations))
        row = row_from_case(evidence, AgentCase(plan, (), (), (), "Sourced decision.", (), ()))
        metrics = json.loads(row["decision_metrics_json"])
        eligible = {scope.scope_id for scope in evidence.scopes if scope.eligible}
        self.assertTrue(metrics)
        self.assertEqual({item["scope"]["scope_id"] for item in metrics}, eligible)
        self.assertTrue({a.placement for a in plan.allocations} <=
                        {(item["scope"]["scope_id"], item["ad_variant_id"]) for item in metrics})
        refs = {item["source_id"] for item in json.loads(row["evidence_refs_json"])}
        self.assertIn(request.case_id, refs)
        self.assertTrue(eligible <= refs)
        active_ad_limit_ids = {limit.limit_id for _, limits in current_ad_limits(evidence)
                               for limit in limits if (limit.scope_id, limit.ad_id)
                               in {a.placement for a in plan.allocations}}
        self.assertTrue(active_ad_limit_ids <= refs)

    def test_rollout_cap_and_test_affordability_do_not_need_projection(self):
        request = self.request("Northeast Copilot rollout fully booked")
        self.assertTrue(creative_requested(request.question))
        with DatasetReader() as reader:
            evidence, plan, judgments = self.evidence_plan(request, reader)
        self.assertEqual([a.amount_usd for a in plan.allocations], [120])
        self.assertEqual(plan.unallocated_budget_usd, 30)
        self.assertFalse(plan.option_metrics)
        ad = next(a for a in evidence.ads if a.ad_id == plan.allocations[0].placement[1])
        proposal = proposed_test(request, plan.unallocated_budget_usd, ad, evidence)
        self.assertEqual(proposal["estimated_cost_usd"], 50)
        self.assertEqual(proposal["available_for_test_usd"], 30)
        self.assertFalse(proposal["fits_budget"])
        row = row_from_case(evidence, AgentCase(plan, judgments, (), (), "Sourced decision.", (), ()))
        self.assertIn("USD 15", row["rationale"])
        self.assertIn("USD 10", row["rationale"])

    def test_pending_fixed_cohort_scenario_is_calculated_without_funding_exception(self):
        request = next(r for r in read_requests() if "98 have been adjudicated" in r.question)
        with DatasetReader() as reader:
            evidence, plan, judgments = self.evidence_plan(request, reader)
        scenario = partial_audit_scenario(evidence, plan)
        self.assertIsNotNone(scenario)
        self.assertEqual((scenario.cohort, scenario.adjudicated, scenario.unresolved,
                          scenario.observed_failures, scenario.best_pct,
                          scenario.worst_pct, scenario.additional_tolerable),
                         (100, 98, 2, 0, 0, 2, 2))
        self.assertFalse(any(a.placement[1] == "ad_191" for a in plan.allocations))
        row = row_from_case(evidence, AgentCase(plan, judgments, (), (), "Sourced decision.", (), ()))
        self.assertIn("best-case 0.00%", row["rationale"])
        self.assertIn("worst-case 2.00%", row["rationale"])
        self.assertIn("confirmed final audit", row["rationale"])

    def test_confounded_still_comparison_gets_equal_spend_facts_and_isolating_test(self):
        request = self.request("single-cup framing")
        with DatasetReader() as reader:
            evidence, plan, judgments = self.evidence_plan(request, reader)
        selected = select_snapshots(evidence, SnapshotIntent(), judgments)
        comparisons = comparison_facts(evidence, selected, MetricIntent())
        self.assertEqual(len(comparisons), 1)
        reports = {report.report_id: report for report in evidence.outcomes}
        deliveries = {delivery.delivery_id: delivery for delivery in evidence.deliveries}
        self.assertEqual({reports[a.outcome_source_ids[0]].count for a in comparisons[0].arms}, {12, 18})
        self.assertEqual({deliveries[a.delivery_id].spend_usd for a in comparisons[0].arms}, {36})
        ad = next(a for a in evidence.ads if a.ad_id == plan.allocations[0].placement[1])
        proposal = proposed_test(request, plan.unallocated_budget_usd, ad, evidence)
        self.assertEqual(proposal["varied"], ["cup count in still"])
        self.assertIn("featured flavor", proposal["held_fixed"])
        row = row_from_case(evidence, AgentCase(plan, judgments, (), comparisons,
                                                "Sourced decision.", (), ()))
        analyzed = next(item for item in json.loads(row["comparisons_json"])
                        if item["status"] == "analyzed")
        self.assertIn("confirmed outcomes 18", analyzed["finding"])
        self.assertIn("confirmed outcomes 12", analyzed["finding"])
        self.assertIn("50.00%", analyzed["finding"])

    def test_requested_peer_advice_inspects_all_peer_assets_without_funding_them(self):
        request = self.request("Read the actual peer creative")
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
        client = next(ad for ad in evidence.ads if ad.ad_source == "campaign"
                      and any(d.ad_id == ad.ad_id for d in evidence.deliveries))
        plan = SimpleNamespace(allocations=(Allocation((evidence.deliveries[0].scope_id,
                                                        client.ad_id), Decimal(50)),))
        class Inspector:
            def __init__(self):
                self.seen = []

            def inspect(self, evidence, ad, gateway, *, check=None):
                self.seen.append((ad.ad_id, check))
                observation = CreativeObservation(ad.ad_id, ad.ad_id, "inspected copy",
                                                  (ad.ad_copy or "")[:12] or None, None, None)
                return CreativeReview(ad.ad_id, "uncertain", "observational only",
                                      (observation,), None)
        inspector = Inspector()
        reviews, issues = inspect_requested_advice(evidence, plan, [], inspector, None)
        expected = {client.ad_id} | {ad.ad_id for ad in evidence.ads if ad.ad_source == "peer"}
        self.assertEqual({review.ad_id for review in reviews}, expected)
        self.assertEqual({ad_id for ad_id, check in inspector.seen if check is None}, expected)
        self.assertFalse(issues)
        self.assertEqual(len(plan.allocations), 1)

    def test_existing_inspected_future_edit_needs_no_second_asset(self):
        request = self.request("Seattle has already assigned the Starbucks spend")
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
        ad = next(ad for ad in evidence.ads if ad.ad_source == "campaign")
        observation = CreativeObservation(ad.ad_id, "video-segment_443", "inspected opening",
                                          None, "frame-at-opening", None)
        existing = CreativeReview(ad.ad_id, "clear", "future edit only", (observation,), None)
        reviews, issues = inspect_requested_advice(evidence, SimpleNamespace(allocations=()),
                                                   [existing], None, None)
        self.assertEqual(reviews, (existing,))
        self.assertFalse(issues)

    def test_inspected_opening_and_selector_use_distinct_playback_denominators(self):
        request = self.request("Seattle has already assigned the Starbucks spend")
        with DatasetReader() as reader:
            evidence, plan, judgments = self.evidence_plan(request, reader)
        opening = min(evidence.video_segments, key=lambda row: row.segment_start_ms)
        selector = next(row for row in evidence.video_segments if row.segment_start_ms == 4000)
        ad_id = next(delivery.ad_id for delivery in evidence.deliveries
                     if delivery.delivery_id == opening.delivery_id)
        observations = (
            CreativeObservation(ad_id, opening.segment_report_id, "inspected opening", None,
                                "opening-frame", None),
            CreativeObservation(ad_id, selector.segment_report_id, "pickup-time selector visible", None,
                                "selector-frame", None))
        review = CreativeReview(ad_id, "clear", "sampled frames", observations, None)
        contrast = video_segment_contrast(evidence, (review,))
        self.assertEqual((contrast.opening_clicks, contrast.opening_playbacks,
                          contrast.later_clicks, contrast.later_playbacks), (7, 980, 29, 549))
        row = row_from_case(evidence, AgentCase(plan, judgments, (review,), (),
                                                "Sourced decision.", (), ()))
        self.assertIn("0.71 per 100", row["rationale"])
        self.assertIn("5.28 per 100", row["rationale"])
        self.assertIn("29/549", row["creative_recommendations_json"])

    def test_proposed_opening_timestamp_uses_inspected_video_not_text_control(self):
        request = self.request("Boston's cheaper Starbucks video")
        with DatasetReader() as reader:
            evidence, plan, judgments = self.evidence_plan(request, reader)
        segment = min(evidence.video_segments, key=lambda item: item.segment_start_ms)
        ad_id = next(delivery.ad_id for delivery in evidence.deliveries
                     if delivery.delivery_id == segment.delivery_id)
        observation = CreativeObservation(ad_id, segment.segment_report_id,
                                          "inspected opening", None, "opening-frame", 1500)
        review = CreativeReview(ad_id, "clear", "sampled frame", (observation,), None)
        row = row_from_case(evidence, AgentCase(plan, judgments, (review,), (),
                                                "Sourced decision.", (), ()))
        proposal = next(item for item in json.loads(row["comparisons_json"])
                        if item["status"] == "proposed")
        self.assertEqual(proposal["base_ad_id"], ad_id)
        self.assertEqual(proposal["timing_source_id"], segment.segment_report_id)
        self.assertIn("Approximately 1.50s", proposal["timing_note"])
        self.assertIn("nominal frame index", proposal["timing_note"])

    def test_trace_separates_source_holds_from_model_errors(self):
        request = self.request("Chicago holiday pickup slot")
        with DatasetReader() as reader:
            evidence, plan, judgments = self.evidence_plan(request, reader)
        hold = "creative requirement remains uncertain on supplied frames"
        error = "rationale unresolved: validated cache miss"
        case = AgentCase(plan, judgments, (), (), "Sourced decision.",
                         (hold, error), (), model_errors=(error,))
        record = csv_record(row_from_case(evidence, case))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.json"
            write_trace(path, evidence, case, 1, record)
            trace = json.loads(path.read_bytes())
        self.assertIn(hold, trace["business_holds"])
        self.assertNotIn(hold, trace["model_errors"])
        self.assertEqual(trace["model_errors"], [error])

    def test_requested_arithmetic_uses_release_operands_without_case_switches(self):
        examples = (
            ("claims per $100", ("28.57", "41.51")),
            ("one cost-per-download figure", ("37 confirmed downloads", "USD 105", "2.84")),
            ("combined historical household count", ("26 confirmed outcomes", "2 secondary failures among 28")),
            ("finance released another dollar", ("USD 3.0 more",)),
            ("net contribution per dollar", ("5.39", "4.70")),
            ("unfinished substitution review", ("2026-07-08",)),
            ("observed order starts", ("20 of 37", "18 of 52")),
            ("percentage-point cushion", ("4.12", "4.44")),
            ("one of the currently verified projects", ("92.00%",)),
            ("Florida stock note", ("USD 105",)),
            ("one credited order were reversed", ("USD 42.00",)),
            ("second substitution inside", ("9.52%",)),
            ("small amount of new money", ("USD 7.0 more",)),
            ("room remains above the experiment", ("USD 10",)),
        )
        for phrase, expected in examples:
            with self.subTest(phrase=phrase):
                request = self.request(phrase)
                with DatasetReader() as reader:
                    evidence, plan, _ = self.evidence_plan(request, reader)
                ad = next((ad for ad in evidence.ads if ad.ad_id in
                           {allocation.placement[1] for allocation in plan.allocations}), None)
                proposal = proposed_test(request, plan.unallocated_budget_usd, ad, evidence)
                statements = requested_scenarios(evidence, plan, proposal)
                rendered = " ".join(statement.text for statement in statements)
                for value in expected:
                    self.assertIn(value, rendered)
                self.assertTrue(all(source_id for statement in statements
                                    for source_id in statement.source_ids))

    def test_repeated_video_frame_accepts_its_exact_segment_citation(self):
        request = self.request("testable sentence")
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
        ad = next(ad for ad in evidence.ads if ad.ad_source == "campaign" and
                  ad.media_path and ad.media_path.lower().endswith(".mp4"))
        frames, _ = prepare_creative(evidence, ad, DATASET)
        pair = next((a, b) for a in frames for b in frames
                    if a.frame_id == b.frame_id and a.source_id != b.source_id)
        first = pair[0]
        response = {"clearance": "uncertain", "reason": "sampled frame only",
            "observations": [{"ad_id": ad.ad_id, "source_id": first.source_id,
                "frame_id": first.frame_id, "quote": None,
                "description": "The supplied frame was inspected."}]}
        review = validate_creative(response, ad, frames)
        self.assertEqual(review.observations[0].source_id, first.source_id)
        response["observations"][0]["source_id"] = "invented-segment"
        with self.assertRaisesRegex(ModelCallError, "frame citation is unsupported"):
            validate_creative(response, ad, frames)


if __name__ == "__main__":
    unittest.main()
