"""Numerical statements are rendered from bound facts; models select IDs only."""
from model import ModelCallError, validate_schema
from model_prompts import SCHEMAS


def _reason_fact(reason):
    """Code-owned reason vocabulary; model-written reason text stays in diagnostics."""
    categories = (("ambiguous", "record mapping needs review"),
        ("mapping", "record mapping needs review"),
        ("semantic mapping", "record mapping needs review"),
        ("selected confirmed qualifying count below", "confirmed count is below the sourced minimum"),
        ("minimum", "a sourced minimum count is not established"),
        ("aggregate minimum", "aggregate counts lack verified non-overlap"),
        ("no usable confirmed primary", "usable confirmed primary evidence is absent"),
        ("confirmed passing secondary", "a confirmed passing secondary result is absent"),
        ("primary snapshot", "primary report selection needs review"),
        ("secondary snapshot", "secondary report selection needs review"),
        ("placement restriction", "a current-booking restriction is unresolved or failed"),
        ("material gate", "case authorization is unresolved or blocked"),
        ("multiple delivery", "multiple histories lack verified non-overlap"),
        ("scope is not", "the scope is not eligible"),
        ("ad is not", "the ad is not a served client variant"),
        ("nonpositive", "incremental net contribution is nonpositive"),
        ("zero", "remaining capacity is zero or invalid"),
        ("unit-only", "unit-only capacity has no authorized dollar conversion"),
        ("crossed", "crossed divisible caps remain unsupported"))
    return next((text for prefix, text in categories if reason.startswith(prefix)),
                "an additional allocation constraint requires review")


def rationale_facts(ledger):
    facts = {"budget": f"Budget: ${ledger['budget_usd']}.",
             "balance": f"Unallocated budget: ${ledger['unallocated_budget_usd']}."}
    required = ["budget", "balance"]
    funded = {(item["scope_id"], item["ad_id"]) for item in ledger["allocations"]}
    for item in ledger["allocations"]:
        key = "allocation:" + item["scope_id"] + ":" + item["ad_id"]
        facts[key] = f"{item['scope_id']}/{item['ad_id']} allocation: ${item['amount_usd']}."
        required.append(key)
    for item in ledger["candidates"]:
        held = item.get("eligible") is False
        if not held and (item["scope_id"], item["ad_id"]) not in funded:
            key = f"not_funded:{item['scope_id']}:{item['ad_id']}"
            facts[key] = (f"{item['scope_id']}/{item['ad_id']}: no allocation after objective ranking, "
                          "budget and applicable constraints.")
            required.append(key)
        if held:
            for index, reason in enumerate(item.get("reasons", ())):
                key = f"hold:{item['scope_id']}:{item['ad_id']}:{index}"
                facts[key] = f"Hold {item['scope_id']}/{item['ad_id']}: {_reason_fact(reason)}."
                required.append(key)
        for index, value in enumerate(item["facts"]):
            key = f"metric:{item['scope_id']}:{item['ad_id']}:{index}"
            prefix = f"{item['scope_id']}/{item['ad_id']} ({','.join(value['delivery_ids'])})"
            primary = value['primary_display'] if value['primary_display'] is not None else "unavailable"
            secondary = value['secondary_display_pct'] + "%" if value['secondary_display_pct'] is not None else "unavailable"
            primary_refs = ",".join(value.get("primary_source_ids", ())) or "no selected primary report"
            secondary_refs = ",".join(value.get("secondary_source_ids", ())) or "no selected secondary report"
            facts[key + ":primary"] = (f"{prefix} {ledger['objective']}: {primary} "
                                       f"[{value['primary_status']}; {primary_refs}].")
            if "qualifying_count" in value:
                count = value["qualifying_count"] if value["qualifying_count"] is not None else "unavailable"
                facts[key + ":primary"] += f" Qualifying outcome count: {count}."
            facts[key + ":secondary"] = (f"{prefix} {ledger['secondary_metric']}: "
                                         f"{secondary} [{value['secondary_status']}; {secondary_refs}].")
            if "secondary_meets_limit" in value:
                facts[key + ":gate"] = (f"{prefix} secondary funding check: "
                    f"{ledger['secondary_operator']} {ledger['secondary_limit_pct']}%; "
                    f"meets_limit={value['secondary_meets_limit']}.")
            if held or (item["scope_id"], item["ad_id"]) in funded:
                required.extend([key + ":primary", key + ":secondary"])
                if key + ":gate" in facts:
                    required.append(key + ":gate")
    for item in ledger.get("option_metrics", ()):
        key = "option:" + item["option_id"]
        facts[key] = (f"Option {item['option_id']} for {'/'.join(item['placement'])}: "
            f"price USD {item['price_usd']}, historical confirmed outcomes {item['confirmed_outcomes']} "
            f"on spend USD {item['historical_spend_usd']}; projected whole outcomes {item['projected_outcomes']}.")
        if item["projected_net_value_usd"] is not None:
            facts[key] += f" Projected net value USD {item['projected_net_value_usd']}."
        required.append(key)
    for index, reason in enumerate(ledger.get("review_reasons", ())):
        key = f"plan_hold:{index}"
        facts[key] = "Allocation constraint: " + _reason_fact(reason) + "."
        required.append(key)
    return facts, required


def validate_rationale(value, ledger):
    validate_schema(value, SCHEMAS["rationale"])
    ids = value["fact_ids"]
    if (len(set(ids)) != len(ids) or not set(ids) <= set(ledger["rationale_facts"]) or
            not set(ledger["required_fact_ids"]) <= set(ids)):
        raise ModelCallError("rationale must select supported fact IDs and all required facts")


def render_rationale(value, ledger):
    validate_rationale(value, ledger)
    return " ".join(ledger["rationale_facts"][key] for key in value["fact_ids"])
