"""Replay worked examples after planning; sample answers never enter plan_case."""

from __future__ import annotations

import csv
import json
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "code"))

from data import DATASET, DatasetReader, read_requests
from evidence import DefinitionJudgment
from main import plan_case
from planning import MaterialGateJudgment, Plan, PlanningIntent


@dataclass(frozen=True)
class ReplayResult:
    case_id: str
    group: str
    placement_amount_balance_match: bool
    array_order_match: bool
    expected: tuple[tuple[str, str, Decimal], ...]
    actual: tuple[tuple[str, str, Decimal], ...]
    expected_balance: Decimal
    actual_balance: Decimal


def _sample_judgments(reader: DatasetReader, request) -> tuple[DefinitionJudgment, ...]:
    """Injected example interpretation; no allocation labels are consulted."""
    evidence = reader.load_case(request)
    definitions = {row.measurement_definition for row in evidence.outcomes
                   if row.event == request.success_event and row.stage == "outcome"}
    return tuple(DefinitionJudgment(evidence.brief.sha256, definition, "matching", repr(definition),
                                    0, "worked-example fixture: treat exact event reports as qualifying")
                 for definition in sorted(definitions, key=repr))


def plan_examples() -> dict[str, Plan]:
    requests = read_requests(DATASET / "sample_marketing_requests.csv")
    plans: dict[str, Plan] = {}
    with DatasetReader() as reader:
        for request in requests:
            plans[request.case_id] = plan_case(request, reader,
                                               definition_judgments=_sample_judgments(reader, request),
                                               planning_intent=PlanningIntent(material_gate=MaterialGateJudgment(
                                                   "clear", "worked-example fixture: no additional material blocker",
                                                   (request.case_id,))))
    return plans


def replay() -> tuple[ReplayResult, ...]:
    plans = plan_examples()  # Complete production planning before opening the answer file.
    with (DATASET / "sample_output.csv").open(encoding="utf-8", newline="") as stream:
        expected_rows = {row["case_id"]: row for row in csv.DictReader(stream)}
    if set(plans) != set(expected_rows):
        raise ValueError("sample request and answer case coverage differ")
    ids = sorted(plans)
    boundary = len(ids) - 10
    results: list[ReplayResult] = []
    for index, case_id in enumerate(ids):
        row, plan = expected_rows[case_id], plans[case_id]
        expected = tuple((item["scope"]["scope_id"], item["ad_variant_id"],
                          Decimal(str(item["allocation_usd"])))
                         for item in json.loads(row["allocations_json"]))
        actual = tuple((*item.placement, item.amount_usd) for item in plan.allocations)
        expected_balance = Decimal(row["unallocated_budget_usd"])
        same_set = sorted(expected) == sorted(actual)
        same_balance = expected_balance == plan.unallocated_budget_usd
        results.append(ReplayResult(case_id, "development regression examples already seen" if index < boundary
                                    else "remaining regression examples already seen", same_set and same_balance,
                                    expected == actual, expected, actual, expected_balance,
                                    plan.unallocated_budget_usd))
    return tuple(results)


def main() -> None:
    results = replay()
    for group in dict.fromkeys(item.group for item in results):
        subset = [item for item in results if item.group == group]
        print(f"{group}: {sum(item.placement_amount_balance_match for item in subset)}/{len(subset)} "
              f"placement/amount/balance; {sum(item.array_order_match for item in subset)}/{len(subset)} array order")
        for item in subset:
            if not item.placement_amount_balance_match or not item.array_order_match:
                print(f"  {item.case_id}: expected={item.expected} balance={item.expected_balance}; "
                      f"actual={item.actual} balance={item.actual_balance}")


if __name__ == "__main__":
    main()
