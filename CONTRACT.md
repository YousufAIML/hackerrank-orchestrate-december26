# December 2026 Orchestrate contract

The published output rules come from the [problem statement](problem_statement.md#required-output), [JSON field guide](dataset/output_json.md), and [submission instructions](SUBMISSION.md#output-csv). The worked file illustrates particular requests. The JSON examples below reproduce objects from [sample_output.csv](dataset/sample_output.csv). The three worked derivations follow the first three data rows in [sample_marketing_requests.csv](dataset/sample_marketing_requests.csv), matched to their worked plans by the ID supplied in each row.

## 1. CSV and JSON schemas

```text
case_id,allocations_json,unallocated_budget_usd,decision_metrics_json,creative_recommendations_json,comparisons_json,evidence_refs_json,rationale
```

Generate 500 data records from the 500 scored requests. Carry each input `case_id` through unchanged and emit it once. `unallocated_budget_usd` is the request's remaining budget minus the sum of rollout allocations. `rationale` is text that explains the decision against the client's objective, budget, and secondary limit, including any requested calculations that need a prose explanation. Generate the file through the solution API in UTF-8 with LF endings and compact, single-line JSON inside properly escaped CSV cells.

Every JSON column is an array of objects. Use `[]` for an empty array, JSON `null` for a pending or undefined value, and numeric `0` for a measured zero. The required shapes below are the published shapes. Fields marked **sample extension** are observed optional fields. Forecasts, uncertainty bounds, and test sizing or timing are conditional on the request. The publisher gives no fixed keys or nested schema for those details beyond the specified test feasibility fields.

### `allocations_json`

| Field path | JSON type | Rule |
| --- | --- | --- |
| `ad_variant_id` | string | Required. Catalog `ads.ad_id` for the funded variant. |
| `scope` | object | Required. The placement being funded. |
| `scope.scope_id` | string | Required. The request's eligible `case_scopes.scope_id`. |
| `allocation_usd` | number | Required. Positive rollout amount in USD. |

The Starbucks worked cell contains both placements.

```json
[{"ad_variant_id":"ad_12","scope":{"scope_id":"scope_110"},"allocation_usd":55},{"ad_variant_id":"ad_13","scope":{"scope_id":"scope_29"},"allocation_usd":110}]
```

### `decision_metrics_json`

Use an object for each variant and placement that affects the decision.

| Field path | JSON type | Rule |
| --- | --- | --- |
| `ad_variant_id` | string | Required. Catalog ad ID. |
| `scope` | object | Required. Contains `scope_id` as a string. |
| `primary`, `secondary` | object | Both required. |
| `primary.name`, `secondary.name` | string | Required. The objective and secondary metric from the request, respectively. |
| `primary.value`, `secondary.value` | number or null | Required. Observed or projected value, or null when undefined or pending. |
| `primary.unit`, `secondary.unit` | string | Required. The samples pair `cost_per_outcome` and `net_value` with `USD`, `max_confirmed_outcomes` with `count`, and secondary rates with `percent`. |
| `primary.status`, `secondary.status` | string enum | Required. The statuses are `confirmed` (settled by cutoff), `pending` (expected), `unavailable` (no usable value), `partial_window` (part of the measurement window), and `projected` (forecast). |
| `secondary.operator` | string | Required. Copy the request operator. Both `<=` and `>=` occur in the samples. |
| `secondary.limit` | number | Required. Copy the request limit in percentage units. |
| `secondary.meets_limit` | boolean or null | Required. True for a supported pass, false for a supported fail, and null if the evidence establishes neither. |
| `spend_usd` | number | **Sample extension.** Historical spend behind the reported metric. |
| `qualifying_outcomes` | integer | **Sample extension.** Historical qualifying count from the same cohort. |
| `secondary.numerator`, `secondary.denominator` | integer | **Sample extensions.** The two counts appear together in the priced GitHub samples. |

The Seattle text object shows a settled primary with a pending secondary. The GitHub object shows every observed optional field.

```json
[
  {"ad_variant_id":"ad_12","scope":{"scope_id":"scope_29"},"primary":{"name":"cost_per_outcome","value":10.0,"unit":"USD","status":"confirmed"},"secondary":{"name":"seven_day_uninstall_rate","value":null,"unit":"percent","status":"pending","operator":"<=","limit":10,"meets_limit":null}},
  {"ad_variant_id":"ad_139","scope":{"scope_id":"scope_327"},"spend_usd":80,"qualifying_outcomes":19,"primary":{"name":"cost_per_outcome","unit":"USD","value":4.21,"status":"confirmed"},"secondary":{"name":"workflow_verification_failure_rate","unit":"percent","value":5.0,"numerator":1,"denominator":20,"status":"confirmed","limit":6,"operator":"<=","meets_limit":true}}
]
```

### `creative_recommendations_json`

| Field | JSON type | Rule |
| --- | --- | --- |
| `ad_variant_id` | string or null | Required. Base variant, or null for a new idea without a base variant. |
| `element` | string | Required. Part of the creative to keep, edit, or make. |
| `proposed_change` | string | Required. Actionable creative direction. |
| `reference` | string | Required when a timestamp, image detail, or exact copy matters. Cite the source in `evidence_refs_json` too. Use the linked original video's time and include both bounds when the playback window matters. |
| `reason` | string | **Sample extension.** Why the creative detail informs the action. |
| `source_id` | string | **Sample extension.** Source for the detail. |

The Starbucks worked cell references the original video time.

```json
[{"ad_variant_id":"ad_13","element":"video opening","reference":"00:03–00:04","proposed_change":"Open with the phone shot and the on-screen line “Order ahead in the app.”","reason":"The phone shot gives viewers a clear next step. Test it up front and measure completed orders.","source_id":"video-segment_02"}]
```

### `comparisons_json`

| Field | JSON type | Rule |
| --- | --- | --- |
| `status` | string enum | Required. `analyzed` for a completed comparison, `proposed` for a future design. |
| `comparison_id` | string or null | Required. Stored comparison ID when analyzed. Null when proposed. |
| `arms` | array of strings | Required. Stored arm IDs when analyzed. Short arm names when proposed. |
| `varied` | array of strings | Required. What differs between arms. |
| `held_fixed` | array of strings | Required. Controls shared across the arms. |
| `finding` | string | Required for analyzed comparisons. Explain the result and its bearing on the decision. Include both arms' primary and secondary results, limit checks, any pending results, and the counts and spend needed to verify them. For an arm with several deliveries, identify them and give the combined result when pooling is supported. |
| `decision_rule` | string | Required for proposed comparisons. Say which settled primary and secondary results would change the plan. |
| `estimated_cost_usd` | number | Required for a proposal when test prices are provided. Sum both arms and any one-time fees. |
| `available_for_test_usd` | number | Required when test prices are provided. Request budget left after rollout. |
| `fits_budget` | boolean | Required when test prices are provided. Whether the proposed cost fits that balance. |
| `fits_deadline` | boolean | Include only when the request gives a deadline for using the test result. Assess delivery time plus reporting or settlement lag. Include timing and sample sizes where they affect feasibility. The worked rows contain no `fits_deadline` example. |

The first two objects are the complete Starbucks comparison cell. The third is the GitHub proposal with an insufficient test budget.

```json
[
  {"status":"analyzed","comparison_id":"ab-test_01","arms":["arm_01","arm_02"],"varied":["video attached versus text only"],"held_fixed":["copy","CTA","offer","audience","placement","spend"],"finding":"Video was cheaper at $6 per fulfilled order, but 12% uninstalls missed the 10% limit. Text passed at 4% and cost $9 per order."},
  {"status":"proposed","comparison_id":null,"arms":["current opening","order ahead shown first"],"varied":["opening scene"],"held_fixed":["Seattle audience","copy","CTA","offer","placement"],"decision_rule":"Switch if the edit lowers cost per fulfilled first order and seven-day uninstalls stay at or below 10% after both arms settle."},
  {"status":"proposed","comparison_id":null,"arms":["A: ad_139 with its current verification instruction","B: ad_139 with the second sentence spelling out the expected-output check"],"varied":["Wording of the verification instruction in the second sentence"],"held_fixed":["Opening line","Release-notes video","Download CTA","Assigned workflow","Northeast iOS Facebook Feed audience","Dates","Media budget per arm"],"estimated_cost_usd":50,"available_for_test_usd":30,"fits_budget":false,"decision_rule":"Split the eligible audience at random. Once results settle, switch to B if verified workflows cost less and verification failures stay at or below 6%. Keep A if the result is unclear."}
]
```

### `evidence_refs_json`

| Field | JSON type | Rule |
| --- | --- | --- |
| `source_id` | string | Required. ID of the underlying report, delivery, comparison, creative, scope, limit, or request used. |
| `detail` | string | Required. The claim this record supports. |

These two objects from the Starbucks worked cell cite the uninstall count and the ad limit.

```json
[
  {"source_id":"secondary-report_02","detail":"Boston text had 1 uninstall from 25 reviewed installs"},
  {"source_id":"ad-limit_01","detail":"Boston text is capped at $55"}
]
```

## 2. Trace recording and evaluation

### Scored campaign-agent traces in `code.zip`

The scored traces must let the evaluator follow each case from retrieval through reasoning to the final recommendation. The evaluator must be able to tell whether the agent retrieved the right brief and scope records available by `as_of`, calculated metrics from the correct records, supported creative and comparison claims, addressed requested test feasibility, and made a plan within eligibility, budget, and secondary limits. Include the material generated during the full scored run that produced the submitted CSV. [Evaluator requirements](problem_statement.md#evaluationmd-inside-codezip) · [Code ZIP instructions](SUBMISSION.md#code-zip)

The published documents leave the scored trace filename, format, and event field names open. A recording approach that supports the required checks is to write a structured trace as each API request runs, keyed by the input `case_id` and linked to its final CSV record. Record the request and cutoff, ordered calls with arguments and returned evidence or errors, derived metrics with source operands and eligibility or settlement decisions, any creative observations and comparison findings, the budget checks, and the actual returned plan. Retain structured evidence references across tool and evaluator steps so the evaluator can check what the agent used. This layout is an implementation choice.

Package one reasoned verdict per scored case in `evaluation/evaluation.md`, with the relevant steps. Package one `evaluation/usage_report.md` for that same full run. Include providers and model names, model-call counts, input and output tokens, total and average tokens per request, and estimated total and per-request costs. Break down multiple models and include overall totals. Use the number of requests in the run as the average denominator. Keep credentials and sensitive configuration out of reports and traces. [Token usage and cost requirements](problem_statement.md#token-usage-and-cost-analysis)

### Coding-agent session exports and the development log

1. Append the session-start metadata and one record for each actual user turn to root `log.txt` in UTF-8 with LF endings. Preserve earlier entries. Use `User Prompt:`, `Agent Response Summary:`, `Actions:`, and `Context:` in that order, and mark summaries, omissions, and redactions. Capture relevant visible tool activity and corrections. Use the actual runtime identifiers where available. [Development transcript rules](AGENTS.md#development-transcript)
2. Export the coding sessions used to plan, implement, debug, and review the challenge, including the available sessions from each coding tool and associated subagent files. They preserve the prompts, assistant responses, structured tool activity, and tool outputs where available. Finish or close the relevant sessions before copying so their last messages and results are recorded. For Codex Desktop on Windows, match `rollout-*.jsonl` under `%USERPROFILE%\.codex\sessions\` or the configured `CODEX_HOME\sessions\` by checkout, session ID, date, or content. Other tools use their own documented exports. [Trace export instructions](agent_trace_instructions.md)
3. Stage selected exports in a fresh `agent-trace/<tool-name>/` folder, such as `agent-trace/codex/`. Preserve their original structured format and applicable folder relationships. Use a readable export when that is all the tool offers, and document the format or missing or incomplete history in `log.txt`. Inspect staged prompts, tool arguments and results, screenshots, and attachments for secrets and personal data. Exclude auth and settings files, credential stores, entire application directories, and unrelated history. Document the redactions and omissions in the log. [Staging and review](agent_trace_instructions.md#review-the-staged-files)
4. Create and integrity-check `agent-trace.zip` with the selected exports under `agent-trace/`. Create and inspect `chat_transcript.zip` with exactly two root members, `log.txt` and `agent-trace.zip`. The scored campaign-agent traces go in `code.zip`. [Archive instructions](SUBMISSION.md#chat-transcript-zip)

## 3. Three walkthroughs from SQLite

### Shared reconstruction

Read the request budget, goal, event, operator, and limit from the matched input row. Follow `campaign_id` to the brief and the input row's `case_id` to `case_scopes`. Join scope to `delivery_report` on `scope_id` and delivery to `ads` on `ad_id`. Join the outcome and secondary reports by `delivery_id`, the exact `success_event` with `stage = outcome`, and the exact `secondary_metric`. This keeps the qualifying count, media spend, and reviewed cohort tied to the delivery that produced them. Use `ab_tests` and `video_segment_metrics` for the relevant delivery IDs. The work below uses the SQLite files under [dataset](dataset/).

Use `delivery_date <= as_of` for historical deliveries and `reported_on <= as_of` for reports. The dates in the tables are report publication dates unless stated otherwise. A visible row with a null count or numerator and a future `settles_on` is pending. A later settled report is a separate snapshot, shown in these walkthroughs only to verify why it was excluded. In all three cases the listed qualifying rows have a numeric count and no open settlement marker. Secondary rates use the exact numerator divided by the reviewed denominator times 100. The tables show rounded display values alongside their operands.

### Starbucks · Boston attachment test and Seattle booking

1. **Apply the request and brief.** The cutoff is June 5, 2026, the decision deadline is June 7, and the available rollout budget is $180. The request minimizes cost per qualified first fulfilled app order and requires seven-day uninstalls at or below 10%. The brief defines a first install within 24 hours of the click, a first paid order within 48 hours of install, and fulfillment at a participating store, with one qualifying order per new customer. The brief's $580 total and $280 testing allowance describe the campaign. The request's $180 governs this decision. [Starbucks brief](dataset/campaign_briefs/starbucks.md)
2. **Identify placements and arms.** `scope_110` (Boston, cap $70) and `scope_29` (Seattle, cap $110) both have `eligible = 1` for new eligible adult iPhone customers on Facebook Feed. The two rows of `ab-test_01` were published June 3. They assign the May 26 deliveries to `arm_01` (video) and `arm_02` (text). Both arms randomized the same audience and shared copy, CTA, offer, placement, delivery date, and $72 media spend per arm. The catalog shows both variants with the same caption and `Install Now` CTA. Only `ad_13` has the video attachment.
3. **Calculate costs and independently check uninstalls.** The primary count comes from the fulfilled-order report. The seven-day secondary uses reviewed installs. The install funnel counts of 25, 25, 30, and 28 are recorded separately in `outcome-report_01`, `outcome-report_03`, `outcome-report_05`, and `outcome-report_07`.

| Placement and variant | Delivery and historical spend | Qualifying orders and cost per order | Seven-day uninstalls and limit check |
| --- | --- | --- | --- |
| Boston `ad_13` video | `delivery_01`, $72 | `outcome-report_02` (May 29), $72 ÷ 12 = **$6.00** | `secondary-report_01` (June 3), 3 ÷ 25 = **12%**, fails |
| Boston `ad_12` text | `delivery_02`, $72 | `outcome-report_04` (May 29), $72 ÷ 8 = **$9.00** | `secondary-report_02` (June 3), 1 ÷ 25 = **4%**, passes |
| Seattle `ad_13` video | `delivery_03`, $90 | `outcome-report_06` (May 30), $90 ÷ 15 = **$6.00** | `secondary-report_03` (June 4), 1 ÷ 30 = **3.33%**, passes |
| Seattle `ad_12` text | `delivery_04`, $90 | `outcome-report_08` (June 3), $90 ÷ 9 = **$10.00** | `secondary-report_04` (June 5), null ÷ 28, **pending**, limit check null |

4. **Handle the Seattle settlement.** `delivery_04` is the May 31 delivery with 7,430 impressions and 151 clicks in the sample citation. Its visible pending uninstall row has `window_days = 7` and `settles_on = 2026-06-08`, after both cutoff and decision deadline. `secondary-report_05` publishes 0 of 28 on June 8. The June 5 decision preserves null for both the rate and limit check even though the order cost is known.
5. **Reconcile rollout.** Boston video fails the limit. `ad-limit_01` for Boston text was reported and effective on June 5 and clears at most $55 within the $70 scope cap. The row also records 12 units of remaining capacity, and its reason explicitly sets the $55 spend clearance. Book $55 for Boston text and $110 for Seattle video, which fills its scope. The unused amount is **$180 − $55 − $110 = $15**.
6. **Ground the proposed opening.** `video-segment_02` is for Seattle `delivery_03`, published May 28. Its bounds are 3,000–4,000 ms from the linked original, yielding the sample's `00:03–00:04`. It logs 690 playbacks at the start, 580 at the end, and 36 CTA clicks. The [linked pickup video](dataset/media/starbucks/scheduled-pickup-1094349916323568.mp4) shows the phone and “Order ahead in the app” within that window. Compare the current opening with that shot first, holding Seattle audience, copy, CTA, offer, and placement fixed. Switch only if settled cost per fulfilled first order falls and the seven-day uninstall rate stays at or below 10%. The segment supports the test idea. The request gives no price for this test.

### IKEA · Chicago eligibility audit and two-city booking

1. **Apply the request and brief.** Use January 17, 2026 as the cutoff, January 20 as the deadline, $171 as the remaining budget, cost per confirmed eligible kit request as the objective, and an 8% rejection ceiling. The brief counts each request once when the fulfillment log confirms it. The campaign-level $600 budget and $300 testing allowance are separate from this booking. [IKEA brief](dataset/campaign_briefs/ikea.md)
2. **Find the 30 Chicago confirmations.** `outcome-report_40` published January 8 with 30 qualifying requests on `delivery_20` for `ad_03`. The January 5 delivery spent $63 and logged 3,964 impressions and 106 clicks. It belongs to Chicago `scope_35`, Facebook Feed, Android, `en-US`, ages 18–24, with `eligible = 0`. Its funnel row `outcome-report_39` has 36 starts. Another Chicago row, `outcome-report_43`, has 30 starts for a different delivery, so match the outcome event as well as the city. The 30 confirmations would give $63 ÷ 30 = $2.10, but the scope is closed to this allocation. Eligible Chicago `scope_40` is 18+ Android Facebook Feed. Eligible New York City `scope_54` is 18+ iOS Facebook Feed. Both serve eligible dresser owners and each has a $77 cap. Stockholm `scope_64` also has `eligible = 0`.
3. **Compute the ten worked metrics.** All qualifying-outcome rows below are published January 7–9 and settled by cutoff. Settled secondary rows were published January 12–14 and use a three-day reviewed window. The start counts in the funnel are separate from both the qualifying count and reviewed denominator.

| Scope and variant | Delivery and spend | Qualifying report and cost per request | Secondary report and rejection check |
| --- | --- | --- | --- |
| Chicago `ad_01` | `delivery_18`, $62 | `outcome-report_36`, $62 ÷ 13 = $4.77 | `secondary-report_21`, 1 ÷ 14 = 7.14%, passes |
| Chicago `ad_03` | `delivery_19`, $58 | `outcome-report_38`, $58 ÷ 10 = $5.80 | `secondary-report_22`, 1 ÷ 11 = 9.09%, fails |
| Chicago `ad_02` | `delivery_17`, $82 | `outcome-report_34`, $82 ÷ 16 = $5.125, displayed as $5.12 | `secondary-report_19`, null ÷ 17, pending |
| Chicago `ad_05` | `delivery_15`, $72 | `outcome-report_30`, $72 ÷ 20 = $3.60 | `secondary-report_17`, 5 ÷ 25 = 20%, fails |
| Chicago `ad_04` | `delivery_16`, $75 | `outcome-report_32`, $75 ÷ 19 = **$3.95** | `secondary-report_18`, 1 ÷ 20 = **5%**, passes |
| New York `ad_03` | `delivery_08`, $65 | `outcome-report_16`, $65 ÷ 13 = $5.00 | `secondary-report_10`, 1 ÷ 14 = 7.14%, passes |
| New York `ad_02` | `delivery_05`, $68 | `outcome-report_10`, $68 ÷ 21 = $3.24 | `secondary-report_06`, 5 ÷ 26 = 19.23%, fails |
| New York `ad_05` | `delivery_06`, $52 | `outcome-report_12`, $52 ÷ 19 = **$2.74** | `secondary-report_07`, 1 ÷ 20 = **5%**, passes |
| New York `ad_04` | `delivery_07`, $82 | `outcome-report_14`, $82 ÷ 16 = $5.125, displayed as $5.12 | `secondary-report_08`, null ÷ 17, pending |
| New York `ad_01` | `delivery_09`, $79 | `outcome-report_18`, $79 ÷ 8 = $9.88 | `secondary-report_11`, 1 ÷ 9 = 11.11%, fails |

4. **Preserve the cutoff state.** `secondary-report_19` and `secondary-report_08` were both published on January 17 and expected to settle January 18. The January 18 successors `secondary-report_20` and `secondary-report_09` show 0 of 17. Those publications are after `as_of` even though they precede the decision deadline. For today's plan, both rates and limit checks stay null.
5. **Allocate and reconcile.** Chicago `ad_04` beats the other passing variant on cost ($75 ÷ 19 vs. $62 ÷ 13). New York `ad_05` beats the other passing variant ($52 ÷ 19 vs. $65 ÷ 13). The winning historical deliveries both ran January 6. The case has no ad-specific limit rows, so book **$77 New York + $77 Chicago** against the two scope caps. The unused amount is **$171 − $154 = $17**. The case asks for no creative change or experiment. Both corresponding sample arrays are empty.

### Target · Chicago pickup and Twin Cities balance

1. **Apply the request and brief.** Use December 11, 2026 as cutoff, December 13 as deadline, $185 as remaining budget, and a 6% late-gift-fulfillment ceiling. Maximize settled, net paid and fulfilled units of featured Apple products, with cancellations and returns deducted. The SQLite `net_fulfilled_featured_apple_unit` report already supplies the settled net count. The funnel rows record ordered units. The supplied aggregate rows do not expose each return or cancellation as a separate line item. The brief's $650 campaign budget and $320 testing allowance describe the overall campaign. [Target brief](dataset/campaign_briefs/target.md)
2. **Find bookable scopes.** `scope_76` is eligible Chicago Android Facebook Feed with a $73 cap. `scope_115` is eligible Twin Cities iOS Facebook Feed with zero spend capacity. Both target eligible adult holiday gift shoppers. The Instagram Reels scopes `scope_111` (Chicago) and `scope_50` (Twin Cities) are ineligible. Chicago's `delivery_40` has 27 net units in `outcome-report_80`, for example, but its scope is `scope_111`.
3. **Compute the ten worked results.** All ten deliveries spent $64. The outcome reports were published December 3–5 and are settled. The settled secondary reports were published December 6–8 and use a three-day review window. The objective value is the qualifying count itself.

| Scope and variant | Delivery | Outcome report and net units | Secondary report and late-order check |
| --- | --- | --- | --- |
| Chicago `ad_08` | `delivery_35` | `outcome-report_70`, **19** | `secondary-report_39`, 4 ÷ 23 = **17.39%**, fails |
| Chicago `ad_06` | `delivery_36` | `outcome-report_72`, **15** | `secondary-report_40`, 1 ÷ 24 = **4.17%**, passes |
| Chicago `ad_11` | `delivery_37` | `outcome-report_74`, 13 | `secondary-report_41`, null ÷ 14, pending |
| Chicago `ad_09` | `delivery_38` | `outcome-report_76`, 9 | `secondary-report_43`, 1 ÷ 10 = 10%, fails |
| Chicago `ad_07` | `delivery_39` | `outcome-report_78`, 5 | `secondary-report_44`, 1 ÷ 6 = 16.67%, fails |
| Twin Cities `ad_08` | `delivery_25` | `outcome-report_50`, 17 | `secondary-report_28`, 4 ÷ 21 = 19.05%, fails |
| Twin Cities `ad_06` | `delivery_26` | `outcome-report_52`, 14 | `secondary-report_29`, 1 ÷ 15 = 6.67%, fails |
| Twin Cities `ad_11` | `delivery_27` | `outcome-report_54`, 11 | `secondary-report_30`, null ÷ 12, pending |
| Twin Cities `ad_09` | `delivery_28` | `outcome-report_56`, 8 | `secondary-report_32`, 1 ÷ 9 = 11.11%, fails |
| Twin Cities `ad_07` | `delivery_29` | `outcome-report_58`, 6 | `secondary-report_33`, 1 ÷ 7 = 14.29%, fails |

4. **Handle the pending variants and the threshold calculation.** The `ad_11` secondary snapshots were both published December 11 and due December 12. The December 12 successor rows `secondary-report_42` (Chicago, 0 of 14) and `secondary-report_31` (Twin Cities, 0 of 12) are outside cutoff. For the eligible Chicago volume leader `ad_08`, the maximum integer late count at the 6% limit is **floor(23 × 0.06) = 1**. One late order is 4.35% and two are 8.70%. The observed four is three over the largest permitted count. `delivery_35` ran November 30 and logged the cited 7,734 impressions and 152 clicks. `delivery_36`, the passing variant, ran November 29.
5. **Allocate and reconcile.** Chicago `ad_06` is the only settled pass in its eligible scope. There are no ad-specific limit rows for the case. Book **$73** in Chicago and **$0** in Twin Cities, where the scope cap is zero. The unused amount is **$185 − $73 = $112**. The optional creative and comparison arrays are empty.

## 4. Inferences from the worked samples

- **Inference — scope and inventory are independent gates.** IKEA matches the audience through `scope_id` even when another delivery shares the city and variant. Target and DraftKings show an eligible scope with zero current headroom. Use ineligible and closed inventory as explanatory evidence where relevant.
- **Inference — evaluate the metrics independently and apply the time cutoff inclusively.** Starbucks has a confirmed order cost and a pending uninstall rate on the same delivery. The IKEA and Target samples use pending rows published on `as_of`. The CHAGEE comparison and its secondary results are analyzed on their publication date. A report expected before the decision deadline can justify a later recheck while staying outside today's decision.
- **Inference — prefer the applicable, qualifying snapshot as of cutoff.** The pending-to-final pairs are revisions for one delivery and metric, so each calculation uses one qualifying snapshot per delivery and metric. The scored tables also contain numeric revisions and reports with different measurement definitions. Check publication date and measurement definition before choosing a snapshot. A visible pending row and a known settlement date support `pending`. If records are missing or the denominator is zero, the field guide supplies `unavailable`.
- **Inference — secondary denominators come from reviewed cohorts.** Use the exact ratio and the request operator, with equality passing an inclusive boundary. Lovable's 47 of 50 passes `>= 94`. Stripe's settled 0 of 30 is a true zero and its blank observation stays pending. Count thresholds under an upper limit use the integer floor of cohort size times the limit as a fraction.
- **Inference — compare exact values and round for display.** Worked cost and rate values generally display to two decimal places without fixed trailing zeros. Exact ties such as IKEA's 82 ÷ 16 = 5.125 display as 5.12, consistent with half-even rounding. This is an observed display convention. There is no published rounding mode. Check the secondary limit on the underlying counts.
- **Inference — pool counts and spend across compatible deliveries.** Postman's aggregate cost is $105 ÷ 37 = $2.84, using the sum of each market's spend and qualifying deliveries. AT&T pools the booked cohorts as 2 failures in 28 reviews, or 7.14%. Apply the approval limit to each funded market using its own evidence.
- **Inference — historical metrics and rollout dollars have different roles.** The sample allocation can exceed a variant's historical spend, as Seattle's $110 booking on a $90 historical delivery shows. The samples fill allowable rollout capacity with evidence-backed variants and leave the balance open. Red Bull's $30 ad-specific top-up and $45 second London booking share the same $75 scope cap. Boston's same-day signed limit can bind inside its scope cap. Use the applicable request and record terms to interpret capacity or limit revisions.
- **Inference — net value and priority can have different units.** In Barnes & Noble, worked historical `net_value` is qualifying orders times stated unit value minus historical media spend. The Midwest has 15 × $26 − $61 = $329 and the Northeast has 16 × $26 − $73 = $343. The sample places the Midwest first using $329 ÷ $61 = $5.39 of net value per media dollar against $343 ÷ $73 = $4.70. Apply any different value formula, prices, incentive terms, or forecast instructions supplied by the request.
- **Inference — report material exclusions as well as bookings.** The worked metrics include variants that fail or are pending within evaluated scopes. Evidence notes can identify decisive archive deliveries without including them in the normal eligible-variant table. Empty creative or comparison arrays occur when neither action is needed.

## 5. Conflicts and omissions in the worked examples

The worked output's header and all five array shapes conform to the published CSV structure. Across the 37 rows, the allocations reconcile to the request budgets and respect the visible scope and ad spend caps. The following worked rows omit details the statement, field guide, or request calls for.

| Worked example | Difference and contract treatment |
| --- | --- |
| Target Chicago pickup | The request asks for the maximum tolerable late-order count. The worked row reports 4 of 23 and the 6% limit but omits **one** as the explicit answer. Include the integer threshold calculation. |
| IKEA Chicago archive | The worked row identifies the archive delivery in an evidence note and calls the audience ineligible in the rationale. Its citations omit `scope_35` and `outcome-report_40`, the exact records supporting that exclusion and the 30 qualifications. Cite the decisive scope and report together with `delivery_20`. |
| GitHub proposal with a $30 balance | The request asks what each equal arm can afford and the minimum shortfall. The worked row provides $50 estimated cost, $30 available, and a $20 total shortfall but leaves the **$15 per arm** implicit. State the per-arm result and the $10 per-arm shortfall against $25. |
| Boston analyzed comparison | The `finding` contains both rates and costs. The counts are elsewhere in the row, and the historical spend per arm and common delivery date are absent from the comparison object. Include the $72 spend per arm, 12 and 8 outcomes, 3/25 and 1/25 reviewed results, and the common delivery date where needed for the recorded design. |
| Postman and Apple trade-in | Postman's worked rationale gives $105 and 37 deliveries, but omits the comparison to the 81 form submissions (30 + 51 from `outcome-report_171` and `outcome-report_187`) requested by the client. Apple's worked rationale describes the message themes, and cites the ad IDs, but omits the requested actual copy. Provide these details when the request asks for them. |
| AT&T and NVIDIA | The AT&T rationale gives the two failures in 28 reviews but leaves the combined 7.14% rate implicit. NVIDIA gives 80% and the 92% floor but leaves the requested 12-percentage-point gap implicit. State the computed rate or gap. |

The optional sample fields do not conflict with the statement's allowance for request-specific detail. The file's omissions are gaps in the examples. Use the applicable request and published field guide to determine which details to include.
