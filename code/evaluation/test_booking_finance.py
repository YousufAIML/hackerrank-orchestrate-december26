"""Hand-authored runtime contracts on release records; no model or sample answers."""
import copy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal, localcontext, ROUND_UP
from fractions import Fraction
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent import definition_payload
from data import DATASET, DatasetReader, current_ad_limits, read_requests
from evidence import DefinitionJudgment, SnapshotIntent, select_snapshots
from interpretation import validate_intent
from main import plan_case
from metrics import compute_metrics
from model import ModelCallError
from test_phase4 import valid_intent


class BookingFinanceTests(unittest.TestCase):
    def fixture(self, phrase, paraphrase=False):
        request = next(r for r in read_requests() if phrase in r.question)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
        if paraphrase:
            request = replace(request, question=(
                "Select only one entire reservation. Estimate whole outcomes using the earlier delivery's "
                "outcomes per dollar multiplied by the reservation price. Discard the fractional remainder."))
            evidence = replace(evidence, request=request)
        raw = valid_intent(evidence)
        rows = [r for _, revisions in current_ad_limits(evidence) for r in revisions]
        raw["booking"] = {"mode": "indivisible", "target": {"kind": "case", "scope_id": None,
            "ad_id": None, "mapping_ids": []}, "citation": {"source_id": request.case_id, "quote": request.question},
            "max_options": 1, "option_limit_ids": [r.limit_id for r in rows]}
        for row in rows:
            delivery = next(d for d in evidence.deliveries if (d.scope_id, d.ad_id) == (row.scope_id, row.ad_id))
            placement = {"scope_id": row.scope_id, "ad_id": row.ad_id, "mapping_ids": []}
            option_id = "option-" + row.ad_id
            raw["fixed_options"].append({"option_id": option_id, "placement": placement,
                "price_usd": str(row.max_spend_usd), "citation": {"source_id": row.limit_id, "quote": row.reason},
                "projection": {"kind": "historical_floor", "delivery_id": delivery.delivery_id,
                    "citation": {"source_id": request.case_id, "quote": request.question}}})
            amount = re.search(r"Contribution is \$([\d.]+)", row.reason or "")
            if amount:
                raw["monetary_terms"].append({"kind": "contribution", "value_usd": amount.group(1), "unit": "USD_per_outcome",
                    "placement": placement, "option_id": option_id,
                    "citation": {"source_id": row.limit_id, "quote": row.reason}})
        return evidence, raw

    def plan(self, evidence, raw):
        intent = validate_intent(raw, evidence)
        judgments = tuple(DefinitionJudgment(evidence.brief.sha256, definition, "matching", "offline cohort",
            1, "hand-authored cohort fixture") for definition in {r.measurement_definition for r in evidence.outcomes})
        class Reader:
            def load_case(self, request):
                return evidence
        return plan_case(evidence.request, Reader(), snapshot_intent=intent.snapshot,
            definition_judgments=judgments, metric_intent=intent.metric, planning_intent=intent.planning)

    def test_whole_blocks_projection_and_paraphrased_authorization(self):
        for paraphrase in (False, True):
            evidence, raw = self.fixture("Samsung can take one California Fold8 switcher booking", paraphrase)
            with localcontext() as context:
                context.prec = 3
                context.rounding = ROUND_UP
                plan = self.plan(evidence, raw)
            self.assertEqual(len(plan.allocations), 1)
            self.assertTrue(plan.option_metrics)
            self.assertTrue(all("projected_outcomes" not in option for option in raw["fixed_options"]))
            for metric in plan.option_metrics:
                ratio = Fraction(Decimal(metric["price_usd"])) * metric["confirmed_outcomes"] / Fraction(Decimal(metric["historical_spend_usd"]))
                self.assertEqual(metric["projected_outcomes"], ratio.numerator // ratio.denominator)
            allocation, = plan.allocations
            chosen = next(m for m in plan.option_metrics if m["option_id"] == allocation.option_id)
            self.assertEqual(allocation.amount_usd, Decimal(chosen["price_usd"]))
            self.assertEqual(allocation.amount_usd + plan.unallocated_budget_usd, evidence.request.budget_usd)
            self.assertTrue(all(d.remaining_usd >= 0 for d in plan.cap_debits))

    def test_option_finance_csv_authority_and_future_terms(self):
        evidence, raw = self.fixture("finance now cares about contribution from the whole pickup basket")
        plan = self.plan(evidence, raw)
        self.assertTrue(plan.allocations)
        self.assertEqual(len(plan.allocations), 1)
        self.assertEqual({m["contribution_per_outcome_usd"] for m in plan.option_metrics}, {"9.20", "6.30"})
        chosen = next(m for m in plan.option_metrics if m["option_id"] == plan.allocations[0].option_id)
        self.assertEqual(Fraction(chosen["projected_net_value_usd"]),
                         max(Fraction(m["projected_net_value_usd"]) for m in plan.option_metrics))
        for metric in plan.option_metrics:
            expected = metric["projected_outcomes"] * (Fraction(Decimal(metric["contribution_per_outcome_usd"])) -
                Fraction(evidence.request.incentive_cost_usd)) - Fraction(Decimal(metric["price_usd"]))
            self.assertEqual(Fraction(metric["projected_net_value_usd"]), expected)
        conflict = replace(evidence, request=replace(evidence.request, outcome_value_usd=Decimal("99")))
        self.assertFalse(self.plan(conflict, raw).allocations)
        incentive_raw = copy.deepcopy(raw)
        incentive_rows = tuple(replace(r, reason=r.reason + " Signed incentive is $0.25 per qualifying order.")
                               for r in evidence.ad_limits)
        incentive_evidence = replace(evidence, ad_limits=incentive_rows)
        for option in raw["fixed_options"]:
            row = next(r for r in incentive_rows if r.limit_id == option["citation"]["source_id"])
            incentive_raw["monetary_terms"].append({"kind": "incentive", "value_usd": "0.25",
                "unit": "USD_per_outcome", "placement": option["placement"], "option_id": option["option_id"],
                "citation": {"source_id": row.limit_id, "quote": row.reason}})
        self.assertFalse(self.plan(incentive_evidence, incentive_raw).allocations)
        later = evidence.request.as_of + timedelta(days=1)
        for date_field in ("effective_on", "reported_on"):
            future = replace(evidence, ad_limits=tuple(replace(r, **{date_field: later}) for r in evidence.ad_limits))
            with self.assertRaises(ModelCallError):
                validate_intent(raw, future)
        unsigned = replace(evidence, ad_limits=tuple(replace(r, reason=r.reason.replace("Signed", "Unsigned"))
                                                   for r in evidence.ad_limits))
        unsigned_raw = copy.deepcopy(raw)
        for option in unsigned_raw["fixed_options"]:
            option["citation"]["quote"] = option["citation"]["quote"].replace("Signed", "Unsigned")
        for term in unsigned_raw["monetary_terms"]:
            term["citation"]["quote"] = term["citation"]["quote"].replace("Signed", "Unsigned")
        self.assertFalse(self.plan(unsigned, unsigned_raw).allocations)
        # Old finance revisions remain stored but cannot override the current terms.
        older = tuple(replace(r, limit_id="old-" + r.limit_id, effective_on=r.effective_on - timedelta(days=1),
                              reason="Contribution is $999 per qualifying order.") for r in evidence.ad_limits)
        self.assertEqual(self.plan(replace(evidence, ad_limits=(*older, *evidence.ad_limits)), raw).allocations, plan.allocations)

    def test_empty_incomplete_exclusion_and_unrelated_projection(self):
        evidence, raw = self.fixture("Samsung can take one California Fold8 switcher booking", True)
        for options in ([], raw["fixed_options"][:1]):
            changed = copy.deepcopy(raw)
            changed["fixed_options"] = options
            try:
                plan = self.plan(evidence, changed)
            except ModelCallError:
                continue
            self.assertFalse(plan.allocations)
        raw["booking"]["max_options"] = 2
        raw["exclusive_groups"] = [{"option_ids": [o["option_id"] for o in raw["fixed_options"]],
                                   "citation": raw["booking"]["citation"]}]
        self.assertLessEqual(len(self.plan(evidence, raw).allocations), 1)
        changed = copy.deepcopy(raw)
        changed["fixed_options"][0]["projection"]["citation"]["quote"] = "Select only one entire reservation."
        with self.assertRaises(ModelCallError):
            validate_intent(changed, evidence)
        changed = copy.deepcopy(raw)
        changed["fixed_options"][0]["projected_outcomes"] = 999
        with self.assertRaisesRegex(ModelCallError, "must not supply"):
            validate_intent(changed, evidence)

    def test_pending_primary_or_secondary_blocks_only_that_option(self):
        evidence, raw = self.fixture("Samsung can take one California Fold8 switcher booking")
        first = raw["fixed_options"][0]["projection"]["delivery_id"]
        for primary in (True, False):
            changed = (replace(evidence, outcomes=tuple(replace(r, count=None) if r.delivery_id == first else r
                                                        for r in evidence.outcomes)) if primary else
                       replace(evidence, secondary=tuple(replace(r, numerator=None) if r.delivery_id == first else r
                                                        for r in evidence.secondary)))
            plan = self.plan(changed, raw)
            self.assertTrue(plan.allocations)
            self.assertTrue(all(first not in m["historical_delivery_ids"] for m in plan.option_metrics))
            self.assertTrue(all(a.option_id != raw["fixed_options"][0]["option_id"] for a in plan.allocations))

    def test_final_annotation_can_replace_generic_inherited_label(self):
        request = next(r for r in read_requests() if "Samsung can take one California Fold8 switcher booking" in r.question)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
        from evidence import Supersession
        final = next(r for r in evidence.outcomes if r.measurement_definition is not None and r.stage == "outcome")
        old = next(r for r in evidence.outcomes if r.delivery_id == final.delivery_id and r.measurement_definition is None
                   and r.stage == "outcome")
        judgments = (DefinitionJudgment(evidence.brief.sha256, None, "matching", "generic inheritance", 1,
                                       "fixture", inherit_brief=True),
                     DefinitionJudgment(evidence.brief.sha256, final.measurement_definition, "matching",
                         "explicit cohort", 2, "fixture", supersessions=(
                             Supersession(old.report_id, final.report_id, final.measurement_definition, "signed replacement"),)))
        selected = select_snapshots(evidence, SnapshotIntent(), judgments)
        self.assertEqual(next(s for s in selected.deliveries if s.delivery.delivery_id == final.delivery_id).primary.report,
                         final)

    def test_assignment_record_criteria_validate_without_promoting_saved_response(self):
        path = Path(__file__).parent / "fixtures/booking_finance/assignment_citation.json"
        import json
        raw = json.loads(path.read_bytes())
        original = copy.deepcopy(raw)
        source = raw["material_gate"]["citations"][0]["source_id"]
        request = next(r for r in read_requests() if r.case_id == source)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
        self.assertTrue(validate_intent(raw, evidence).creative_checks)
        self.assertEqual(raw, original)
        row = raw["record_mappings"][1]["criteria"][0]
        row["citation"]["quote"] = "invented_arm"
        with self.assertRaises(ModelCallError):
            validate_intent(raw, evidence)

    def test_ineligible_scope_does_not_change_definition_payload_or_meaning(self):
        requests = read_requests(DATASET / "sample_marketing_requests.csv")
        request = next(r for r in requests if "city name alone" in r.question)
        with DatasetReader() as reader:
            evidence = reader.load_case(request)
        changed = replace(evidence, scopes=tuple(replace(s, eligible=not s.eligible) for s in evidence.scopes))
        self.assertEqual(definition_payload(evidence, None), definition_payload(changed, None))
        judgment = DefinitionJudgment(evidence.brief.sha256, None, "matching", "requested event", 1,
                                       "meaning independent of approval", inherit_brief=True)
        a = select_snapshots(evidence, SnapshotIntent(), (judgment,))
        b = select_snapshots(changed, SnapshotIntent(), (judgment,))
        self.assertEqual([r.primary for r in a.deliveries], [r.primary for r in b.deliveries])
        class Reader:
            def load_case(self, request):
                return evidence
        intent = validate_intent(valid_intent(evidence), evidence)
        plan = plan_case(request, Reader(), definition_judgments=(judgment,), planning_intent=intent.planning)
        eligible = {s.scope_id for s in evidence.scopes if s.eligible}
        self.assertTrue(plan.allocations)
        self.assertTrue(all(a.placement[0] in eligible for a in plan.allocations))
