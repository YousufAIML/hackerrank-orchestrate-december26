"""Code-owned, delivery-scoped facts for visible completed comparisons."""

from __future__ import annotations

from dataclasses import dataclass

from data import CaseEvidence, visible_assignments
from evidence import SelectedEvidence
from metrics import MetricIntent, compute_metrics, display_half_even


@dataclass(frozen=True)
class ArmFact:
    arm_id: str
    delivery_id: str
    primary_status: str
    primary_value: str | None
    secondary_status: str
    secondary_value: str | None
    meets_limit: bool | None
    outcome_source_ids: tuple[str, ...]
    secondary_source_ids: tuple[str, ...]
    scope_id: str
    ad_id: str


@dataclass(frozen=True)
class ComparisonFact:
    comparison_id: str
    arms: tuple[ArmFact, ...]
    changed_elements: tuple[str, ...]
    held_fixed: tuple[str, ...]
    state: str
    reason: str


def comparison_facts(evidence: CaseEvidence, selected: SelectedEvidence,
                     metric_intent: MetricIntent) -> tuple[ComparisonFact, ...]:
    by_delivery = {item.delivery.delivery_id: item for item in selected.deliveries}
    groups: dict[str, list] = {}
    for assignment in visible_assignments(evidence):
        groups.setdefault(assignment.arm.comparison_id, []).append(assignment)
    results = []
    for comparison_id, assignments in sorted(groups.items()):
        rows = [a.arm for a in assignments]
        arms = []
        for row in rows:
            chosen = by_delivery.get(row.delivery_id)
            if chosen is None:
                continue
            facts = compute_metrics(chosen, evidence.request, metric_intent, evidence=evidence)
            arms.append(ArmFact(row.arm_id, row.delivery_id, facts.primary_status,
                                str(display_half_even(facts.primary_value)) if facts.primary_value is not None else None,
                                facts.secondary_status,
                                str(display_half_even(facts.secondary_pct)) if facts.secondary_pct is not None else None,
                                facts.secondary_meets_limit, facts.primary_source_ids,
                                facts.secondary_source_ids, chosen.delivery.scope_id, chosen.delivery.ad_id))
        complete = (assignments[0].complete and len(arms) == len(rows) and
                    all(arm.primary_status == "confirmed" and arm.secondary_status == "confirmed"
                        for arm in arms))
        results.append(ComparisonFact(comparison_id, tuple(arms),
                                      tuple(dict.fromkeys(row.changed_element for row in rows if row.changed_element)),
                                      tuple(dict.fromkeys(row.held_fixed for row in rows if row.held_fixed)),
                                      "computed" if complete else "needs_review",
                                      "delivery-scoped arm facts; no causal attribution" if complete else
                                      "arms or confirmed local facts incomplete; no pooled or causal claim"))
    return tuple(results)
