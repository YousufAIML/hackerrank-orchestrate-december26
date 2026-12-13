"""Reconcile every persisted provider attempt, including rejected outputs."""
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from model import PRICES

# Official Standard short-context rates verified 2026-12-13:
# https://developers.openai.com/api/docs/pricing
CACHE_WRITE_RATES = {
    'gpt-6.1-terra': (Decimal('1.25'), Decimal('2.50')),
    'gpt-6.2-sol': (Decimal('2.50'), Decimal('5.00')),
    'gpt-6.3-astra': (Decimal('10.00'), Decimal('20.00')),
}


def complete_attempt_cost(model, usage):
    """Price every token component, requiring explicit retention for written tokens."""
    if model not in PRICES or model not in CACHE_WRITE_RATES:
        return None
    details = usage.get('input_tokens_details') or {}
    values = [usage.get('input_tokens'), usage.get('output_tokens'),
              details.get('cached_tokens'), details.get('cache_write_tokens')]
    if not all(type(value) is int and value >= 0 for value in values):
        return None
    inp, out, cached, written = values
    if inp > 272000 or cached + written > inp:
        return None
    retention = details.get('cache_write_tokens_details') or {}
    short, long = retention.get('ttl_30m_tokens', 0), retention.get('ttl_12h_tokens', 0)
    if any(type(value) is not int or value < 0 for value in (short, long)) or short + long != written:
        return None
    ordinary_rate, cached_rate, output_rate = PRICES[model]
    short_rate, long_rate = CACHE_WRITE_RATES[model]
    return ((inp - cached - written) * ordinary_rate + cached * cached_rate
            + out * output_rate + short * short_rate + long * long_rate) / 1000000


def summarize_attempts(path: Path, case_count: int) -> dict:
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
    starts = {e["attempt_id"]: e for e in events if e["event"] == "attempt_started"}
    receipts = {e["attempt_id"]: e for e in events if e["event"] == "attempt_received"}
    ends = {e["attempt_id"]: e for e in events if e["event"] in ("attempt_validated", "attempt_failed")}
    groups = defaultdict(lambda: {"attempts": 0, "validated": 0, "failed": 0,
        "input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
        "cached_input_tokens": 0, "cache_write_tokens": 0, "usage_missing": 0,
        "priced_component_excluding_cache_writes_usd": Decimal(0)})
    details = []
    for attempt_id, start in starts.items():
        receipt, end = receipts.get(attempt_id), ends.get(attempt_id)
        usage = receipt.get("usage", {}) if receipt else {}
        inp = usage.get("input_tokens")
        out = usage.get("output_tokens")
        input_details = usage.get("input_tokens_details") or {}
        cached = input_details.get("cached_tokens")
        written = input_details.get("cache_write_tokens")
        reasoning = (usage.get("output_tokens_details") or {}).get("reasoning_tokens")
        group = groups[(start["model"], start["role"])]
        group["attempts"] += 1
        group["validated" if end and end["event"] == "attempt_validated" else "failed"] += 1
        missing = receipt is None or receipt.get("usage_state") != "available"
        group["usage_missing"] += int(missing)
        for field, value in (("input_tokens", inp), ("output_tokens", out),
                             ("reasoning_tokens", reasoning), ("cached_input_tokens", cached),
                             ("cache_write_tokens", written)):
            if type(value) is int and value >= 0:
                group[field] += value
        priced = None
        if all(type(x) is int for x in (inp, out, cached, written)) and start["model"] in PRICES:
            ordinary, cached_rate, output_rate = PRICES[start["model"]]
            priced = ((inp - cached - written) * ordinary + cached * cached_rate + out * output_rate) / 1_000_000
            group["priced_component_excluding_cache_writes_usd"] += priced
        full_cost = complete_attempt_cost(start['model'], usage)
        details.append({"attempt_id": attempt_id, "model": start["model"], "role": start["role"],
            "status": end["event"] if end else "incomplete", "error": end.get("error") if end else None,
            "usage": usage, "usage_missing": missing,
            "priced_component_excluding_cache_writes_usd": str(priced) if priced is not None else None,
            "estimated_cost_usd": str(full_cost) if full_cost is not None else None})
    rows = []
    for (model, role), group in sorted(groups.items()):
        costs = [item['estimated_cost_usd'] for item in details if item['model'] == model and item['role'] == role]
        rows.append({"model": model, "role": role, **{k: str(v) if isinstance(v, Decimal) else v
            for k, v in group.items()}, 'estimated_cost_usd':
            str(sum((Decimal(value) for value in costs), Decimal(0))) if all(value is not None for value in costs) else None})
    totals = {key: sum(row[key] for row in rows) for key in ("attempts", "validated", "failed",
        "input_tokens", "output_tokens", "reasoning_tokens", "cached_input_tokens", "cache_write_tokens",
        "usage_missing")}
    totals["total_tokens"] = totals["input_tokens"] + totals["output_tokens"]
    totals["average_tokens_per_request"] = str(Decimal(totals["total_tokens"]) / case_count) if case_count else None
    totals["priced_component_excluding_cache_writes_usd"] = str(sum(
        (Decimal(row["priced_component_excluding_cache_writes_usd"]) for row in rows), Decimal(0)))
    complete = all(item['estimated_cost_usd'] is not None for item in details)
    totals['estimated_cost_usd'] = str(sum((Decimal(item['estimated_cost_usd']) for item in details), Decimal(0))) if complete else None
    totals['known_priced_cost_usd'] = str(sum((Decimal(item['estimated_cost_usd']) for item in details
                                             if item['estimated_cost_usd'] is not None), Decimal(0)))
    totals['unpriced_attempts'] = sum(item['estimated_cost_usd'] is None for item in details)
    totals['estimated_cost_per_request_usd'] = str(Decimal(totals['estimated_cost_usd']) / case_count) if complete and case_count else None
    return {"totals": totals, "per_model_role": rows, "attempts": details,
        "cost_complete": complete,
        "cost_limitation": 'None for recorded Standard token components; excludes taxes and account adjustments.' if complete else
            'At least one attempt lacks usage, verified rates, or cache retention detail; full cost is unknown.',
        'pricing_source': 'https://developers.openai.com/api/docs/pricing',
        'pricing_verified_on': '2026-12-13'}


def markdown_usage(report: dict, request_count: int) -> str:
    total = report["totals"]
    lines = ["# Provider usage", "", f"Requests: {request_count}",
             f"Attempts: {total['attempts']} (validated {total['validated']}, failed {total['failed']})",
             f"Input tokens: {total['input_tokens']}; output tokens: {total['output_tokens']}; "
             f"total: {total['total_tokens']}; average per request: {total['average_tokens_per_request']}",
             f"Reasoning tokens within output: {total['reasoning_tokens']}; provider cached input: "
             f"{total['cached_input_tokens']}; cache-write input: {total['cache_write_tokens']}",
             f"Attempts with missing usage: {total['usage_missing']}", "",
             "| Model | Role | Attempts | Input | Output | Reasoning | Cached | Cache-write | Cost USD |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for row in report["per_model_role"]:
        lines.append("| " + " | ".join(str(row[k]) for k in ("model", "role", "attempts",
            "input_tokens", "output_tokens", "reasoning_tokens", "cached_input_tokens",
            "cache_write_tokens", "estimated_cost_usd")) + " |")
    lines += ["", "Configured-rate priced component excluding cache writes: USD " +
              total["priced_component_excluding_cache_writes_usd"],
              ("Estimated complete recorded token cost: USD " + total['estimated_cost_usd'] +
               "; per request: USD " + str(total['estimated_cost_per_request_usd']) if report['cost_complete'] else
               "Complete cost: unavailable. " + report["cost_limitation"]),
              "Known priced attempts including cache writes: USD " + total['known_priced_cost_usd'] +
              "; unpriced attempts: " + str(total['unpriced_attempts']) + ".",
              "Rates: https://developers.openai.com/api/docs/pricing (verified 2026-12-13).",
              "Reasoning tokens are counted within output, not twice.", ""]
    return "\n".join(lines)
