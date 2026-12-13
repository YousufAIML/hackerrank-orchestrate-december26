"""Generate a read-only profile of the supplied requests, SQLite data, and worked plans."""

import argparse
import csv
import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DATABASES = {
    "case_scopes": "scope_id",
    "ads": "ad_id",
    "delivery_report": "delivery_id",
    "outcome_reports": "report_id",
    "secondary_reports": "report_id",
    "ad_limits": "limit_id",
    "ab_tests": "comparison_id",
    "video_segment_metrics": "segment_report_id",
}
QUESTION_TYPES = (
    ("Bounded partial audit", r"best- and worst-case|worst-case rate",
     "Yes — best and worst rates and remaining allowable failures"),
    ("Signed contribution and full-budget economics", r"signed contribution|project whole qualifying outcomes|larger positive contribution",
     "Yes — per-unit contribution, incentives, media cost, or whole-outcome projections"),
    ("Fixed booking outcome forecast", r"fixed (?:booking|media|reservations|quotes)|signed (?:block|booking windows)|reserved amount|book at most one complete block|block expected to support|booked amounts",
     "Yes — projected qualifying counts at quoted amounts and whole-block selection"),
    ("Priced or time-boxed test after rollout", r"separate test slot|price the test|price the .{0,35}experiment|result deadline|signed timeline|signed test inventory|approved slot quotes",
     "Yes — arm cost and fees, remaining test balance, or delivery plus reporting time"),
    ("Shared cap and future creative test", r"shared cap covers|how much can go into next week|how many dollars can go into next week",
     "Yes — shared or revised cap and remaining dollars across variants"),
    ("Minimum evidence before authorizing spend", r"^can we commit the last|require at least \d+ confirmed outcomes",
     "Yes — qualifying count against the request's explicit minimum"),
    ("Zero-result follow-up gate", r"^the client asks whether to revise|only if .{0,60}settled count of zero",
     "No — the extra trigger is a settled-zero status check"),
    ("Peer or archive benchmark", r"^a past campaign report looks stronger|^can we use .{0,50}set an engagement target",
     "Some — recompute the benchmark rate where the counts and windows support it"),
    ("Funnel versus qualifying outcome", r"^the client asks why .+final result disagree",
     "Some — show the upstream and qualifying counts and the reason for the gap"),
    ("Reconcile attribution or report versions", r"^the latest performance deck credits|newer result than .{0,60}signed|reconcile the assignment audit|assigned-arm readout|two delivery blocks behind",
     "Some — rebuild qualifying totals or matched-arm results from the underlying records"),
    ("Additional audience, source, or safety gates", r"source audit|practice.organization audit|practice workspace quality floor|audience audit|first.attempt routing|minimum share of relevant companies|delivered guides pass",
     "Yes — rates and counts for the additional eligibility gates"),
    ("Creative clearance, served media, or new brief",
     r"^which existing ad can we fund|trafficking|placement (?:handoff|approval|note|review)|"
     r"actual (?:product image|delivered message|clips|footage)|"
     r"(?:served|delivered|playback) (?:cut|opening|window|safety artwork|playback windows)|"
     r"inventory (?:note|requirement|handoff|reservation)|production (?:rule|note|clearance|sign.off)|"
     r"signed (?:creative|render|placement)|new still.image ad|media review|booked under the latest|"
     r"current placement handoff|panchvati, nashik|pickup availability note|current sign.off.*artwork|"
     r"inventory.approved product card|video viewers received|portion that actually ran|compare the copy and artwork",
     "Some — served-window metrics and arm results where requested"),
    ("Completed A/B result and what can carry forward", r"^review the a/b report|^the account team credits a single|completed comparison|challenger result|what did the comparison actually establish|reconstruct the opening.line experiment|which part of the gain can be carried|telugu version",
     "Yes — arm counts and rates, including lift or a pooled result where requested"),
    ("Market split with a draft comparison", r"^how should we split .{0,140}two approved markets|draft creative question",
     "No — baseline allocation and a future design"),
    ("Remaining booking capacity", r"^which additional spend can we actually use|nearly out of demo slots",
     "Yes — usable cap or residual headroom"),
    ("Delivery breakdown and market efficiency", r"^where would the next spend be backed",
     "No — baseline metrics by delivery dimension"),
    ("Rollout within the stated metric and cap", r"^which creative earns the next",
     "No — baseline budget and metric checks"),
)


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def attach_dataset(db, dataset):
    for table in DATABASES:
        path = dataset / f"{table}.sqlite"
        db.execute(f"ATTACH DATABASE ? AS {table}_db", (path.resolve().as_uri() + "?mode=ro",))
    db.row_factory = sqlite3.Row


def load_requests(db, request_sets):
    db.execute("""
        CREATE TEMP TABLE requests (
            case_id TEXT PRIMARY KEY, cohort TEXT, as_of TEXT,
            success_event TEXT, secondary_metric TEXT, budget REAL
        )
    """)
    db.executemany(
        "INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?)",
        (
            (row["case_id"], cohort, row["as_of"], row["success_event"],
             row["secondary_metric"], float(row["budget_usd"]))
            for cohort, records in request_sets.items() for row in records
        ),
    )


def table(lines, headings, rows):
    def display(value):
        return ("NULL" if value is None else str(value)).replace("|", "\\|").replace("\n", "<br>")

    lines.extend(("", "| " + " | ".join(headings) + " |", "| " + " | ".join("---" for _ in headings) + " |"))
    lines.extend("| " + " | ".join(map(display, row)) + " |" for row in rows)
    lines.append("")


def question_type(question):
    for name, pattern, calculation in QUESTION_TYPES:
        if re.search(pattern, question, flags=re.IGNORECASE):
            return name, calculation
    return "Other account-specific booking", "Mixed. See the wording for any additional checks"


def profile_questions(lines, scored):
    lines.extend(("## 1. Request values", ""))
    for key in ("objective", "success_event", "secondary_metric", "secondary_operator"):
        counts = Counter(row[key] for row in scored)
        lines.append(f"### `{key}` ({len(counts)} distinct)")
        table(lines, (key, "Requests"), sorted(counts.items(), key=lambda item: (-item[1], item[0])))
    groups = defaultdict(list)
    for row in scored:
        groups[question_type(row["question"])].append(row)
    lines.extend((
        "## 2. Question types by wording", "",
        f"{len(scored)} rows contain {len({row['question'] for row in scored})} distinct question strings. "
        "Each row is assigned to its first matching wording rule. A request can ask for more than one task. "
        "The calculation column marks tasks beyond the usual rollout, objective, and secondary checks.",
    ))
    table(lines, ("Question type", "Requests", "Additional calculation or check"),
          ((name, len(rows), calculation) for (name, calculation), rows in groups.items()))
    for (name, _), rows in groups.items():
        lines.extend((f"### {name}", ""))
        examples = {}
        for row in rows:
            examples.setdefault(row["question"], row["case_id"])
        for question, case_id in list(examples.items())[:2]:
            lines.append(f"- `{case_id}` — {question}")
        lines.append("")


def profile_snapshots(lines, db):
    lines.extend((
        "## 3. Report snapshots and cutoff", "",
        "An outcome snapshot group is keyed by delivery, event, and stage. A secondary group is keyed by "
        "delivery and metric. Release totals include peer reports. Sample and scored counts join reports "
        "through delivery and scope to the owning request, using its own `as_of`. Peer scopes without a "
        "request cannot be assigned a cutoff by that join. A publication on the cutoff is visible.",
    ))
    for name, key, exact_metric in (
        ("outcome_reports", "o.event, o.stage", "o.event = r.success_event AND o.stage = 'outcome'"),
        ("secondary_reports", "o.metric", "o.metric = r.secondary_metric"),
    ):
        lines.extend(("", f"### `{name}`"))
        groups_sql = f"SELECT o.delivery_id, count(*) n FROM {name} o"
        groups = db.execute(f"""
            SELECT count(*) AS groups, count(DISTINCT delivery_id) AS deliveries,
                   sum(n) AS rows, max(n) AS largest
            FROM ({groups_sql} GROUP BY o.delivery_id, {key} HAVING n > 1)
        """).fetchone()
        total = db.execute(f"SELECT count(*), count(DISTINCT delivery_id) FROM {name}").fetchone()
        lines.extend((
            "",
            f"The release contains {total[0]:,} reports on {total[1]:,} deliveries. "
            f"Repeated snapshots occur on **{groups['deliveries']:,} deliveries** "
            f"({groups['groups']:,} groups and {groups['rows']:,} rows, with up to {groups['largest']} per group).",
        ))
        join = """
            JOIN delivery_report d USING (delivery_id)
            JOIN case_scopes s USING (scope_id)
            JOIN requests r USING (case_id)
        """
        repeats = {row[0]: tuple(row)[1:] for row in db.execute(f"""
                  SELECT cohort, count(*), count(DISTINCT delivery_id), sum(n)
                  FROM ({groups_sql.replace('SELECT ', 'SELECT r.cohort, ', 1)}
                        {join} GROUP BY r.cohort, o.delivery_id, {key} HAVING n > 1)
                  GROUP BY cohort ORDER BY cohort
              """)}
        table(lines, ("Cohort", "Repeated groups", "Deliveries with repeats", "Rows in repeated groups"),
              ((cohort, *repeats.get(cohort, (0, 0, 0))) for cohort in ("sample", "scored")))
        table(lines, ("Cohort", "All attached reports", "After cutoff", "On cutoff", "Cases with a late report",
                      "Request-metric reports", "Request metric after cutoff", "Cases with a late request metric"),
              db.execute(f"""
                  SELECT r.cohort, count(*), sum(o.reported_on > r.as_of), sum(o.reported_on = r.as_of),
                         count(DISTINCT CASE WHEN o.reported_on > r.as_of THEN r.case_id END),
                         sum({exact_metric}), sum(({exact_metric}) AND o.reported_on > r.as_of),
                         count(DISTINCT CASE WHEN ({exact_metric}) AND o.reported_on > r.as_of THEN r.case_id END)
                  FROM {name} o {join}
                  GROUP BY r.cohort ORDER BY r.cohort
              """))
    windows = list(db.execute("""
        SELECT window_days, count(*) FROM secondary_reports GROUP BY 1 ORDER BY 1
    """))
    lines.append(f"### Secondary review windows ({len(windows)} distinct)")
    table(lines, ("`window_days`", "Reports"), windows)
    definitions = list(db.execute("""
        SELECT measurement_definition, count(*) FROM outcome_reports GROUP BY 1
        ORDER BY measurement_definition IS NOT NULL, count(*) DESC, measurement_definition
    """))
    lines.extend((
        f"### Outcome measurement definitions ({len(definitions)} values including NULL)", "",
        "Exact stored strings are shown, including date-specific definitions and prose that changes which "
        "events or people are counted.",
    ))
    table(lines, ("`measurement_definition`", "Reports"), definitions)


def placement_key(item):
    return item["scope"]["scope_id"], item["ad_variant_id"]


def profile_caps(lines, db, plans):
    lines.extend((
        "## 4. Scope caps and ad limits", "",
        "Binding in a worked plan means a positive rollout equals an applicable cap. For scored requests "
        "there are no worked allocations, so the tables show where a cap could constrain spending. A scope "
        "cap below budget or an ad cap below both budget and scope cap is a potential constraint, regardless "
        "of whether later evidence supports funding that placement.",
    ))
    scopes = list(db.execute("""
        SELECT s.*, r.cohort, r.budget FROM case_scopes s JOIN requests r USING (case_id)
    """))
    ad_limits = list(db.execute("""
        SELECT a.*, s.case_id, s.eligible, s.max_spend_usd AS scope_cap, r.cohort, r.as_of, r.budget
        FROM ad_limits a JOIN case_scopes s USING (scope_id) JOIN requests r USING (case_id)
        ORDER BY a.effective_on, a.reported_on, a.limit_id
    """))
    latest = {
        (row["scope_id"], row["ad_id"]): row for row in ad_limits
        if row["effective_on"] <= row["as_of"] and row["reported_on"] <= row["as_of"]
    }
    scope_index = {row["scope_id"]: row for row in scopes}
    for cohort in ("scored", "sample"):
        eligible = [row for row in scopes if row["cohort"] == cohort and row["eligible"] == 1]
        ineligible = [row for row in scopes if row["cohort"] == cohort and row["eligible"] == 0]
        below = [row for row in eligible if row["max_spend_usd"] is not None
                 and row["max_spend_usd"] < row["budget"]]
        by_case = defaultdict(list)
        for row in eligible:
            by_case[row["case_id"]].append(row)
        over_combined = sum(
            all(row["max_spend_usd"] is not None for row in rows)
            and sum(row["max_spend_usd"] for row in rows) < rows[0]["budget"]
            for rows in by_case.values()
        )
        rows = [row for row in ad_limits if row["cohort"] == cohort]
        applicable = [row for row in latest.values() if row["cohort"] == cohort and row["eligible"] == 1]
        tighter = [row for row in applicable if row["max_spend_usd"] is not None
                   and row["max_spend_usd"] < row["budget"]
                   and (row["scope_cap"] is None or row["max_spend_usd"] < row["scope_cap"])]
        future = [row for row in rows if row["effective_on"] > row["as_of"]]
        lines.extend(("", f"### {cohort.title()} requests"))
        table(lines, ("Measure", "Count"), (
            ("Eligible scopes", len(eligible)),
            ("Ineligible scopes", len(ineligible)),
            ("Eligible with a zero dollar cap", sum(row["max_spend_usd"] == 0 for row in eligible)),
            ("Eligible with no recorded dollar cap", sum(row["max_spend_usd"] is None for row in eligible)),
            ("Eligible scope cap below request budget (includes zero)", len(below)),
            ("Cases with at least one such scope", len({row["case_id"] for row in below})),
            ("Cases whose eligible caps are all known and sum to less than budget", over_combined),
            ("All ad-limit rows on request scopes", len(rows)),
            ("Ad-limit rows effective after as_of", len(future)),
            ("Cases with a future-effective limit", len({row["case_id"] for row in future})),
            ("Future-effective rows already reported at cutoff", sum(r["reported_on"] <= r["as_of"] for r in future)),
            ("Ad-limit rows reported after as_of", sum(r["reported_on"] > r["as_of"] for r in rows)),
            ("Ad-limit rows both reported and effective by cutoff",
             sum(r["reported_on"] <= r["as_of"] and r["effective_on"] <= r["as_of"] for r in rows)),
            ("Latest applicable ad limits on eligible (scope, ad) pairs", len(applicable)),
            ("Latest applicable ad cap below budget and scope cap", len(tighter)),
            ("Cases with at least one such ad cap", len({row["case_id"] for row in tighter})),
            ("Latest applicable ad cap equals zero", sum(r["max_spend_usd"] == 0 for r in applicable)),
            ("Latest applicable remaining_capacity equals zero", sum(r["remaining_capacity"] == 0 for r in applicable)),
        ))
    lines.extend((
        "For these counts, the latest applicable ad-limit row is ordered by effective date, then report "
        "date, after both dates pass the cutoff. Dollar caps and unit capacity are reported separately.",
        "",
    ))
    scope_hits, ad_hits, used_scopes, used_pairs = [], [], set(), set()
    for case_id, plan in plans.items():
        by_scope, by_variant = Counter(), Counter()
        for item in plan["allocations_json"]:
            scope_id, ad_id = placement_key(item)
            by_scope[scope_id] += item["allocation_usd"]
            by_variant[scope_id, ad_id] += item["allocation_usd"]
        used_scopes.update(by_scope)
        used_pairs.update(by_variant)
        for scope_id, dollars in by_scope.items():
            if dollars > 0 and dollars == scope_index[scope_id]["max_spend_usd"]:
                scope_hits.append((case_id, scope_id, dollars))
        for key, dollars in by_variant.items():
            limit = latest.get(key)
            if limit and dollars > 0 and dollars == limit["max_spend_usd"]:
                ad_hits.append((case_id, limit["limit_id"], dollars))
    table(lines, ("Worked-plan measure", "Observed cap hits", "Funded scopes or pairs", "Cases hitting cap"),
          (("Shared scope dollar cap", len(scope_hits), len(used_scopes), len({r[0] for r in scope_hits})),
           ("Ad-specific dollar cap", len(ad_hits), len(used_pairs), len({r[0] for r in ad_hits}))))
    table(lines, ("Case", "Binding ad-limit ID", "USD"), ad_hits)


def profile_evidence_ids(lines, db, requests, plans):
    lines.extend((
        "## 5. Evidence ID formats", "",
        "Each `source_id` is compared as an exact string to the release's SQLite key columns and to the "
        "request IDs in the CSVs. The widths below come from stored keys. Preserve the prefix, underscore, "
        "and zero padding.",
    ))
    known = {
        name: {row[0] for row in db.execute(f"SELECT DISTINCT {key} FROM {name}")}
        for name, key in DATABASES.items()
    }
    known["requests CSV"] = {row["case_id"] for row in requests}
    refs = Counter(ref["source_id"] for plan in plans.values() for ref in plan["evidence_refs_json"])
    matched = {source for keys in known.values() for source in refs.keys() & keys}
    stats = []
    for name, keys in known.items():
        cited = refs.keys() & keys
        if cited:
            example = min(cited)
            suffixes = {len(key.rsplit("_", 1)[-1]) for key in keys}
            stats.append((name, f"`{example}`", ", ".join(map(str, sorted(suffixes))),
                          len(cited), sum(refs[source] for source in cited)))
    table(lines, ("Store", "Example", "Stored numeric suffix widths", "Distinct cited IDs", "Citation occurrences"), stats)
    lines.append(f"**{sum(refs[source] for source in matched)} of {sum(refs.values())} citations match exactly.**")
    if missing := sorted(refs.keys() - matched):
        lines.extend(("", "Unmatched IDs"))
        lines.extend(f"- `{source}` ({refs[source]} occurrences)" for source in missing)
    lines.append("")


def lookup_tables(db):
    deliveries = defaultdict(list)
    for row in db.execute("SELECT * FROM delivery_report ORDER BY delivery_date, delivery_id"):
        deliveries[row["scope_id"], row["ad_id"]].append(row)
    outcomes = defaultdict(list)
    for row in db.execute("SELECT * FROM outcome_reports WHERE stage = 'outcome' ORDER BY reported_on"):
        outcomes[row["delivery_id"], row["event"]].append(row)
    secondaries = defaultdict(list)
    for row in db.execute("SELECT * FROM secondary_reports ORDER BY reported_on"):
        secondaries[row["delivery_id"], row["metric"]].append(row)
    return deliveries, outcomes, secondaries


def displayed(value):
    return value.quantize(Decimal("0.01"))


def snapshot_values(request, delivery, outcome, secondary):
    primary_value = None
    primary_status = "unavailable"
    if outcome and outcome["count"] is None and outcome["settles_on"] is not None:
        primary_status = "pending"
    elif outcome and outcome["count"] is not None:
        spend = Decimal(str(delivery["spend_usd"]))
        count = outcome["count"]
        objective = request["objective"]
        if objective == "cost_per_outcome" and count:
            primary_value = displayed(spend / count)
        elif objective == "max_confirmed_outcomes":
            primary_value = count
        elif objective == "net_value" and request["outcome_value_usd"]:
            value = Decimal(request["outcome_value_usd"])
            incentive = Decimal(request["incentive_cost_usd"] or "0")
            primary_value = displayed((value - incentive) * count - spend)
        if primary_value is not None:
            primary_status = "confirmed"

    secondary_value = limit_check = None
    secondary_status = "unavailable"
    if secondary and secondary["numerator"] is None and secondary["settles_on"] is not None:
        secondary_status = "pending"
    elif secondary and secondary["numerator"] is not None and secondary["denominator"]:
        raw_rate = Decimal(100 * secondary["numerator"]) / secondary["denominator"]
        secondary_value = displayed(raw_rate)
        secondary_status = "confirmed"
        threshold = Decimal(request["secondary_limit_pct"])
        limit_check = raw_rate <= threshold if request["secondary_operator"] == "<=" else raw_rate >= threshold

    return primary_value, primary_status, secondary_value, secondary_status, limit_check


def worked_values(item):
    return (
        item["primary"]["value"], item["primary"]["status"], item["secondary"]["value"],
        item["secondary"]["status"], item["secondary"]["meets_limit"],
    )


def profile_sample_order_and_snapshots(lines, db, samples, plans):
    deliveries, outcomes, secondaries = lookup_tables(db)
    ordering = Counter()
    outcomes_cited = secondaries_cited = adjacent_pairs = total_metrics = 0
    by_case = []
    failures = []
    leaking_cases = []
    visible_numeric_revisions = 0
    for request in samples:
        case_id, cutoff = request["case_id"], request["as_of"]
        plan = plans[case_id]
        allocations = plan["allocations_json"]
        metrics = plan["decision_metrics_json"]
        evidence = [ref["source_id"] for ref in plan["evidence_refs_json"]]
        funded = {placement_key(item) for item in allocations}
        metric_by_placement = {placement_key(item): item for item in metrics}
        descending = request["objective"] != "cost_per_outcome"
        if len(allocations) > 1:
            ordering["multi_allocation"] += 1
            amounts = [item["allocation_usd"] for item in allocations]
            rank = [metric_by_placement[placement_key(item)]["primary"]["value"] for item in allocations]
            ordering["allocation_dollars"] += amounts == sorted(amounts, reverse=True)
            ordering["allocation_primary"] += rank == sorted(rank, reverse=descending)
            ordering["allocation_ad"] += [key[1] for key in map(placement_key, allocations)] == sorted(
                item["ad_variant_id"] for item in allocations
            )
            scopes = [placement_key(item)[0] for item in allocations]
            ordering["allocation_scope"] += scopes == sorted(scopes)
        if len(metrics) > 1:
            ordering["multi_metric"] += 1
            ranks = [item["primary"]["value"] for item in metrics]
            metric_ad_ids = [item["ad_variant_id"] for item in metrics]
            metric_scopes = [placement_key(item)[0] for item in metrics]
            funded_order = [placement_key(item) in funded for item in metrics]
            ordering["metric_primary"] += ranks == sorted(ranks, reverse=descending)
            ordering["metric_ad"] += metric_ad_ids == sorted(metric_ad_ids)
            ordering["metric_scope"] += metric_scopes == sorted(metric_scopes)
            ordering["metric_funded"] += funded_order == sorted(funded_order, reverse=True)
        ordering["ref_request_first"] += evidence[:1] == [case_id]
        ordering["ref_lexical"] += evidence == sorted(evidence)

        matched = pending = would_leak = 0
        metric_evidence = []
        for item in metrics:
            key = placement_key(item)
            delivered = [row for row in deliveries[key] if row["delivery_date"] <= cutoff]
            if len(delivered) != 1:
                failures.append((case_id, *key, f"{len(delivered)} historical deliveries for the placement"))
                continue
            delivery = delivered[0]
            outcome_rows = outcomes[delivery["delivery_id"], request["success_event"]]
            secondary_rows = secondaries[delivery["delivery_id"], request["secondary_metric"]]
            visible_outcomes = [r for r in outcome_rows if r["reported_on"] <= cutoff]
            visible_secondaries = [r for r in secondary_rows if r["reported_on"] <= cutoff]
            visible_numeric_revisions += (
                sum(row["count"] is not None for row in visible_outcomes) > 1
                or sum(row["numerator"] is not None for row in visible_secondaries) > 1
            )
            outcome = visible_outcomes[-1] if visible_outcomes else None
            secondary = visible_secondaries[-1] if visible_secondaries else None
            actual = worked_values(item)
            expected = snapshot_values(request, delivery, outcome, secondary)
            matched += actual == expected
            pending += "pending" in (expected[1], expected[3])
            if actual != expected:
                failures.append((case_id, *key, f"sample {actual}, reconstructed {expected}"))
            unfiltered = snapshot_values(request, delivery, last(outcome_rows), last(secondary_rows))
            would_leak += unfiltered != expected

            if outcome and outcome["report_id"] in evidence:
                metric_evidence.append(outcome["report_id"])
                outcomes_cited += 1
            if secondary and secondary["report_id"] in evidence:
                metric_evidence.append(secondary["report_id"])
                secondaries_cited += 1
                if outcome and outcome["report_id"] in evidence:
                    adjacent_pairs += evidence.index(secondary["report_id"]) == evidence.index(outcome["report_id"]) + 1
        observed = [source for source in evidence if source.startswith(("outcome-report_", "secondary-report_"))]
        ordering["ref_metric_order"] += observed == metric_evidence
        total_metrics += len(metrics)
        if would_leak:
            leaking_cases.append(case_id)
        by_case.append((case_id, len(metrics), matched, pending, would_leak,
                        "Explained" if matched == len(metrics) and metrics else "Review"))

    total = len(samples)
    with_multiple = ordering["multi_allocation"]
    with_multiple_metrics = ordering["multi_metric"]
    lines.extend((
        "## 6. Ordering in the worked plans", "",
        "The table tests simple order hypotheses using the actual array order. Primary order means "
        "lower cost first for cost objectives and higher published values first for count or net value. "
        "Ad and scope order use lexicographic ID order. Allocation and metric tests exclude arrays of length zero or one.",
    ))
    table(lines, ("Array", "Order hypothesis", "Rows satisfying it", "Rows tested"), (
        ("Allocations", "Best primary value first", ordering["allocation_primary"], with_multiple),
        ("Allocations", "Highest dollars first", ordering["allocation_dollars"], with_multiple),
        ("Allocations", "Ad ID ascending", ordering["allocation_ad"], with_multiple),
        ("Allocations", "Scope ID ascending", ordering["allocation_scope"], with_multiple),
        ("Decision metrics", "Best primary value first", ordering["metric_primary"], with_multiple_metrics),
        ("Decision metrics", "Funded placements first", ordering["metric_funded"], with_multiple_metrics),
        ("Decision metrics", "Ad ID ascending", ordering["metric_ad"], with_multiple_metrics),
        ("Decision metrics", "Scope ID ascending", ordering["metric_scope"], with_multiple_metrics),
        ("Evidence refs", "Request ID first", ordering["ref_request_first"], total),
        ("Evidence refs", "Outcome then secondary references in decision-metric order, omitting uncited rows",
         ordering["ref_metric_order"], total),
        ("Evidence refs", "Source ID ascending", ordering["ref_lexical"], total),
    ))
    lines.extend((
        f"The worked metrics have {outcomes_cited}/{total_metrics} corresponding outcome citations and "
        f"{secondaries_cited}/{total_metrics} secondary citations. "
        f"{adjacent_pairs} outcome and secondary pairs are adjacent and in that order. Scope or limit "
        "citations can appear between pairs. Delivery and creative references typically follow the metric "
        "citations. Allocation order often tracks booking priority, with exceptions such as net value per "
        "dollar and ad-specific top-ups. The samples provide no universal sort for the metrics array.",
        "",
        "## 7. Draft snapshot selection checked against all worked rows", "",
        "1. Join by request, scope, and the delivered ad. Use historical deliveries through `as_of` and "
        "retrieve outcomes for the requested event at `stage = outcome` and the exact requested secondary metric.",
        "2. Keep reports with `reported_on <= as_of`. Check cohort and measurement definition against "
        "the question and brief before choosing the newest applicable snapshot. Treat later revisions as "
        "replacements within a compatible definition. Preserve the latest visible report's published null "
        "and settlement marker when the qualifying count or reviewed numerator is pending.",
        "3. Use the delivery's own spend and qualifying count for the primary metric and the secondary "
        "row's own numerator and denominator for the guardrail. A zero numerator with a positive denominator "
        "is a measured zero. A missing or zero denominator leaves the rate unavailable. For this audit, "
        "compare sample display values at two decimal places and evaluate the operator on the unrounded rate.",
        "",
        "The audit applies the exact keys and latest visible row in each matched series. "
        f"{visible_numeric_revisions} worked metric entries have competing numeric snapshots of the same "
        "series visible at cutoff. The worked cases therefore have limited power to validate precedence "
        "among multiple numeric reports or incompatible definitions.",
    ))
    explained = sum(row[-1] == "Explained" for row in by_case)
    verified = sum(row[2] for row in by_case)
    lines.extend((
        "",
        f"**{explained}/{total} cases and {verified}/{total_metrics} metric entries are explained.** "
        f"Taking the newest row without the reporting cutoff would change a metric result in "
        f"{len(leaking_cases)}/{total} cases. The per-case column below counts those changed entries.",
    ))
    table(lines, ("Sample case", "Metric entries", "Matched", "Pending entries at cutoff",
                  "Entries changed without cutoff", "Result"), by_case)
    if failures:
        table(lines, ("Case", "Scope", "Ad", "Unexplained result"), failures)
    else:
        lines.extend(("Unexplained worked cases: none.", ""))
    profile_definition_conflict(lines, db)


def last(rows):
    return rows[-1] if rows else None


def profile_definition_conflict(lines, db):
    rows = list(db.execute("""
        SELECT r.case_id, r.as_of, i.delivery_id, i.report_id AS signed_id, i.count AS signed_count,
               i.reported_on AS signed_date, o.report_id AS dashboard_id, o.count AS dashboard_count,
               o.reported_on AS dashboard_date
        FROM outcome_reports i
        JOIN outcome_reports o USING (delivery_id, event, stage)
        JOIN delivery_report d USING (delivery_id)
        JOIN case_scopes s USING (scope_id)
        JOIN requests r USING (case_id)
        WHERE r.cohort = 'scored' AND i.event = r.success_event AND i.stage = 'outcome'
          AND i.measurement_definition LIKE 'Signed seven-day reconciliation%'
          AND o.measurement_definition LIKE 'Operational dashboard export%'
          AND i.reported_on < o.reported_on AND o.reported_on <= r.as_of
          AND NOT EXISTS (
              SELECT 1 FROM outcome_reports newer
              WHERE newer.delivery_id = i.delivery_id AND newer.event = i.event AND newer.stage = i.stage
                AND newer.reported_on > i.reported_on AND newer.reported_on <= r.as_of
                AND newer.measurement_definition LIKE 'Signed seven-day reconciliation%'
          )
        ORDER BY r.case_id, i.delivery_id
    """))
    if rows:
        lines.extend((
            "### Scored definition conflicts", "",
            "These examples share event and stage while the later dashboard includes duplicate submissions "
            "or pending eligibility checks. The signed cohort matches the qualifying outcome. "
            "Latest by date alone can select the wrong record.",
        ))
        table(lines, ("Case", "Cutoff", "Delivery", "Signed report", "Count", "Published",
                      "Later dashboard", "Count", "Published"), rows)
    pending = list(db.execute("""
        SELECT r.case_id, r.as_of, d.delivery_id, newer.metric,
               prior.report_id, prior.numerator || '/' || prior.denominator,
               newer.report_id, newer.reported_on, newer.settles_on
        FROM secondary_reports newer
        JOIN secondary_reports prior USING (delivery_id, metric)
        JOIN delivery_report d USING (delivery_id)
        JOIN case_scopes s USING (scope_id)
        JOIN requests r USING (case_id)
        WHERE r.cohort = 'scored' AND newer.metric = r.secondary_metric
          AND newer.reported_on <= r.as_of AND newer.numerator IS NULL
          AND prior.numerator IS NOT NULL AND prior.reported_on < newer.reported_on
          AND NOT EXISTS (
              SELECT 1 FROM secondary_reports latest
              WHERE latest.delivery_id = newer.delivery_id AND latest.metric = newer.metric
                AND latest.reported_on > newer.reported_on AND latest.reported_on <= r.as_of
          )
        ORDER BY r.case_id, d.delivery_id, prior.reported_on
    """))
    if pending:
        lines.extend((
            "### Scored pending revision", "",
            "A scored secondary series has an older numeric result and a newer visible pending row. "
            "Check the request's authority rule before using an older numeric value. A latest-publication "
            "rule preserves the pending status here.",
        ))
        table(lines, ("Case", "Cutoff", "Delivery", "Metric", "Prior report", "Prior count",
                      "Latest pending report", "Reported", "Expected settlement"), pending)
    lines.extend((
        "### Open questions", "",
        "- How should numeric revisions be ranked when a request gives no explicit source authority and "
        "the definitions or review windows differ?",
        "- How should positive unit capacity translate into a dollar limit when no signed conversion is "
        "given? Scope caps have no timestamp columns, and only the sample rollout shows realized binding.",
        "- How should multiple deliveries within the same scope and ad be pooled when assignment rosters "
        "or reporting windows overlap? The worked metric rows each resolve to one historical delivery.",
        "- Which additional creative or comparison claims require quantitative reporting when wording is "
        "implicit? The question groups and array order tests are descriptive.",
    ))


def build_profile(dataset):
    scored = read_csv(dataset / "marketing_requests.csv")
    samples = read_csv(dataset / "sample_marketing_requests.csv")
    plan_records = read_csv(dataset / "sample_output.csv")
    plans = {
        row["case_id"]: {key: json.loads(value, parse_float=Decimal)
                         for key, value in row.items() if key.endswith("_json")}
        for row in plan_records
    }
    if len(plans) != len(plan_records) or plans.keys() != {request["case_id"] for request in samples}:
        raise ValueError("sample output and sample request IDs must match one-to-one")
    lines = [
        "# Marketing data profile",
        "",
        f"Generated by [profile_dataset.py](code/profile_dataset.py) from the release inputs. "
        f"Request-value and wording counts use the {len(scored)} scored requests. The {len(samples)} "
        "worked plans are used for direct checks of allocation caps, IDs, order, and snapshot selection.",
        "",
    ]
    with closing(sqlite3.connect("file::memory:", uri=True)) as db:
        attach_dataset(db, dataset)
        load_requests(db, {"scored": scored, "sample": samples})
        profile_questions(lines, scored)
        profile_snapshots(lines, db)
        profile_caps(lines, db, plans)
        profile_evidence_ids(lines, db, scored + samples, plans)
        profile_sample_order_and_snapshots(lines, db, samples, plans)
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=ROOT / "dataset")
    parser.add_argument("--output", type=Path, default=ROOT / "DATA_PROFILE.md")
    args = parser.parse_args()
    args.output.write_text(build_profile(args.dataset), encoding="utf-8", newline="\n")
    print(f"Wrote {args.output}")


if __name__ == "__main__":
    main()
