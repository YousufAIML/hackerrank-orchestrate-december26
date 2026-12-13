"""Evidence-gated rollout planning with exact money and explicit unresolved constraints."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from data import AdLimit, CaseEvidence, DatedLimitTerm, Request, Source, visible_as_of, current_ad_limits
from evidence import SelectedEvidence
from metrics import (MetricFacts, MetricIntent, MonetaryTerms, compute_metrics,
                     resolve_monetary_terms, sum_decimal_exact)
from source_rules import (CountMinimum, SourcedRestriction, TextAuthority, authority_supported,
                          minimum_supported, purpose_supported, effective_purpose, bound_text)
from citations import SECONDARY_FIELDS, supported_citation
from record_mappings import resolve_mapping
from model import ModelCallError
from instruction_support import unproven_applies
from booking import BookingContract, HistoricalProjection, projection_authorized, single_option_required


Placement = tuple[str, str]  # (scope_id, ad_id)


def subtract(left: Decimal, right: Decimal) -> Decimal:
    return sum_decimal_exact((left, right.copy_negate()))


def _nonnegative(value: Decimal, name: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError(f"{name} must be a nonnegative finite Decimal")


@dataclass(frozen=True)
class SharedCapRevision:
    cap_id: str
    members: tuple[Placement, ...]
    max_spend_usd: Decimal
    effective_on: object
    reported_on: object
    authority: TextAuthority


@dataclass(frozen=True)
class FixedOption:
    option_id: str
    placement: Placement
    price_usd: Decimal
    projected_outcomes: int | None
    authority: TextAuthority
    projection: HistoricalProjection | None = None


@dataclass(frozen=True)
class ExclusiveOptionGroup:
    option_ids: tuple[str, ...]
    authority: TextAuthority
    declared: bool = False


@dataclass(frozen=True)
class MaterialGateJudgment:
    """Semantic assessment from validated runtime interpretation or a test fixture."""

    state: Literal["clear", "blocked", "needs_review"]
    reason: str
    source_ids: tuple[str, ...]


@dataclass(frozen=True)
class PlanningIntent:
    shared_caps: tuple[SharedCapRevision, ...] = ()
    fixed_options: tuple[FixedOption, ...] = ()
    exclusive_option_groups: tuple[ExclusiveOptionGroup, ...] = ()
    blocked_placements: tuple[Placement, ...] = ()
    material_gate: MaterialGateJudgment | None = None
    minimum_counts: tuple[CountMinimum, ...] = ()
    restrictions: tuple[SourcedRestriction, ...] = ()
    booking: BookingContract | None = None


@dataclass(frozen=True)
class Candidate:
    placement: Placement
    delivery_ids: tuple[str, ...]
    facts: tuple[MetricFacts, ...]
    eligible: bool
    reasons: tuple[str, ...]
    rank: Fraction | None
    source_ids: tuple[str, ...]
    diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True)
class Allocation:
    placement: Placement
    amount_usd: Decimal
    option_id: str | None = None


@dataclass(frozen=True)
class CapDebit:
    cap_id: str
    placement: Placement
    amount_usd: Decimal
    remaining_usd: Decimal


@dataclass(frozen=True)
class Plan:
    case_id: str
    allocations: tuple[Allocation, ...]
    unallocated_budget_usd: Decimal
    candidates: tuple[Candidate, ...]
    cap_debits: tuple[CapDebit, ...]
    review_reasons: tuple[str, ...]
    option_metrics: tuple[dict, ...] = ()


def _quote(evidence: CaseEvidence, authority: TextAuthority, amount: Decimal,
           tokens: tuple[str, ...]) -> bool:
    if not _source_quote(evidence, authority, tokens):
        return False
    # Match the signed dollar numeral as a token, with optional trailing zeroes.
    numbers = re.findall(r"(?:\$\s*|\bUSD\s+)(\d[\d,]*(?:\.\d+)?)", authority.quote,
                         flags=re.IGNORECASE)
    return any(Decimal(number.replace(",", "")) == amount for number in numbers)


def _source_quote(evidence: CaseEvidence, authority: TextAuthority,
                  tokens: tuple[str, ...]) -> bool:
    if not supported_citation(evidence, authority.source_id, authority.quote):
        return False
    try:
        resolved = [resolve_mapping(evidence, item) for item in authority.bindings]
    except ModelCallError:
        return False
    return all(token in authority.quote or any(not item.reason and item.mapping.kind in ("scope", "ad") and
               item.candidate_ids == (token,) for item in resolved) for token in tokens)


def _projected_count_quoted(quote: str, count: int) -> bool:
    without_prices = re.sub(r"(?:\$\s*|\bUSD\s+)\d[\d,]*(?:\.\d+)?", "", quote,
                            flags=re.IGNORECASE)
    without_dates = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", "", without_prices)
    return str(count) in re.findall(r"(?<![\w.])\d+(?![\w.])", without_dates)


def _active_limits(evidence: CaseEvidence) -> tuple[dict[Placement, AdLimit], dict[Placement, str]]:
    chosen: dict[Placement, AdLimit] = {}
    blocked: dict[Placement, str] = {}
    for key, current in current_ad_limits(evidence):
        terms = {(row.max_spend_usd, row.remaining_capacity, row.reason) for row in current}
        if len(terms) != 1:
            blocked[key] = "conflicting equally current ad limits: " + ", ".join(sorted(row.limit_id for row in current))
        else:
            chosen[key] = min(current, key=lambda row: row.limit_id)
    return chosen, blocked


def _active_shared(evidence: CaseEvidence, revisions: tuple[SharedCapRevision, ...]
                   ) -> tuple[dict[str, SharedCapRevision], dict[str, str]]:
    grouped: dict[str, list[SharedCapRevision]] = {}
    problems: dict[str, str] = {}
    known = {(delivery.scope_id, delivery.ad_id) for delivery in evidence.deliveries}
    for row in revisions:
        _nonnegative(row.max_spend_usd, "shared cap")
        if not row.cap_id or not row.members or len(set(row.members)) != len(row.members):
            problems[row.cap_id] = "invalid shared cap membership"
            continue
        if not set(row.members) <= known:
            problems[row.cap_id] = "shared cap cites a placement absent from case evidence"
            continue
        dated = DatedLimitTerm(row.effective_on, row.reported_on,
                               Source(row.authority.source_id, None, row.cap_id))
        try:
            visibility = visible_as_of(dated, evidence.request.as_of)
        except ValueError as exc:
            problems[row.cap_id] = str(exc)
            continue
        if not visibility.visible:
            continue
        tokens = tuple(sorted({ad_id for _, ad_id in row.members})) + (
            row.effective_on.isoformat(), row.reported_on.isoformat())
        if not _quote(evidence, row.authority, row.max_spend_usd, tokens):
            problems[row.cap_id] = "shared cap has no validated source authority"
            continue
        grouped.setdefault(row.cap_id, []).append(row)
    active: dict[str, SharedCapRevision] = {}
    for cap_id, rows in grouped.items():
        revision = max((row.effective_on, row.reported_on) for row in rows)
        current = [row for row in rows if (row.effective_on, row.reported_on) == revision]
        if len({(row.max_spend_usd, row.members) for row in current}) != 1:
            problems[cap_id] = "conflicting equally current shared cap revisions"
        else:
            active[cap_id] = current[0]
    return active, problems


def _rank(request: Request, facts: MetricFacts) -> Fraction | None:
    if request.objective == "cost_per_outcome":
        return facts.cost_per_outcome_usd
    if request.objective == "max_confirmed_outcomes":
        return facts.qualifying_yield_per_usd
    if request.objective == "net_value":
        return (facts.net_contribution_usd / Fraction(facts.spend_usd)
                if facts.net_contribution_usd is not None and facts.spend_usd > 0 else None)
    raise ValueError(f"unsupported objective: {request.objective}")


def _ordered(request: Request, candidates: tuple[Candidate, ...]) -> list[Candidate]:
    reverse_value = request.objective != "cost_per_outcome"
    return sorted((item for item in candidates if item.eligible and item.rank is not None),
                  key=lambda item: ((-item.rank if reverse_value else item.rank), *item.placement))


def _candidate_facts(evidence: CaseEvidence, selected: SelectedEvidence, metric_intent: MetricIntent,
                     limits: dict[Placement, AdLimit], limit_problems: dict[Placement, str],
                     blocked: tuple[Placement, ...], fixed_mode: bool) -> tuple[Candidate, ...]:
    request = evidence.request
    scopes = {scope.scope_id: scope for scope in evidence.scopes}
    ads = {ad.ad_id: ad for ad in evidence.ads}
    grouped: dict[Placement, list] = {}
    for row in selected.deliveries:
        grouped.setdefault((row.delivery.scope_id, row.delivery.ad_id), []).append(row)
    result: list[Candidate] = []
    for key, histories in sorted(grouped.items()):
        facts = tuple(compute_metrics(row, request, metric_intent, evidence=evidence) for row in histories)
        scope, ad = scopes.get(key[0]), ads.get(key[1])
        reasons: list[str] = []
        if scope is None or scope.case_id != request.case_id or scope.eligible is not True:
            reasons.append("scope is not an eligible client placement")
        if ad is None or ad.campaign_id != request.campaign_id or ad.ad_source != "campaign":
            reasons.append("ad is not a served client campaign variant")
        if key in blocked:
            reasons.append("placement blocked by injected clearance")
        if len(histories) != 1:
            reasons.append("multiple delivery histories require verified non-overlap and aggregation")
        for fact in facts:
            if fact.review_state != "ready":
                reasons.append(fact.review_reason or "unresolved metric review")
            deferred_option_value = (fixed_mode and request.objective == "net_value"
                and fact.qualifying_status == "confirmed" and fact.qualifying_count
                and fact.review_state == "ready" and fact.primary_value is None)
            if not deferred_option_value and (fact.primary_status != "confirmed" or fact.primary_value is None or not fact.qualifying_count):
                reasons.append("no usable confirmed primary evidence")
            if not fact.secondary_funding_gate:
                reasons.append("confirmed passing secondary gate absent")
            if fact.spend_usd <= 0:
                reasons.append("observed spend does not support ranking")
        for history in histories:
            for label, selection in (("primary", history.primary), ("secondary", history.secondary)):
                if selection.state in ("needs_review", "ambiguous"):
                    reasons.append(f"{label} snapshot needs review: {selection.reason}")
        if scope is not None and scope.max_spend_usd is not None:
            _nonnegative(scope.max_spend_usd, "scope cap")
            if scope.max_spend_usd == 0:
                reasons.append("zero scope dollar capacity")
        limit = limits.get(key)
        if key in limit_problems:
            reasons.append(limit_problems[key])
        if limit is not None:
            if limit.remaining_capacity is not None and limit.remaining_capacity <= 0:
                reasons.append("zero or invalid remaining unit capacity")
            if limit.max_spend_usd is None and limit.remaining_capacity is not None:
                reasons.append("unit-only ad capacity cannot be converted to dollars")
            if limit.max_spend_usd is not None:
                _nonnegative(limit.max_spend_usd, "ad cap")
                if limit.max_spend_usd == 0:
                    reasons.append("zero ad dollar capacity")
        rank = _rank(request, facts[0]) if len(facts) == 1 else None
        if rank is None and fixed_mode and request.objective == "net_value" and len(facts) == 1:
            rank = Fraction(facts[0].qualifying_count) if facts[0].qualifying_status == "confirmed" else None
        if rank is None:
            reasons.append("objective ranking unavailable")
        elif request.objective == "net_value" and rank <= 0 and not fixed_mode:
            reasons.append("nonpositive incremental net contribution")
        sources = tuple(source for fact in facts for source in
                        (fact.delivery_ids + fact.primary_source_ids + fact.secondary_source_ids))
        result.append(Candidate(key, tuple(row.delivery.delivery_id for row in histories), facts,
                                not reasons, tuple(dict.fromkeys(reasons)), rank, sources))
    return tuple(result)


def _cap_map(evidence: CaseEvidence, limits: dict[Placement, AdLimit],
             shared: dict[str, SharedCapRevision]) -> tuple[dict[str, Decimal], dict[Placement, tuple[str, ...]]]:
    caps: dict[str, Decimal] = {}
    incidence: dict[Placement, list[str]] = {}
    for scope in evidence.scopes:
        if scope.max_spend_usd is not None:
            cap_id = f"scope:{scope.scope_id}"
            caps[cap_id] = scope.max_spend_usd
            for delivery in evidence.deliveries:
                if delivery.scope_id == scope.scope_id:
                    incidence.setdefault((delivery.scope_id, delivery.ad_id), []).append(cap_id)
    for key, limit in limits.items():
        if limit.max_spend_usd is not None:
            cap_id = f"ad:{key[0]}:{key[1]}"
            caps[cap_id] = limit.max_spend_usd
            incidence.setdefault(key, []).append(cap_id)
    for shared_id, revision in shared.items():
        cap_id = f"shared:{shared_id}"
        caps[cap_id] = revision.max_spend_usd
        for key in revision.members:
            incidence.setdefault(key, []).append(cap_id)
    return caps, {key: tuple(dict.fromkeys(ids)) for key, ids in incidence.items()}


def _crossed(incidence: dict[Placement, tuple[str, ...]], caps: dict[str, Decimal]) -> set[Placement]:
    """Return placements in crossing, nonnested scope/ad/shared cap pools."""
    groups = {cap_id: {placement for placement, ids in incidence.items() if cap_id in ids}
              for cap_id in caps}
    crossed: set[Placement] = set()
    for key_a, a in groups.items():
        for key_b, b in groups.items():
            if key_a >= key_b:
                continue
            if a & b and not (a <= b or b <= a):
                crossed.update(a | b)
    return crossed


def _debit(placement: Placement, amount: Decimal, budget: Decimal, caps: dict[str, Decimal],
           incidence: dict[Placement, tuple[str, ...]], debits: list[CapDebit]) -> Decimal:
    budget = subtract(budget, amount)
    for cap_id in incidence.get(placement, ()):
        caps[cap_id] = subtract(caps[cap_id], amount)
        debits.append(CapDebit(cap_id, placement, amount, caps[cap_id]))
    return budget


def _fixed_plan(evidence: CaseEvidence, candidates: tuple[Candidate, ...], intent: PlanningIntent,
                metric_intent: MetricIntent,
                opening_caps: dict[str, Decimal], incidence: dict[Placement, tuple[str, ...]],
                audit=None) -> tuple[tuple[Allocation, ...], tuple[CapDebit, ...], tuple[str, ...]]:
    request = evidence.request
    eligible = {item.placement: item for item in candidates if item.eligible}
    valid: list[FixedOption] = []
    reasons: list[str] = []
    seen_ids: set[str] = set()
    for option in intent.fixed_options:
        _nonnegative(option.price_usd, "fixed option price")
        if option.option_id in seen_ids or not option.option_id:
            reasons.append("duplicate or missing fixed option ID")
            continue
        seen_ids.add(option.option_id)
        if option.placement not in eligible:
            continue
        if option.projection is not None:
            candidate = next((c for c in candidates if c.placement == option.placement), None)
            facts = candidate.facts if candidate else ()
            if (len(facts) != 1 or facts[0].qualifying_status != "confirmed"
                    or facts[0].qualifying_count is None or facts[0].spend_usd <= 0
                    or facts[0].delivery_ids != (option.projection.delivery_id,)
                    or option.projection.authority.source_id != request.source.source_id
                    or not projection_authorized(option.projection.authority.quote)
                    or not supported_citation(evidence, option.projection.authority.source_id,
                                              option.projection.authority.quote)):
                reasons.append("historical projection lacks confirmed same-delivery operands or source authorization")
                continue
            volume = Fraction(option.price_usd) * facts[0].qualifying_count / Fraction(facts[0].spend_usd)
            option = replace(option, projected_outcomes=volume.numerator // volume.denominator)
        if option.projected_outcomes is not None and (type(option.projected_outcomes) is not int or
                                                       option.projected_outcomes < 0):
            reasons.append(f"invalid projected outcomes for {option.option_id}")
            continue
        if option.projected_outcomes is None or (option.projection is None and not
                _projected_count_quoted(option.authority.quote, option.projected_outcomes)):
            reasons.append(f"fixed option {option.option_id} lacks cited projected volume")
            continue
        ad_placements = {item.placement for item in candidates if item.placement[1] == option.placement[1]}
        required_ids = (option.placement[1],) if len(ad_placements) == 1 else option.placement
        current_price = any(key == option.placement and row.limit_id == option.authority.source_id
                            and row.max_spend_usd == option.price_usd and option.authority.quote
                            and option.authority.quote in (row.reason or "")
                            for key, rows in current_ad_limits(evidence) for row in rows)
        if not current_price and not _quote(evidence, option.authority, option.price_usd, required_ids):
            reasons.append(f"fixed option {option.option_id} lacks validated price and placement authority")
            continue
        option_terms = resolve_monetary_terms(request, metric_intent, evidence=evidence,
                                               placement=option.placement, option_id=option.option_id)
        if option_terms.review_reason:
            reasons.append("fixed option finance needs review: " + option_terms.review_reason)
            continue
        if request.objective == "net_value" and option_terms.net_per_outcome_usd is None:
            reasons.append("fixed option lacks supported contribution terms")
            continue
        if any(t.option_id == option.option_id and not any(
                row.limit_id == t.source_id and row.max_spend_usd == option.price_usd
                for _, rows in current_ad_limits(evidence) for row in rows) for t in metric_intent.scoped_terms):
            reasons.append("fixed option finance does not match reservation price")
            continue
        if audit is not None:
            fact = eligible[option.placement].facts[0]
            margin = option_terms.net_per_outcome_usd
            audit.append({"option_id": option.option_id, "placement": option.placement,
                "price_usd": str(option.price_usd), "historical_delivery_ids": fact.delivery_ids,
                "historical_primary_ids": fact.primary_source_ids, "historical_spend_usd": str(fact.spend_usd),
                "confirmed_outcomes": fact.qualifying_count, "projected_outcomes": option.projected_outcomes,
                "contribution_per_outcome_usd": str(option_terms.contribution_per_outcome_usd) if margin is not None else None,
                "incentive_per_outcome_usd": str(option_terms.incentive_per_outcome_usd or 0),
                "projected_net_value_usd": str(Fraction(option.projected_outcomes) * margin - Fraction(option.price_usd))
                    if margin is not None else None})
        valid.append(option)
    if reasons:
        return (), (), tuple(reasons)
    if len(valid) > 20:
        return (), (), ("too many fixed options for exact enumeration",)
    groups = []
    for group in intent.exclusive_option_groups:
        if len(group.option_ids) < 2 or len(set(group.option_ids)) != len(group.option_ids) or not set(group.option_ids) <= seen_ids:
            return (), (), ("exclusive option group has invalid option IDs",)
        if not ((group.declared and group.authority.source_id == request.source.source_id
                 and supported_citation(evidence, group.authority.source_id, group.authority.quote))
                or _source_quote(evidence, group.authority, group.option_ids)):
            return (), (), ("exclusive option group lacks validated source authority",)
        groups.append(set(group.option_ids))
    best: tuple[Fraction, Decimal, tuple[str, ...], tuple[FixedOption, ...]] | None = None
    for mask in range(1 << len(valid)):
        subset = tuple(option for index, option in enumerate(valid) if mask & (1 << index))
        ids = tuple(option.option_id for option in subset)
        if intent.booking and intent.booking.max_options is not None and len(subset) > intent.booking.max_options:
            continue
        if len({option.placement for option in subset}) != len(subset):
            continue
        if any(len(set(ids) & group) > 1 for group in groups):
            continue
        total = sum_decimal_exact(tuple(option.price_usd for option in subset))
        if total > request.budget_usd:
            continue
        usage = {cap_id: Decimal(0) for cap_id in opening_caps}
        for option in subset:
            for cap_id in incidence.get(option.placement, ()):
                usage[cap_id] = sum_decimal_exact((usage[cap_id], option.price_usd))
        if any(amount > opening_caps[cap_id] for cap_id, amount in usage.items()):
            continue
        if request.objective == "cost_per_outcome":
            volume = sum(option.projected_outcomes for option in subset)
            if not subset or volume == 0:
                continue
            objective = -Fraction(total) / volume
        elif request.objective == "max_confirmed_outcomes":
            if any(option.projected_outcomes is None for option in subset):
                continue
            objective = Fraction(sum(option.projected_outcomes for option in subset))
        else:
            contributions = [resolve_monetary_terms(request, metric_intent, evidence=evidence,
                             placement=o.placement, option_id=o.option_id).net_per_outcome_usd for o in subset]
            if any(value is None for value in contributions):
                continue
            values = [Fraction(o.projected_outcomes) * value - Fraction(o.price_usd)
                      for o, value in zip(subset, contributions)]
            if any(value <= 0 for value in values):
                continue
            objective = sum(values, Fraction(0))
        key = (objective, -Fraction(total), tuple(sorted(ids)))
        if best is None or key[:2] > best[:2] or (key[:2] == best[:2] and key[2] < best[2]):
            best = (objective, -Fraction(total), tuple(sorted(ids)), subset)
    if best is None:
        return (), (), ("no supported feasible fixed option set",)
    chosen = tuple(sorted(best[3], key=lambda option: option.option_id))
    caps = dict(opening_caps)
    debits: list[CapDebit] = []
    balance = request.budget_usd
    for option in chosen:
        balance = _debit(option.placement, option.price_usd, balance, caps, incidence, debits)
    return tuple(Allocation(option.placement, option.price_usd, option.option_id) for option in chosen), tuple(debits), ()


def allocate(evidence: CaseEvidence, selected: SelectedEvidence,
             metric_intent: MetricIntent = MetricIntent(), intent: PlanningIntent = PlanningIntent()) -> Plan:
    """Compute a reconciled rollout. No sample labels or model calls enter this function."""
    request = evidence.request
    _nonnegative(request.budget_usd, "budget")
    if intent.booking is not None:
        b = intent.booking
        current_ids = {row.limit_id for key, rows in current_ad_limits(evidence) for row in rows
                       if row.max_spend_usd is not None and row.max_spend_usd > 0
                       and (b.target is None or b.target.matches(key))
                       and any(s.scope_id == key[0] and s.eligible for s in evidence.scopes)
                       and any(a.ad_id == key[1] and a.ad_source == "campaign" for a in evidence.ads)}
        supplied = {o.authority.source_id for o in intent.fixed_options}
        option_ids = {o.option_id for o in intent.fixed_options}
        exclusion_covers_all = any(set(g.option_ids) == option_ids and g.declared
                                   for g in intent.exclusive_option_groups)
        if (b.mode not in ("divisible", "indivisible") or
                not supported_citation(evidence, b.authority.source_id, b.authority.quote)
                or (b.mode == "indivisible" and (not intent.fixed_options
                    or set(b.option_limit_ids) != current_ids or not current_ids <= supplied
                    or any(b.target is not None and not b.target.matches(o.placement) for o in intent.fixed_options)))
                or (b.mode == "divisible" and intent.fixed_options)
                or (b.mode == "indivisible" and single_option_required(request.question)
                    and b.max_options != 1 and not exclusion_covers_all)
                or (b.max_options is not None and (type(b.max_options) is not int or b.max_options <= 0))):
            return Plan(request.case_id, (), request.budget_usd, (), (),
                        ("booking contract or executable option coverage needs review; no divisible fallback",))
    terms = resolve_monetary_terms(request, metric_intent)
    limits, limit_problems = _active_limits(evidence)
    shared, shared_problems = _active_shared(evidence, intent.shared_caps)
    candidates = _candidate_facts(evidence, selected, metric_intent, limits, limit_problems,
                                  intent.blocked_placements, bool(intent.fixed_options))
    candidates = _apply_constraints(evidence, candidates, intent)
    caps, incidence = _cap_map(evidence, limits, shared)
    reviews = list(shared_problems.values())
    reviews.extend(reason for candidate in candidates for reason in candidate.reasons
                   if "review" in reason or "conflict" in reason or "multiple delivery" in reason or
                   "unit-only" in reason)
    gate = intent.material_gate
    known_sources = {evidence.request.source.source_id, evidence.brief.source.source_id}
    known_sources.update(source.source.source_id for rows in
                         (evidence.scopes, evidence.ads, evidence.deliveries, evidence.outcomes,
                          evidence.secondary, evidence.ad_limits, evidence.comparisons,
                          evidence.video_segments) for source in rows)
    if gate is None:
        reviews.append("material gate judgment missing")
    elif (gate.state not in ("clear", "blocked", "needs_review") or not gate.reason or
          not gate.source_ids or not set(gate.source_ids) <= known_sources):
        reviews.append("material gate judgment lacks valid case evidence IDs")
    elif gate.state != "clear":
        reviews.append("material gate " + gate.state + ": " + gate.reason)
    if any("material gate" in reason for reason in reviews):
        return Plan(request.case_id, (), request.budget_usd, candidates, (),
                    tuple(dict.fromkeys(reviews)))
    affected = {member for row in intent.shared_caps if row.cap_id in shared_problems for member in row.members}
    crossing = _crossed({item.placement: incidence.get(item.placement, ())
                         for item in candidates if item.eligible and item.placement not in affected}, caps)
    if crossing and not intent.fixed_options:
        reviews.append("crossed divisible caps require an exact constrained solver")
        affected.update(crossing)
    fundable = tuple(item for item in candidates if item.placement not in affected)
    option_metrics = []
    if intent.fixed_options:
        allocations, debits, fixed_reviews = _fixed_plan(evidence, fundable, intent, metric_intent, caps, incidence, option_metrics)
        reviews.extend(fixed_reviews)
    else:
        budget = request.budget_usd
        debits_list: list[CapDebit] = []
        allocation_list: list[Allocation] = []
        for candidate in _ordered(request, fundable):
            headroom = min((budget, *(caps[cap_id] for cap_id in incidence.get(candidate.placement, ()))))
            if headroom <= 0:
                continue
            allocation_list.append(Allocation(candidate.placement, headroom))
            budget = _debit(candidate.placement, headroom, budget, caps, incidence, debits_list)
        allocations, debits = tuple(allocation_list), tuple(debits_list)
    total = sum_decimal_exact(tuple(item.amount_usd for item in allocations))
    balance = subtract(request.budget_usd, total)
    if balance < 0 or any(debit.remaining_usd < 0 for debit in debits):
        raise AssertionError("allocation exceeds budget or a cap")
    return Plan(request.case_id, allocations, balance, candidates, debits,
                tuple(dict.fromkeys(reviews)), tuple(option_metrics))


def _apply_constraints(evidence, candidates, intent):
    result = []
    for candidate in candidates:
        reasons = list(candidate.reasons)
        notes = []
        for rule in intent.minimum_counts:
            if not rule.target.matches(candidate.placement):
                continue
            if not minimum_supported(evidence, rule):
                reasons.append("minimum qualifying-count authority needs review")
                continue
            if rule.count_grain != "placement":
                reasons.append("aggregate minimum needs review: verified non-overlap required")
                continue
            fact = candidate.facts[0] if len(candidate.facts) == 1 else None
            count = fact.qualifying_count if fact and fact.qualifying_status == "confirmed" else None
            if rule.condition == "unproven_option":
                applies = unproven_applies(evidence, rule, candidate.placement, candidate.facts)
                if applies is None:
                    if count is not None and count >= rule.minimum:
                        notes.append(f"unproven applicability unresolved, confirmed {count} meets minimum {rule.minimum}")
                    else:
                        reasons.append("unproven applicability needs review: minimum not established")
                    continue
                if not applies:
                    continue
            if rule.target.review_reason:
                reasons.append("mapping needs review: " + rule.target.review_reason)
            elif count is None:
                reasons.append("minimum qualifying count requires a selected confirmed count")
            elif count < rule.minimum:
                reasons.append(f"selected confirmed qualifying count below minimum {rule.minimum}")
        for restriction in intent.restrictions:
            if not restriction.target.matches(candidate.placement):
                continue
            if restriction.target.review_reason:
                reasons.append("mapping needs review: " + restriction.target.review_reason)
                continue
            text = bound_text(evidence, restriction.target, restriction.authority.quote)
            purpose = effective_purpose(restriction.purpose, text)
            fields = SECONDARY_FIELDS if restriction.kind == "secondary_metric_guardrail" else ()
            if (not authority_supported(evidence, restriction.authority, restriction.target, fields=fields) or
                    not purpose_supported(purpose, text, mapped=bool(restriction.target.bindings))):
                reasons.append("restriction authority needs review")
            elif purpose == "current_booking" and restriction.state != "clear":
                reasons.append("placement restriction " + ("blocked" if restriction.state == "blocked" else
                               "needs review") + ": " + restriction.reason)
        result.append(replace(candidate, eligible=not reasons, reasons=tuple(dict.fromkeys(reasons)),
                              diagnostics=tuple(notes)))
    return tuple(result)
