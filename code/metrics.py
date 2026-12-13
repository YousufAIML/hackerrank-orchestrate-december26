"""Exact observed metrics and conservative pooling; no spend decisions."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from data import CaseEvidence, Request, current_ad_limits
from evidence import SelectedDelivery


MetricStatus = Literal["confirmed", "pending", "unavailable"]
ReviewState = Literal["ready", "needs_review"]


def exact(value: Decimal | Fraction | int) -> Fraction:
    if isinstance(value, float):
        raise TypeError("binary float is not an exact metric input")
    return Fraction(value)


def display_half_even(value: Decimal | Fraction | int | None, places: int = 2) -> Decimal | None:
    """Round an exact rational at the display boundary, including exact ties."""
    if value is None:
        return None
    if not isinstance(places, int) or not 0 <= places <= 18:
        raise ValueError("places must be an integer between 0 and 18")
    ratio = exact(value)
    scaled = abs(ratio) * 10 ** places
    whole, remainder = divmod(scaled.numerator, scaled.denominator)
    if 2 * remainder > scaled.denominator or (2 * remainder == scaled.denominator and whole % 2):
        whole += 1
    signed = -whole if ratio < 0 else whole
    digits = tuple(int(digit) for digit in str(abs(signed)))
    return Decimal((int(signed < 0), digits, -places))


def sum_decimal_exact(values: tuple[Decimal, ...]) -> Decimal:
    """Add finite Decimals using integer coefficients, independent of Decimal context."""
    if not values:
        return Decimal(0)
    if any(not isinstance(value, Decimal) or not value.is_finite() for value in values):
        raise ValueError("spend operands must be finite Decimal values")
    exponent = min(value.as_tuple().exponent for value in values)
    total = 0
    for value in values:
        parts = value.as_tuple()
        coefficient = int("".join(map(str, parts.digits)))
        total += (-1 if parts.sign else 1) * coefficient * 10 ** (parts.exponent - exponent)
    return Decimal((int(total < 0), tuple(int(d) for d in str(abs(total))), exponent))


@dataclass(frozen=True)
class ScopedMoney:
    placement: tuple[str, str]
    kind: str
    value_usd: Decimal
    source_id: str
    quote: str
    option_id: str | None = None


@dataclass(frozen=True)
class MetricIntent:
    """Any signed contribution term supplied as structured interpretation."""

    contribution_per_outcome_usd: Decimal | None = None
    incentive_per_outcome_usd: Decimal | None = None
    scoped_terms: tuple[ScopedMoney, ...] = ()

    def __post_init__(self) -> None:
        for amount in (self.contribution_per_outcome_usd, self.incentive_per_outcome_usd):
            if amount is not None and (not isinstance(amount, Decimal) or not amount.is_finite()):
                raise ValueError("injected monetary terms must be finite Decimal values")


@dataclass(frozen=True)
class MonetaryTerms:
    contribution_per_outcome_usd: Decimal | None
    incentive_per_outcome_usd: Decimal | None
    review_reason: str | None

    @property
    def net_per_outcome_usd(self) -> Fraction | None:
        if self.review_reason is not None or self.contribution_per_outcome_usd is None:
            return None
        return exact(self.contribution_per_outcome_usd) - exact(self.incentive_per_outcome_usd or 0)


def _per_outcome_quoted(quote, value, kind=None):
    import re
    prefix = rf"\b{re.escape(kind)}\b[^.;$]{{0,80}}" if kind else ""
    return any(Decimal(n.replace(",", "")) == value for n in re.findall(
        prefix + r"(?:\$\s*|\bUSD\s+)([\d,]+(?:\.\d+)?)\s+per\s+(?:(?:qualifying|retained|eligible)\s+)?"
        r"(?:order|outcome|unit)\b", quote, re.I))


def signed_finance(reason):
    import re
    return bool(reason and re.search(r"\b(?:signed|approved|authorized|authorised)\b", reason, re.I)
                and not re.search(r"\b(?:unsigned|unapproved|draft|proposal)\b|\bnot\s+(?:signed|approved)",
                                  reason, re.I))


def resolve_monetary_terms(request: Request, intent: MetricIntent, *, evidence=None,
                           placement=None, option_id=None) -> MonetaryTerms:
    """Use CSV values first; injected terms fill blanks and never override conflicts."""
    conflicts = []
    chosen = {}
    for kind in ("contribution", "incentive"):
        applicable = [t for t in intent.scoped_terms if t.kind == kind and t.placement == placement
                      and (t.option_id is None or t.option_id == option_id)]
        specific = [t for t in applicable if t.option_id is not None]
        if specific:
            applicable = specific
        if applicable and evidence is None:
            conflicts.append("scoped monetary terms lack independent evidence")
        for term in applicable:
            current = [row for key, rows in current_ad_limits(evidence) for row in rows
                       if key == placement and row.limit_id == term.source_id] if evidence else []
            if (len(current) != 1 or not term.quote or term.quote not in (current[0].reason or "")
                    or not signed_finance(current[0].reason)
                    or not _per_outcome_quoted(term.quote, term.value_usd, term.kind)):
                conflicts.append("scoped monetary term has unsupported current source")
        if len({t.value_usd for t in applicable}) > 1:
            conflicts.append("conflicting scoped monetary terms")
        if applicable:
            chosen[kind] = applicable[0].value_usd
    local = MetricIntent(chosen.get("contribution", intent.contribution_per_outcome_usd),
                         chosen.get("incentive", intent.incentive_per_outcome_usd))
    intent = local
    if (intent.contribution_per_outcome_usd is not None and request.outcome_value_usd is not None
            and intent.contribution_per_outcome_usd != request.outcome_value_usd):
        conflicts.append("contribution conflicts with populated request outcome_value_usd")
    if (intent.incentive_per_outcome_usd is not None and request.incentive_cost_usd is not None
            and intent.incentive_per_outcome_usd != request.incentive_cost_usd):
        conflicts.append("incentive conflicts with populated request incentive_cost_usd")
    return MonetaryTerms(
        request.outcome_value_usd if request.outcome_value_usd is not None else intent.contribution_per_outcome_usd,
        request.incentive_cost_usd if request.incentive_cost_usd is not None else intent.incentive_per_outcome_usd,
        "; ".join(conflicts) or None,
    )


@dataclass(frozen=True)
class MetricFacts:
    delivery_ids: tuple[str, ...]
    primary_source_ids: tuple[str, ...]
    secondary_source_ids: tuple[str, ...]
    spend_usd: Decimal
    qualifying_count: int | None
    qualifying_status: MetricStatus
    primary_value: Fraction | None
    primary_status: MetricStatus
    cost_per_outcome_usd: Fraction | None
    qualifying_yield_per_usd: Fraction | None
    net_contribution_usd: Fraction | None
    secondary_numerator: int | None
    secondary_denominator: int | None
    secondary_pct: Fraction | None
    secondary_status: MetricStatus
    secondary_meets_limit: bool | None
    secondary_funding_gate: bool
    review_state: ReviewState = "ready"
    review_reason: str | None = None


def _limit_pass(value: Fraction, operator: str, limit: Fraction) -> bool:
    if operator == "<=":
        return value <= limit
    if operator == ">=":
        return value >= limit
    if operator == "<":
        return value < limit
    if operator == ">":
        return value > limit
    raise ValueError(f"unsupported secondary operator: {operator}")


def _facts(request: Request, intent: MetricIntent, delivery_ids: tuple[str, ...],
           primary_ids: tuple[str, ...], secondary_ids: tuple[str, ...], spend: Decimal,
           count: int | None, qualifying_status: MetricStatus,
           numerator: int | None, denominator: int | None,
           secondary_status: MetricStatus, terms=None) -> MetricFacts:
    if count is not None and count < 0:
        raise ValueError("negative qualifying count")
    if numerator is not None and numerator < 0 or denominator is not None and denominator < 0:
        raise ValueError("negative secondary operand")
    if spend < 0:
        raise ValueError("negative observed spend")
    cpo = Fraction(spend) / count if count is not None and count > 0 else None
    yield_rate = Fraction(count, 1) / Fraction(spend) if count is not None and spend > 0 else None
    terms = terms or resolve_monetary_terms(request, intent)
    review_reason = terms.review_reason
    net_per_outcome = terms.net_per_outcome_usd
    net = (Fraction(count) * net_per_outcome - Fraction(spend)
           if count is not None and net_per_outcome is not None else None)
    if request.objective == "cost_per_outcome":
        primary = cpo
    elif request.objective == "max_confirmed_outcomes":
        primary = Fraction(count) if count is not None else None
    elif request.objective == "net_value":
        primary = net
    else:
        raise ValueError(f"unsupported objective: {request.objective}")
    if review_reason is not None:
        primary = None
    primary_status: MetricStatus = "unavailable" if review_reason is not None else (
        qualifying_status if primary is not None else
        "pending" if qualifying_status == "pending" else "unavailable")
    secondary_pct = (Fraction(100 * numerator, denominator)
                     if secondary_status == "confirmed" and numerator is not None
                     and denominator is not None and denominator > 0 else None)
    if secondary_status == "confirmed" and secondary_pct is None:
        secondary_status = "unavailable"
    meets = (_limit_pass(secondary_pct, request.secondary_operator, Fraction(request.secondary_limit_pct))
             if secondary_pct is not None else None)
    return MetricFacts(delivery_ids, primary_ids, secondary_ids, spend, count, qualifying_status,
                       primary, primary_status, cpo, yield_rate, net, numerator, denominator,
                       secondary_pct, secondary_status, meets,
                       secondary_status == "confirmed" and meets is True and review_reason is None,
                       "needs_review" if review_reason is not None else "ready",
                       review_reason)


def compute_metrics(selected: SelectedDelivery, request: Request,
                    intent: MetricIntent = MetricIntent(), *, evidence=None) -> MetricFacts:
    if selected.primary.delivery_id != selected.delivery.delivery_id or selected.secondary.delivery_id != selected.delivery.delivery_id:
        raise ValueError("selection and delivery lineage differ")
    primary = selected.primary.report
    secondary = selected.secondary.report
    if primary is not None and primary.delivery_id != selected.delivery.delivery_id:
        raise ValueError("primary report belongs to another delivery")
    if secondary is not None and secondary.delivery_id != selected.delivery.delivery_id:
        raise ValueError("secondary report belongs to another delivery")
    count = primary.count if primary is not None else None
    if primary is None:
        qualifying_status: MetricStatus = "unavailable"
    else:
        qualifying_status = "pending" if count is None else "confirmed"
    numerator = secondary.numerator if secondary is not None else None
    denominator = secondary.denominator if secondary is not None else None
    if secondary is None:
        secondary_status: MetricStatus = "unavailable"
    elif numerator is None or denominator is None:
        secondary_status = "pending"
    elif denominator == 0:
        secondary_status = "unavailable"
    else:
        secondary_status = "confirmed"
    return _facts(request, intent, (selected.delivery.delivery_id,),
                  (primary.report_id,) if primary is not None else (),
                  (secondary.report_id,) if secondary is not None else (),
                  selected.delivery.spend_usd, count, qualifying_status,
                  numerator, denominator, secondary_status,
                  resolve_monetary_terms(request, intent, evidence=evidence,
                    placement=(selected.delivery.scope_id, selected.delivery.ad_id)))


@dataclass(frozen=True)
class PoolAuthority:
    """Injected assertion that delivery cohorts do not overlap."""

    non_overlapping: bool
    reason: str
    source_ids: tuple[str, ...]
    allow_cross_scope: bool = False

    def __post_init__(self) -> None:
        if type(self.non_overlapping) is not bool or type(self.allow_cross_scope) is not bool:
            raise ValueError("pooling flags must be boolean")
        if not isinstance(self.reason, str) or not self.reason:
            raise ValueError("pooling authority needs a reason")
        if not isinstance(self.source_ids, tuple) or not all(isinstance(source_id, str) and source_id
                                                             for source_id in self.source_ids):
            raise ValueError("pooling authority source IDs must be nonempty text")


@dataclass(frozen=True)
class PoolResult:
    delivery_facts: tuple[MetricFacts, ...]
    pooled: MetricFacts | None
    status: Literal["pooled", "needs_review"]
    review_reason: str | None


def pool_metrics(selected: tuple[SelectedDelivery, ...], request: Request,
                 evidence: CaseEvidence, authority: PoolAuthority | None = None,
                 intent: MetricIntent = MetricIntent()) -> PoolResult:
    """Keep local facts separate until a verifiable disjoint-cohort proof exists."""
    facts = tuple(compute_metrics(item, request, intent) for item in selected)
    def review(reason: str) -> PoolResult:
        return PoolResult(facts, None, "needs_review", reason)

    if len(selected) < 2 or len({item.delivery.delivery_id for item in selected}) != len(selected):
        return review("pool needs at least two distinct deliveries")
    if evidence.request.case_id != request.case_id:
        return review("case evidence does not belong to the request")
    loaded = {item.delivery_id: item for item in evidence.deliveries}
    if any(loaded.get(item.delivery.delivery_id) != item.delivery for item in selected):
        return review("delivery is absent from case evidence")
    if authority is None or not authority.non_overlapping or not authority.source_ids:
        return review("non-overlap authority is missing")
    sources = {item.source.source_id for group in (evidence.scopes, evidence.deliveries,
               evidence.outcomes, evidence.secondary, evidence.comparisons) for item in group}
    unknown = set(authority.source_ids) - sources
    if unknown:
        return review("non-overlap citation absent from case evidence: " + ", ".join(sorted(unknown)))
    if len({item.delivery.ad_id for item in selected}) != 1:
        return review("different ads require separate delivery facts")
    if not authority.allow_cross_scope and len({item.delivery.scope_id for item in selected}) != 1:
        return review("cross-scope pooling lacks authority")
    if any(item.primary.state != "selected" or item.secondary.state != "selected" for item in selected):
        return review("unselected report prevents pooling")
    if len({item.primary.series_key for item in selected}) != 1:
        return review("primary report series differ")
    if len({item.secondary.series_key for item in selected}) != 1:
        return review("secondary review windows differ")
    return review("cited records do not provide machine-verifiable non-overlap proof")
