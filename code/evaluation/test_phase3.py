"""Phase 3 eligibility, cap ledger, exact option, and worked replay checks."""

import sys
import unittest
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal, ROUND_UP, localcontext
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from data import (DATASET, Ad, AdLimit, CaseEvidence, DatedLimitTerm, DatasetReader, Delivery,
                  OutcomeReport, Scope, SecondaryReport, Source, read_requests, visible_as_of)
from evidence import DefinitionJudgment
from main import plan_case
from metrics import MetricIntent
from planning import (ExclusiveOptionGroup, FixedOption, MaterialGateJudgment, PlanningIntent,
                      SharedCapRevision, TextAuthority)
from replay_samples import replay


class PlanningFixture(unittest.TestCase):
    def setUp(self):
        request = read_requests(DATASET / "sample_marketing_requests.csv")[0]
        with DatasetReader() as reader:
            brief = reader.load_brief(request.campaign_id)
        self.request = replace(request, as_of=date(2026, 6, 10), budget_usd=Decimal(100),
                               objective="cost_per_outcome", success_event="qualified",
                               secondary_metric="error_rate", secondary_operator="<=",
                               secondary_limit_pct=Decimal(10), question="synthetic request")
        self.brief = brief

    def scope(self, scope_id, cap=Decimal(100), eligible=True):
        return Scope(scope_id, self.request.case_id, None, None, None, None, None, None,
                     None, None, None, eligible, cap,
                     Source("case_scopes.sqlite", "case_scopes", scope_id))

    def ad(self, ad_id, *, client=True):
        return Ad(ad_id, self.request.campaign_id if client else "peer", None, None, None,
                  "campaign" if client else "peer", None, Source("ads.sqlite", "ads", ad_id))

    def history(self, scope_id, ad_id, delivery_id, spend, count, numerator=0, denominator=10,
                *, primary_date=None, secondary_date=None):
        day = self.request.as_of
        delivery = Delivery(delivery_id, scope_id, day, 100, 10, 10, 0, Decimal(spend), ad_id,
                            Source("delivery_report.sqlite", "delivery_report", delivery_id))
        primary = OutcomeReport("out_" + delivery_id, delivery_id, "qualified", "outcome", count,
                                primary_date or day, day, "qualifying cohort",
                                Source("outcome_reports.sqlite", "outcome_reports", "out_" + delivery_id))
        secondary = SecondaryReport("sec_" + delivery_id, delivery_id, "error_rate", numerator,
                                    denominator, 7, secondary_date or day, day,
                                    Source("secondary_reports.sqlite", "secondary_reports", "sec_" + delivery_id))
        return delivery, primary, secondary

    def limit(self, limit_id, scope_id, ad_id, dollars, units=None, *, effective=None, reported=None):
        return AdLimit(limit_id, scope_id, ad_id, dollars, units,
                       effective or self.request.as_of, reported or self.request.as_of, None,
                       Source("ad_limits.sqlite", "ad_limits", limit_id))

    def evidence(self, histories, scopes, ads, limits=(), *, question=None, budget=None, objective=None):
        request = replace(self.request, question=question or self.request.question,
                          budget_usd=budget if budget is not None else self.request.budget_usd,
                          objective=objective or self.request.objective)
        return CaseEvidence(request, self.brief, tuple(scopes), tuple(ads),
                            tuple(row[0] for row in histories), tuple(row[1] for row in histories),
                            tuple(row[2] for row in histories), tuple(limits), (), ())

    def plan(self, evidence, intent=PlanningIntent(), metric_intent=MetricIntent()):
        judgment = DefinitionJudgment(evidence.brief.sha256, "qualifying cohort", "matching",
                                      "confirmed cohort", 0, "synthetic injected judgment")
        class SyntheticReader:
            def load_case(self, request):
                if request != evidence.request:
                    raise ValueError("wrong synthetic request")
                return evidence
        if intent.material_gate is None:
            intent = replace(intent, material_gate=MaterialGateJudgment(
                "clear", "synthetic fixture: no additional material gate", (evidence.request.case_id,)))
        return plan_case(evidence.request, SyntheticReader(), definition_judgments=(judgment,),
                         planning_intent=intent, metric_intent=metric_intent)


class EligibilityAndCapTests(PlanningFixture):
    def test_missing_or_unsupported_material_gate_blocks_by_default(self):
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", 10),),
                                 (self.scope("scope_a"),), (self.ad("ad_a"),))
        judgment = DefinitionJudgment(evidence.brief.sha256, "qualifying cohort", "matching",
                                      "confirmed cohort", 0, "fixture")
        class SyntheticReader:
            def load_case(self, request):
                return evidence
        missing = plan_case(evidence.request, SyntheticReader(), definition_judgments=(judgment,))
        self.assertEqual(missing.allocations, ())
        self.assertIn("material gate judgment missing", missing.review_reasons)
        invalid = self.plan(evidence, PlanningIntent(material_gate=MaterialGateJudgment(
            "clear", "claimed clearance", ("invented-id",))))
        self.assertEqual(invalid.allocations, ())
        self.assertIn("lacks valid case evidence IDs", " ".join(invalid.review_reasons))

    def test_ad_cap_refill_debits_scope_once_per_allocation(self):
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", 10),
                                  self.history("scope_a", "ad_b", "d2", "40", 10)),
                                 (self.scope("scope_a", Decimal(80)),), (self.ad("ad_a"), self.ad("ad_b")),
                                 (self.limit("limit_a", "scope_a", "ad_a", Decimal(30)),))
        plan = self.plan(evidence)
        self.assertEqual([(a.placement, a.amount_usd) for a in plan.allocations],
                         [(('scope_a', 'ad_a'), Decimal(30)), (('scope_a', 'ad_b'), Decimal(50))])
        self.assertEqual(plan.unallocated_budget_usd, Decimal(20))
        self.assertEqual([d.remaining_usd for d in plan.cap_debits if d.cap_id == "scope:scope_a"],
                         [Decimal(50), Decimal(0)])

    def test_shared_cap_across_scopes_and_exact_budget_boundary(self):
        day = self.request.as_of.isoformat()
        quote = f"shared cap $75 for scope_a ad_a and scope_b ad_b published {day} effective {day}"
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", 10),
                                  self.history("scope_b", "ad_b", "d2", "30", 10)),
                                 (self.scope("scope_a"), self.scope("scope_b")),
                                 (self.ad("ad_a"), self.ad("ad_b")), question=quote, budget=Decimal(75))
        shared = SharedCapRevision("pool", (("scope_a", "ad_a"), ("scope_b", "ad_b")), Decimal(75),
                                   self.request.as_of, self.request.as_of,
                                   TextAuthority(self.request.case_id, quote))
        plan = self.plan(evidence, PlanningIntent(shared_caps=(shared,)))
        self.assertEqual(sum(a.amount_usd for a in plan.allocations), Decimal(75))
        self.assertEqual(plan.unallocated_budget_usd, Decimal(0))
        self.assertEqual(sum(d.amount_usd for d in plan.cap_debits if d.cap_id == "shared:pool"), Decimal(75))

    def test_shared_cap_quote_can_name_ads_without_internal_scope_ids(self):
        day = self.request.as_of.isoformat()
        quote = f"shared cap $45 covers ad_a and ad_b published and effective {day}"
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", 10),
                                  self.history("scope_b", "ad_b", "d2", "30", 10)),
                                 (self.scope("scope_a"), self.scope("scope_b")),
                                 (self.ad("ad_a"), self.ad("ad_b")), question=quote)
        cap = SharedCapRevision("shared", (("scope_a", "ad_a"), ("scope_b", "ad_b")), Decimal(45),
                                self.request.as_of, self.request.as_of,
                                TextAuthority(self.request.case_id, quote))
        plan = self.plan(evidence, PlanningIntent(shared_caps=(cap,)))
        self.assertEqual(sum(a.amount_usd for a in plan.allocations), Decimal(45))
        self.assertEqual(plan.unallocated_budget_usd, Decimal(55))

    def test_shared_cap_revisions_use_inclusive_cutoff_and_reject_invalid_dates(self):
        day = self.request.as_of
        old_quote = f"shared cap $60 covers ad_a and ad_b published {day} effective {day}"
        future_pub = day + timedelta(days=1)
        published_quote = f"shared cap $5 covers ad_a and ad_b published {future_pub} effective {day}"
        effective_quote = f"shared cap $6 covers ad_a and ad_b published {day} effective {future_pub}"
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", 10),
                                  self.history("scope_b", "ad_b", "d2", "30", 10)),
                                 (self.scope("scope_a"), self.scope("scope_b")),
                                 (self.ad("ad_a"), self.ad("ad_b")),
                                 question="; ".join((old_quote, published_quote, effective_quote)))
        members = (("scope_a", "ad_a"), ("scope_b", "ad_b"))
        old = SharedCapRevision("pool", members, Decimal(60), day, day,
                                TextAuthority(self.request.case_id, old_quote))
        later_publication = SharedCapRevision("pool", members, Decimal(5), day, future_pub,
                                              TextAuthority(self.request.case_id, published_quote))
        later_effectiveness = SharedCapRevision("pool", members, Decimal(6), future_pub, day,
                                                TextAuthority(self.request.case_id, effective_quote))
        for revision, expected in ((old, "visible at as_of"),
                                   (later_publication, "reported_on after as_of"),
                                   (later_effectiveness, "effective_on after as_of")):
            with self.subTest(expected=expected):
                dated = DatedLimitTerm(revision.effective_on, revision.reported_on,
                                       Source("request", None, revision.cap_id))
                self.assertEqual(visible_as_of(dated, day).reason, expected)
        plan = self.plan(evidence, PlanningIntent(shared_caps=(old, later_publication, later_effectiveness)))
        self.assertEqual(sum(item.amount_usd for item in plan.allocations), Decimal(60))
        self.assertEqual(plan.unallocated_budget_usd, Decimal(40))
        for field in ("reported_on", "effective_on"):
            with self.subTest(invalid=field):
                invalid = replace(old, **{field: "not-a-date"})
                with self.assertRaisesRegex(ValueError, "missing or invalid " + field):
                    visible_as_of(DatedLimitTerm(invalid.effective_on, invalid.reported_on,
                                                 Source("request", None, invalid.cap_id)), day)
                held = self.plan(evidence, PlanningIntent(shared_caps=(old, invalid)))
                self.assertEqual(held.allocations, ())
                self.assertEqual(held.unallocated_budget_usd, Decimal(100))
                self.assertIn("missing or invalid " + field, " ".join(held.review_reasons))

    def test_crossed_divisible_caps_hold_affected_spend(self):
        day = self.request.as_of.isoformat()
        quotes = (f"pool one $60 covers scope_a ad_a and scope_b ad_b {day}",
                  f"pool two $70 covers scope_b ad_b and scope_c ad_c {day}")
        histories = tuple(self.history(f"scope_{suffix}", f"ad_{suffix}", f"d{i}", "20", 10)
                          for i, suffix in enumerate("abc"))
        evidence = self.evidence(histories, tuple(self.scope(f"scope_{suffix}") for suffix in "abc"),
                                 tuple(self.ad(f"ad_{suffix}") for suffix in "abc"),
                                 question="; ".join(quotes))
        caps = (SharedCapRevision("one", (("scope_a", "ad_a"), ("scope_b", "ad_b")), Decimal(60),
                                  self.request.as_of, self.request.as_of,
                                  TextAuthority(self.request.case_id, quotes[0])),
                SharedCapRevision("two", (("scope_b", "ad_b"), ("scope_c", "ad_c")), Decimal(70),
                                  self.request.as_of, self.request.as_of,
                                  TextAuthority(self.request.case_id, quotes[1])))
        plan = self.plan(evidence, PlanningIntent(shared_caps=caps))
        self.assertEqual(plan.allocations, ())
        self.assertEqual(plan.unallocated_budget_usd, Decimal(100))
        self.assertIn("crossed divisible caps", " ".join(plan.review_reasons))

    def test_shared_cap_crossing_scope_cap_holds_only_affected_placements(self):
        day = self.request.as_of.isoformat()
        quote = f"shared $25 covers scope_a ad_a and scope_b ad_c {day}"
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", 10),
                                  self.history("scope_a", "ad_b", "d2", "30", 10),
                                  self.history("scope_b", "ad_c", "d3", "40", 10),
                                  self.history("scope_c", "ad_d", "d4", "50", 10)),
                                 (self.scope("scope_a", Decimal(80)), self.scope("scope_b"),
                                  self.scope("scope_c", Decimal(20))),
                                 tuple(self.ad(f"ad_{letter}") for letter in "abcd"), question=quote)
        cap = SharedCapRevision("cross", (("scope_a", "ad_a"), ("scope_b", "ad_c")), Decimal(25),
                                self.request.as_of, self.request.as_of,
                                TextAuthority(self.request.case_id, quote))
        plan = self.plan(evidence, PlanningIntent(shared_caps=(cap,)))
        self.assertEqual([(a.placement, a.amount_usd) for a in plan.allocations],
                         [(('scope_c', 'ad_d'), Decimal(20))])
        self.assertEqual(plan.unallocated_budget_usd, Decimal(80))
        self.assertIn("crossed divisible caps", " ".join(plan.review_reasons))

    def test_fixed_options_can_solve_crossed_caps_exactly(self):
        day = self.request.as_of.isoformat()
        q1 = f"pool one $50 covers scope_a ad_a and scope_b ad_b {day}"
        q2 = f"pool two $50 covers scope_b ad_b and scope_c ad_c {day}"
        option_quotes = tuple(f"buy scope_{letter} ad_{letter} for $40 with {count} projected outcomes"
                              for letter, count in zip("abc", (12, 20, 12)))
        histories = tuple(self.history(f"scope_{letter}", f"ad_{letter}", f"d{i}", "20", 10)
                          for i, letter in enumerate("abc"))
        evidence = self.evidence(histories, tuple(self.scope(f"scope_{letter}") for letter in "abc"),
                                 tuple(self.ad(f"ad_{letter}") for letter in "abc"),
                                 question="; ".join((q1, q2, *option_quotes)),
                                 objective="max_confirmed_outcomes")
        caps = (SharedCapRevision("one", (("scope_a", "ad_a"), ("scope_b", "ad_b")), Decimal(50),
                                  self.request.as_of, self.request.as_of,
                                  TextAuthority(self.request.case_id, q1)),
                SharedCapRevision("two", (("scope_b", "ad_b"), ("scope_c", "ad_c")), Decimal(50),
                                  self.request.as_of, self.request.as_of,
                                  TextAuthority(self.request.case_id, q2)))
        options = tuple(FixedOption(letter, (f"scope_{letter}", f"ad_{letter}"), Decimal(40), count,
                                    TextAuthority(self.request.case_id, quote))
                        for letter, count, quote in zip("abc", (12, 20, 12), option_quotes))
        plan = self.plan(evidence, PlanningIntent(shared_caps=caps, fixed_options=options))
        self.assertEqual({a.option_id for a in plan.allocations}, {"a", "c"})
        self.assertEqual(plan.unallocated_budget_usd, Decimal(20))
        self.assertEqual({d.cap_id for d in plan.cap_debits if d.cap_id.startswith("shared:")},
                         {"shared:one", "shared:two"})

    def test_fixed_blocks_use_exact_enumeration_and_cited_projection(self):
        quote_a = "buy scope_a ad_a for $60 with 12 projected outcomes"
        quote_b = "buy scope_b ad_b for $50 with 20 projected outcomes"
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", 10),
                                  self.history("scope_b", "ad_b", "d2", "30", 10)),
                                 (self.scope("scope_a"), self.scope("scope_b")),
                                 (self.ad("ad_a"), self.ad("ad_b")),
                                 question=quote_a + "; " + quote_b,
                                 budget=Decimal(80), objective="max_confirmed_outcomes")
        options = (FixedOption("one", ("scope_a", "ad_a"), Decimal(60), 12,
                               TextAuthority(self.request.case_id, quote_a)),
                   FixedOption("two", ("scope_b", "ad_b"), Decimal(50), 20,
                               TextAuthority(self.request.case_id, quote_b)))
        plan = self.plan(evidence, PlanningIntent(fixed_options=options))
        self.assertEqual([(a.option_id, a.amount_usd) for a in plan.allocations], [("two", Decimal(50))])
        self.assertEqual(plan.unallocated_budget_usd, Decimal(30))
        unsupported = replace(options[0], projected_outcomes=99)
        held = self.plan(evidence, PlanningIntent(fixed_options=(unsupported, options[1])))
        self.assertEqual(held.allocations, ())
        self.assertIn("lacks cited projected volume", " ".join(held.review_reasons))

    def test_fixed_cpo_uses_exact_ratio_and_respects_budget_and_both_caps(self):
        quote_a = "buy scope_a ad_a for $50 with 10 projected outcomes"
        quote_b = "buy scope_b ad_b for $40 with 12 projected outcomes"
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", 10),
                                  self.history("scope_b", "ad_b", "d2", "30", 10)),
                                 (self.scope("scope_a", Decimal(50)), self.scope("scope_b", Decimal(45))),
                                 (self.ad("ad_a"), self.ad("ad_b")),
                                 (self.limit("cap_b", "scope_b", "ad_b", Decimal(40)),),
                                 question=quote_a + "; " + quote_b, budget=Decimal(70))
        options = (FixedOption("a", ("scope_a", "ad_a"), Decimal(50), 10,
                               TextAuthority(self.request.case_id, quote_a)),
                   FixedOption("b", ("scope_b", "ad_b"), Decimal(40), 12,
                               TextAuthority(self.request.case_id, quote_b)))
        plan = self.plan(evidence, PlanningIntent(fixed_options=options))
        self.assertEqual([(item.option_id, item.amount_usd) for item in plan.allocations],
                         [("b", Decimal(40))])
        self.assertEqual(Fraction(plan.allocations[0].amount_usd) / 12, Fraction(10, 3))
        self.assertEqual(plan.unallocated_budget_usd, Decimal(30))
        self.assertEqual({debit.cap_id: debit.remaining_usd for debit in plan.cap_debits},
                         {"scope:scope_b": Decimal(5), "ad:scope_b:ad_b": Decimal(0)})

    def test_net_value_all_negative_and_mixed_candidates(self):
        histories = (self.history("scope_a", "ad_a", "d1", "20", 5),
                     self.history("scope_b", "ad_b", "d2", "30", 10))
        evidence = self.evidence(histories, (self.scope("scope_a", Decimal(40)),
                                             self.scope("scope_b", Decimal(40))),
                                 (self.ad("ad_a"), self.ad("ad_b")), objective="net_value")
        negative = replace(evidence, request=replace(evidence.request,
                                                     outcome_value_usd=Decimal(1),
                                                     incentive_cost_usd=Decimal(0)))
        plan = self.plan(negative)
        self.assertEqual(plan.allocations, ())
        self.assertEqual(plan.unallocated_budget_usd, Decimal(100))
        self.assertTrue(all("nonpositive incremental net contribution" in item.reasons
                            for item in plan.candidates))
        mixed = replace(evidence, request=replace(evidence.request,
                                                  outcome_value_usd=Decimal(5),
                                                  incentive_cost_usd=Decimal(0)),
                        outcomes=(replace(evidence.outcomes[0], count=10),
                                  replace(evidence.outcomes[1], count=2)))
        plan = self.plan(mixed)
        self.assertEqual([(item.placement, item.amount_usd) for item in plan.allocations],
                         [(("scope_a", "ad_a"), Decimal(40))])
        self.assertEqual(plan.unallocated_budget_usd, Decimal(60))
        self.assertIn("nonpositive incremental net contribution", plan.candidates[1].reasons)

    def test_fixed_and_divisible_net_use_same_fallback_terms_and_block_conflicts(self):
        quote_a = "buy scope_a ad_a for $50 with 12 projected outcomes"
        quote_b = "buy scope_b ad_b for $35 with 10 projected outcomes"
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", 10),
                                  self.history("scope_b", "ad_b", "d2", "30", 5)),
                                 (self.scope("scope_a", Decimal(50)), self.scope("scope_b", Decimal(40))),
                                 (self.ad("ad_a"), self.ad("ad_b")),
                                 question=quote_a + "; " + quote_b,
                                 budget=Decimal(70), objective="net_value")
        evidence = replace(evidence, request=replace(evidence.request, outcome_value_usd=None,
                                                      incentive_cost_usd=None))
        terms = MetricIntent(Decimal(8), Decimal(1))
        divisible = self.plan(evidence, metric_intent=terms)
        self.assertEqual(divisible.candidates[0].facts[0].net_contribution_usd, Fraction(50))
        self.assertEqual(divisible.candidates[1].facts[0].net_contribution_usd, Fraction(5))
        self.assertEqual([(item.placement, item.amount_usd) for item in divisible.allocations],
                         [(("scope_a", "ad_a"), Decimal(50)), (("scope_b", "ad_b"), Decimal(20))])
        options = (FixedOption("a", ("scope_a", "ad_a"), Decimal(50), 12,
                               TextAuthority(self.request.case_id, quote_a)),
                   FixedOption("b", ("scope_b", "ad_b"), Decimal(35), 10,
                               TextAuthority(self.request.case_id, quote_b)))
        fixed = self.plan(evidence, PlanningIntent(fixed_options=options), terms)
        self.assertEqual([(item.option_id, item.amount_usd) for item in fixed.allocations],
                         [("b", Decimal(35))])
        self.assertEqual(Fraction(10) * (Fraction(8) - Fraction(1)) - Fraction(35), Fraction(35))
        self.assertEqual(fixed.unallocated_budget_usd, Decimal(35))
        conflict = replace(evidence, request=replace(evidence.request, outcome_value_usd=Decimal(5)))
        for intent in (PlanningIntent(), PlanningIntent(fixed_options=options)):
            with self.subTest(fixed=bool(intent.fixed_options)):
                blocked = self.plan(conflict, intent, terms)
                self.assertEqual(blocked.allocations, ())
                self.assertEqual(blocked.unallocated_budget_usd, Decimal(70))
                self.assertTrue(all(item.facts[0].primary_value is None and
                                    item.facts[0].primary_status == "unavailable" for item in blocked.candidates))
                self.assertIn("contribution conflicts", " ".join(blocked.review_reasons))

    def test_fixed_option_exclusion_requires_cited_authority(self):
        quote_a = "buy scope_a ad_a for $40 with 12 projected outcomes"
        quote_b = "buy scope_b ad_b for $40 with 12 projected outcomes"
        exclusion = "options alpha and beta are mutually exclusive"
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", 10),
                                  self.history("scope_b", "ad_b", "d2", "20", 10)),
                                 (self.scope("scope_a"), self.scope("scope_b")),
                                 (self.ad("ad_a"), self.ad("ad_b")),
                                 question="; ".join((quote_a, quote_b, exclusion)),
                                 objective="max_confirmed_outcomes", budget=Decimal(80))
        options = (FixedOption("alpha", ("scope_a", "ad_a"), Decimal(40), 12,
                               TextAuthority(self.request.case_id, quote_a)),
                   FixedOption("beta", ("scope_b", "ad_b"), Decimal(40), 12,
                               TextAuthority(self.request.case_id, quote_b)))
        group = ExclusiveOptionGroup(("alpha", "beta"), TextAuthority(self.request.case_id, exclusion))
        plan = self.plan(evidence, PlanningIntent(fixed_options=options, exclusive_option_groups=(group,)))
        self.assertEqual(len(plan.allocations), 1)
        self.assertEqual(plan.unallocated_budget_usd, Decimal(40))
        unsupported = replace(group, authority=TextAuthority("made-up-source", exclusion))
        held = self.plan(evidence, PlanningIntent(fixed_options=options,
                                                  exclusive_option_groups=(unsupported,)))
        self.assertEqual(held.allocations, ())
        self.assertIn("lacks validated source authority", " ".join(held.review_reasons))

    def test_pending_failed_client_and_zero_capacity_gates(self):
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", None),
                                  self.history("scope_b", "ad_b", "d2", "20", 10, numerator=2),
                                  self.history("scope_c", "ad_c", "d3", "20", 10),
                                  self.history("scope_d", "ad_d", "d4", "20", 10)),
                                 (self.scope("scope_a"), self.scope("scope_b"), self.scope("scope_c"),
                                  self.scope("scope_d", eligible=False)),
                                 (self.ad("ad_a"), self.ad("ad_b"), self.ad("ad_c"), self.ad("ad_d")),
                                 (self.limit("zero", "scope_c", "ad_c", Decimal(0)),))
        plan = self.plan(evidence)
        self.assertEqual(plan.allocations, ())
        self.assertIn("no usable confirmed primary evidence", plan.candidates[0].reasons)
        self.assertIn("confirmed passing secondary gate absent", plan.candidates[1].reasons)
        self.assertIn("zero ad dollar capacity", plan.candidates[2].reasons)
        self.assertIn("scope is not an eligible client placement", plan.candidates[3].reasons)

    def test_limit_revisions_future_conflict_and_unit_only(self):
        history = self.history("scope_a", "ad_a", "d1", "20", 10)
        base = self.evidence((history,), (self.scope("scope_a"),), (self.ad("ad_a"),),
                             (self.limit("old", "scope_a", "ad_a", Decimal(40),
                                         effective=self.request.as_of - timedelta(days=1)),
                              self.limit("new", "scope_a", "ad_a", Decimal(60)),
                              self.limit("future", "scope_a", "ad_a", Decimal(2),
                                         effective=self.request.as_of + timedelta(days=1))))
        self.assertEqual(self.plan(base).allocations[0].amount_usd, Decimal(60))
        conflict = replace(base, ad_limits=base.ad_limits +
                           (self.limit("tie", "scope_a", "ad_a", Decimal(70)),))
        held = self.plan(conflict)
        self.assertEqual(held.allocations, ())
        self.assertIn("conflicting equally current ad limits", " ".join(held.review_reasons))
        unit_only = replace(base, ad_limits=(self.limit("units", "scope_a", "ad_a", None, 5),))
        self.assertEqual(self.plan(unit_only).allocations, ())
        self.assertIn("unit-only", " ".join(self.plan(unit_only).review_reasons))
        zero_units = replace(base, ad_limits=(self.limit("zero", "scope_a", "ad_a", Decimal(90), 0),))
        self.assertEqual(self.plan(zero_units).allocations, ())

    def test_conflicting_shared_revisions_and_invented_citation_hold_spend(self):
        day = self.request.as_of.isoformat()
        q1 = f"shared cap $60 covers scope_a ad_a and scope_b ad_b {day}"
        q2 = f"shared cap $70 covers scope_a ad_a and scope_b ad_b {day}"
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", 10),
                                  self.history("scope_b", "ad_b", "d2", "30", 10)),
                                 (self.scope("scope_a"), self.scope("scope_b")),
                                 (self.ad("ad_a"), self.ad("ad_b")), question=q1 + "; " + q2)
        members = (("scope_a", "ad_a"), ("scope_b", "ad_b"))
        caps = (SharedCapRevision("same", members, Decimal(60), self.request.as_of,
                                  self.request.as_of, TextAuthority(self.request.case_id, q1)),
                SharedCapRevision("same", members, Decimal(70), self.request.as_of,
                                  self.request.as_of, TextAuthority(self.request.case_id, q2)))
        self.assertEqual(self.plan(evidence, PlanningIntent(shared_caps=caps)).allocations, ())
        self.assertIn("conflicting equally current shared cap", " ".join(
            self.plan(evidence, PlanningIntent(shared_caps=caps)).review_reasons))
        invented = replace(caps[0], authority=TextAuthority("invented-source", q1))
        held = self.plan(evidence, PlanningIntent(shared_caps=(invented,)))
        self.assertEqual(held.allocations, ())
        self.assertIn("no validated source authority", " ".join(held.review_reasons))

    def test_multiple_histories_remain_separate_and_unfunded(self):
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", 10),
                                  self.history("scope_a", "ad_a", "d2", "30", 8)),
                                 (self.scope("scope_a"),), (self.ad("ad_a"),))
        plan = self.plan(evidence)
        self.assertEqual(plan.allocations, ())
        self.assertEqual(len(plan.candidates), 1)
        self.assertEqual(len(plan.candidates[0].facts), 2)
        self.assertEqual(plan.candidates[0].delivery_ids, ("d1", "d2"))
        self.assertIn("multiple delivery histories", " ".join(plan.review_reasons))

    def test_unequal_spend_max_outcome_rank_uses_yield_and_tie_ids(self):
        evidence = self.evidence((self.history("scope_z", "ad_a", "d1", "100", 20),
                                  self.history("scope_b", "ad_b", "d2", "30", 12)),
                                 (self.scope("scope_z", Decimal(40)), self.scope("scope_b", Decimal(40))),
                                 (self.ad("ad_a"), self.ad("ad_b")), objective="max_confirmed_outcomes",
                                 budget=Decimal(50))
        plan = self.plan(evidence)
        self.assertEqual([a.placement for a in plan.allocations],
                         [("scope_b", "ad_b"), ("scope_z", "ad_a")])
        self.assertEqual([a.amount_usd for a in plan.allocations], [Decimal(40), Decimal(10)])

    def test_exact_objective_tie_uses_scope_then_ad_id(self):
        evidence = self.evidence((self.history("scope_b", "ad_a", "d1", "20", 10),
                                  self.history("scope_a", "ad_z", "d2", "20", 10)),
                                 (self.scope("scope_b", Decimal(30)), self.scope("scope_a", Decimal(30))),
                                 (self.ad("ad_a"), self.ad("ad_z")), budget=Decimal(40))
        plan = self.plan(evidence)
        self.assertEqual([a.placement for a in plan.allocations],
                         [("scope_a", "ad_z"), ("scope_b", "ad_a")])

    def test_ambient_decimal_context_cannot_change_budget_or_caps(self):
        evidence = self.evidence((self.history("scope_a", "ad_a", "d1", "20", 10),),
                                 (self.scope("scope_a", Decimal("123456789.125")),),
                                 (self.ad("ad_a"),), budget=Decimal("123456789.130"))
        with localcontext() as context:
            context.prec = 2
            context.rounding = ROUND_UP
            plan = self.plan(evidence)
        self.assertEqual(plan.allocations[0].amount_usd, Decimal("123456789.125"))
        self.assertEqual(plan.unallocated_budget_usd, Decimal("0.005"))


class ProductionReplayTests(unittest.TestCase):
    def test_all_worked_regressions_match_amounts_and_expected_order_exception(self):
        results = replay()
        self.assertEqual(len(results), 37)
        self.assertEqual(sum(item.group.startswith("development") for item in results), 27)
        self.assertEqual(sum(item.group.startswith("remaining") for item in results), 10)
        self.assertTrue(all(item.placement_amount_balance_match for item in results))
        self.assertEqual(sum(item.array_order_match for item in results), 36)


if __name__ == "__main__":
    unittest.main()
