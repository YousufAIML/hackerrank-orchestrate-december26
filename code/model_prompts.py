"""Versioned, strict response contracts for every Phase 4 model role."""

PROMPT_VERSION = "phase4-10"
SCHEMA_VERSION = "phase4-10"


def obj(fields):
    return {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}


def arr(item):
    return {"type": "array", "items": item}


def nullable_obj(fields):
    schema = obj(fields)
    schema["type"] = ["object", "null"]
    return schema


TEXT = {"type": "string"}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}
NULLABLE_TEXT = {"type": ["string", "null"]}
NULLABLE_INT = {"type": ["integer", "null"]}
CITATION = obj({"source_id": TEXT, "quote": TEXT})
PLACEMENT = obj({"scope_id": TEXT, "ad_id": TEXT, "mapping_ids": arr(TEXT)})
TARGET = obj({"kind": {"type": "string", "enum": ["case", "scope", "placement"]},
              "scope_id": NULLABLE_TEXT, "ad_id": NULLABLE_TEXT, "mapping_ids": arr(TEXT)})
CREATIVE_REQUIREMENT = {"type": "string", "enum":
    ["copy", "image", "visual_frames", "video_frame", "video_interval", "audio"]}
NULLABLE_REQUIREMENT = {"type": ["string", "null"], "enum": [*CREATIVE_REQUIREMENT["enum"], None]}
PURPOSE = {"type": "string", "enum": ["current_booking", "future_test"]}

SCHEMAS = {
    "interpret": obj({
        "booking": obj({"mode": {"type": "string", "enum": ["divisible", "indivisible", "uncertain"]},
            "target": TARGET, "citation": CITATION, "max_options": NULLABLE_INT, "option_limit_ids": arr(TEXT)}),
        "record_mappings": arr(obj({"mapping_id": TEXT,
            "kind": {"type": "string", "enum": ["scope", "ad", "event", "metric", "case"]},
            "citation": CITATION, "criteria": arr(obj({"field": TEXT, "value": TEXT, "citation": CITATION})),
            "record_ids": arr(TEXT), "judgment": {"type": "string", "enum": ["matching", "uncertain"]}})),
        "material_gate": obj({"state": {"type": "string", "enum": ["clear", "blocked", "needs_review"]},
                              "reason": TEXT, "citations": {**arr(CITATION), "minItems": 1}, "target": TARGET, "purpose": PURPOSE}),
        "restrictions": arr(obj({"kind": TEXT, "state": {"type": "string", "enum": ["clear", "blocked", "uncertain"]},
                                  "reason": TEXT, "citation": CITATION, "target": TARGET, "purpose": PURPOSE,
                                  "inspection_check_id": NULLABLE_TEXT,
                                  "inspection_requirement": NULLABLE_REQUIREMENT})),
        "snapshot_hints": arr(obj({"kind": {"type": "string", "enum":
            ["primary_series", "secondary_window", "latest_secondary"]}, "value": TEXT,
            "metric": TEXT, "unit": TEXT, "target": TARGET, "citation": CITATION,
            "attachment": nullable_obj({"context": CITATION, "metric_mapping_id": TEXT, "metric_quote": TEXT,
                "instruction_quote": TEXT, "target_mapping_ids": arr(TEXT)})})),
        "minimum_qualifying_counts": arr(obj({"minimum": INT, "event": TEXT,
            "condition": {"type": "string", "enum": ["all", "unproven_option"]},
            "count_grain": {"type": "string", "enum": ["placement", "scope", "case"]},
            "target": TARGET, "citation": CITATION, "unproven_interpretation": nullable_obj({
                "kind": {"type": "string", "enum": ["explicit_current_designation", "defined_count_rule", "unresolved"]},
                "citation": CITATION, "record_ids": arr(TEXT), "count_cutoff": NULLABLE_INT})})),
        "monetary_terms": arr(obj({"kind": {"type": "string", "enum": ["contribution", "incentive"]},
                                   "value_usd": TEXT, "unit": TEXT, "citation": CITATION,
            "placement": nullable_obj({"scope_id": TEXT, "ad_id": TEXT, "mapping_ids": arr(TEXT)}),
            "option_id": NULLABLE_TEXT})),
        "shared_caps": arr(obj({"cap_id": TEXT, "members": arr(PLACEMENT), "max_spend_usd": TEXT,
                                "effective_on": TEXT, "reported_on": TEXT, "citation": CITATION})),
        "fixed_options": arr(obj({"option_id": TEXT, "placement": PLACEMENT, "price_usd": TEXT,
                                  "projection": obj({"kind": {"type": "string", "enum": ["historical_floor"]},
                    "delivery_id": TEXT, "citation": CITATION}), "citation": CITATION})),
        "exclusive_groups": arr(obj({"option_ids": arr(TEXT), "citation": CITATION})),
        "blocked_placements": arr(obj({"placement": PLACEMENT, "citation": CITATION})),
        "creative_checks": arr(obj({"check_id": TEXT, "ad_id": TEXT, "target": TARGET, "purpose": PURPOSE,
            "requirement": CREATIVE_REQUIREMENT,
            "start_ms": NULLABLE_INT, "end_ms": NULLABLE_INT, "citation": CITATION,
            "strict_time": BOOL, "time_record_ids": arr(TEXT),
            "condition": {"type": "string", "enum": ["none", "confirmed_zero"]}})),
    }),
    "definition": obj({
        "relation": {"type": "string", "enum": ["matching", "upstream", "incompatible", "uncertain"]},
        "series_key": TEXT, "authority_rank": INT, "reason": TEXT,
        "brief_quote": TEXT, "definition_quote": NULLABLE_TEXT, "inherit_brief": BOOL,
        "supersessions": arr(obj({"older_report_id": TEXT, "newer_report_id": TEXT,
                                  "quote": TEXT, "reason": TEXT})),
    }),
    "creative": obj({
        "clearance": {"type": "string", "enum": ["clear", "blocked", "uncertain"]},
        "reason": TEXT,
        "observations": arr(obj({"ad_id": TEXT, "source_id": TEXT, "quote": NULLABLE_TEXT,
                                 "frame_id": NULLABLE_TEXT, "description": TEXT})),
    }),
    "rationale": obj({"fact_ids": arr(TEXT)}),
}

PROMPTS = {
    "interpret": (
        "Always declare booking.mode with its scope/case target and an exact request citation. "
        "Use indivisible for whole blocks or full-budget alternatives, regardless of wording. "
        "For indivisible booking list EVERY applicable current signed quote in booking.option_limit_ids "
        "and an executable fixed_options entry per quote. max_options records any at-most-one rule. "
        "Use uncertain and hold if option coverage or mode is unresolved. Never substitute divisible funding. "
        "An option's price_usd is its quoted whole price. Cite the active ad-limit reason and resolve its "
        "placement from that signed record. For an ad-limit-backed fixed option use mapping_ids=[]; "
        "code validates the record's own scope/ad join, so no prose ID selector is needed. projection contains kind=historical_floor, the historical delivery_id "
        "and the exact request span authorizing projection and rounding down. DO NOT calculate or return "
        "projected_outcomes. Code computes floor(price * selected confirmed outcomes / historical spend). "
        "Finance in ad-limit reasons is placement/option scoped: monetary_terms use placement, option_id "
        "(or null for all options there), kind contribution/incentive, unit USD_per_outcome and a quote "
        "containing the kind, exact dollar amount and per-unit wording. Cite whole signed terms. "
        "Global CSV finance uses placement=null, option_id=null and unit=USD. CSV values cannot be overridden. "
        "Independent option exclusion groups reference declared option IDs, with a request citation. "
        "material_gate.citations MUST contain at least one exact supporting request-question or brief "
        "prose citation even when state=clear. Cite the scope of the booking as context for a clear "
        "gate. An empty list or CSV-only citations is invalid. Do not manufacture supporting prose. "
        "Extract only terms supported by exact substrings of the supplied request or brief. "
        "Each citation must name its source_id and copy an exact nonempty quote from the request question, "
        "the canonical JSON request fields, or brief text. Use the request source_id for either request part. "
        "For CSV citations copy a complete canonical key:value pair including quotes, or its exact unique value. "
        "Use campaign_id for case membership, success_event for event, secondary_metric for metric, "
        "outcome_value_usd for contribution and incentive_cost_usd for incentive. For a CSV "
        "secondary_metric_guardrail cite the complete adjacent limit, metric and operator pairs. "
        "Cite prose for gate reasoning, other restrictions, counts, timing, caps and creative instructions. "
        "Use the request source_id or its campaign brief as witness only for that case's campaign link. "
        "Use mapping_ids on each mapped target or placement: one case or scope mapping and, for a placement, "
        "one ad mapping. Add exactly one event mapping for a minimum or primary series, or one metric mapping "
        "for a secondary hint. Match snapshot attachment IDs. Use [] for an unmapped target or a clear "
        "case gate. References select descriptions, never one candidate from an ambiguous description. "
        "Use only the mappings needed by your claims. Descriptive ambiguity alone does not create a restriction. "
        "For a count identifying one audience cite region and outcome_count together with their witnesses. "
        "Use comparison_assignment records with complete=true for completed comparison membership. "
        "For each compared ad map the source description of the arms using field comparison_arm and the "
        "exact comparison_id/arm_id value shown in mapping_catalog. Cite both comparison_id and delivery_id "
        "as record_ids. Do not infer membership from primary_state. Use the exact joined scope/ad for checks. "
        "Adjacent or overlapping visible segments from one delivery may cover a requested video interval. "
        "Use active_inventory for current requirements. Keep inspection uncertainty local to its placement. "
        "Give every creative_checks entry a unique check_id. A restriction that is ONLY waiting for "
        "that inspection must have kind=pending_creative_inspection, state=uncertain, "
        "inspection_check_id equal to that declared check_id, and inspection_requirement equal to its "
        "requirement. Reuse the exact same target, purpose, source_id and citation quote. Code validates "
        "this explicit association. Independent business restrictions must have both inspection fields null. "
        "Never link booking authorization, inventory capacity, audio or copy obligations to a different "
        "visual check. Use separate declared checks for independent creative requirements. "
        "Represent a visual check in creative_checks with the exact instruction citation. Avoid duplicating "
        "pending local inspection as a scope-wide gate. A clear overall gate means no independent case-wide "
        "restriction; local creative checks still gate their placements until inspected. "
        "Identify material restrictions and their state. A clear gate requires evidence that all material "
        "restrictions are resolved; use needs_review whenever uncertain. Keep CSV fields authoritative. "
        "Map human descriptions to existing scope/ad/event/metric records with record_mappings. "
        "Cite the original language and each discriminator's exact span, choose normalized catalog field "
        "values, and cite record IDs witnessing those fields. The original prose need not contain internal "
        "IDs or metric names. Code recomputes all candidates; Chicago alone cannot choose between "
        "audiences. Eligibility is a funding gate, never an ambiguity tie-break. Mark uncertain mappings. "
        "mapping_catalog lists allowable fields with values and record witnesses, including joined "
        "outcome_count, latest visible primary_state, and qualification_history=previously_pending. "
        "These are record facts, not semantic compatibility decisions or permission to fund. Use an "
        "internal-ID selector only if that ID is explicitly referenced by the original source. "
        "For an unproven-option minimum preserve condition=unproven_option and supply a source-supported "
        "unproven_interpretation. A past pending report does NOT establish unproven status. Use "
        "defined_count_rule only for an explicit source definition using a confirmed-count cutoff, or "
        "explicit_current_designation only for a current active limit with an explicit current unproven "
        "designation. If the source does not define which options are unproven, return unresolved, "
        "cite the generic requirement, use no record_ids and a null count_cutoff; do not invent a policy. "
        "Never spread a targeted condition to established options. Record conditional minima only in "
        "minimum_qualifying_counts. Code checks them per placement. Do not duplicate the condition as an "
        "additional restriction or unresolved material gate. Leave the separate gate clear if there is no "
        "independent unresolved requirement. CSV secondary compliance is also checked by code. "
        "Use a case mapping with campaign_id for a booking-wide conditional rule. Cite the campaign field "
        "for the case mapping and the exact instruction plus outcome definition for the minimum. "
        "Describe quantities using their stated units; code normalizes small written day numbers. "
        "Separate current_booking restrictions from optional future_test questions. Each restriction and "
        "creative check needs a cited target. Case-wide holds require explicit all-placement or entire-booking "
        "language. Local uncertainty affects only its cited placement/scope. Extract minimum qualifying "
        "counts with the exact event, count grain and target. Snapshot hints require the exact metric, "
        "a cited day unit, publication instruction or series label, and applicability; a dollar number "
        "cannot authorize days. Do not synthesize series keys. "
        "Each mapped snapshot hint must attach its exact instruction to its metric and target: provide "
        "a narrow exact context, a metric_mapping_id with an exact metric_quote from that mapping, "
        "instruction_quote, and the selected scope/ad/case target_mapping_ids. Latest video or inventory "
        "never means latest secondary audit. Keep antecedents and market context in the attachment. "
        "For money use decimal strings and unit USD. Do not invent IDs, dates, option prices, projected "
        "volumes, or shared caps. Empty arrays are allowed. Creative checks must state the actual copy, "
        "image, frame, interval or audio requirement. Distinguish an optional future test from a material "
        "requirement for today's booking. Do not compute metrics or decide allocations. "
        "A request to cite a timestamp, image detail, or copy identifies evidence, not an exact-time or "
        "continuous-playback requirement. Use visual_frames with strict_time=false and served window "
        "bounds for visual booking criteria supported by sampled frames. Use video_frame plus strict_time=true "
        "only for an explicit exact-playback-time requirement. Use video_interval only when booking terms "
        "require continuous or entire-interval compliance. Never downgrade such actual requirements. "
        "Nominal timing cannot prove exact playback time. Ordinary timestamp citations are approximate. "
        "Approximate observations remain available when strict clearance is uncertain. "
        "Preserve a follow-up test's settled-zero prerequisite as condition=confirmed_zero."
    ),
    "definition": (
        "Scope eligibility and capacity are funding gates owned by code. Never mark a measurement uncertain "
        "or incompatible merely because another scope is ineligible. Judge meaning and cohort separately. "
        "Supersessions may ONLY name newer_report_id whose annotation equals THIS call's "
        "measurement_definition. For a null annotation emit supersessions=[] even when other reports "
        "in context have final annotations. Do not repeat another definition role's edges. "
        "Classify measurement_definition against the brief qualifying outcome. Return matching, upstream, "
        "incompatible, or uncertain, with exact brief/definition quotes. Row pending status is separate. "
        "A missing annotation MAY inherit the brief meaning with inherit_brief=true and relation=matching "
        "when the exact requested event, outcome stage, client campaign, scope and delivery lineage identify "
        "the qualifying event and there is no contradictory cohort evidence. Do not require the annotation "
        "to repeat the brief. Return uncertain if lineage or meaning remains unclear. Use inherit_brief=false "
        "otherwise. Null definition requires definition_quote=null. A later explicit authoritative annotation "
        "may supersede older unannotated or unfinished reports of the same delivery/cohort. List supersessions "
        "with exact older/newer report IDs, a quote from this newer measurement_definition supporting "
        "reconciliation or final authority, and a reason explaining the same-event/cohort replacement. "
        "Do not equate newer with authoritative or merge incompatible cohorts. Return [] without support. "
        "Series_key identifies the same qualifying cohort across definition revisions, including inherited "
        "brief meaning. Keep matching revisions of the same cohort under the SAME key. Use authority_rank "
        "to distinguish authoritative revisions from preliminary sources. Distinct cohorts must have distinct "
        "keys. A final reconciled definition can have "
        "higher authority than an unresolved earlier definition. A newer authoritative pending report "
        "replaces a prior count and never authorizes fallback. Do not classify an open qualification review "
        "as incompatible solely because its count is pending. Classification and supersession remain "
        "runtime semantic judgments checked against the supplied record lineage."
    ),
    "creative": (
        "Evaluate the ad against active_inventory reasons for this placement. Served segment records establish "
        "timing coverage only. Cite the supplied frames for visual details. Nominal time is approximate. "
        "For visual_frames decide only the stated visual booking criterion from the sampled evidence. "
        "Keep unseen intervals and audio explicitly unassessed. A sample can establish a visible prohibited "
        "feature. Do not claim whole-playback clearance. A separate current creative check is resolved "
        "by this inspection if and only if it has the same target and exact instruction citation. "
        "Inspect only the supplied ad copy and actual image/video frames. For a copy observation, "
        "set source_id to the exact ad_id, frame_id to null, and quote to an exact nonempty contiguous "
        "substring of ad_copy or cta. Never use the field name ad_copy as a source_id. For a frame "
        "observation, set source_id to that frame's source_id, frame_id to its exact frame_id, and quote "
        "to null. Describe only visible or copied "
        "details; do not infer unseen video intervals. Sparse frames cannot clear a whole interval. "
        "Audio is unavailable. Keep coverage gaps uncertain. Do not "
        "calculate metrics or attribute a comparison result to one creative element."
    ),
    "rationale": (
        "Select fact_ids from rationale_facts for a concise explanation; include every required_fact_id. "
        "Return IDs only. Code renders their exact signed numbers, metric associations and placements. "
        "Do not write numerical prose, calculate, or invent fact IDs."
    ),
}
