"""Source attachment checks for conditional minima and snapshot instructions."""
from dataclasses import dataclass
import re

from data import current_ad_limits
from citations import supported_citation
from record_mappings import cited_number


@dataclass(frozen=True)
class UnprovenInterpretation:
    kind: str
    source_id: str
    quote: str
    record_ids: tuple[str, ...] = ()
    count_cutoff: int | None = None


@dataclass(frozen=True)
class SnapshotAttachment:
    source_id: str
    context: str
    metric_mapping_id: str
    metric_quote: str
    instruction_quote: str
    target_mapping_ids: tuple[str, ...]


def _current_designations(evidence, target):
    current = []
    for placement, latest in current_ad_limits(evidence):
        if not target.matches(placement):
            continue
        # Equally current contradictory terms cannot establish an option's designation.
        if len({(row.reason, row.max_spend_usd, row.remaining_capacity) for row in latest}) == 1:
            current.extend(latest)
    return current


def unproven_policy_supported(evidence, rule):
    policy = rule.unproven_interpretation
    if policy is None or not supported_citation(evidence, policy.source_id, policy.quote):
        return False
    if not re.search(r"\bunproven\b", policy.quote, re.I):
        return False
    if policy.kind == "unresolved":
        return not policy.record_ids and policy.count_cutoff is None
    if policy.kind == "defined_count_rule":
        return (not policy.record_ids and type(policy.count_cutoff) is int and policy.count_cutoff >= 0 and
                cited_number(policy.quote, policy.count_cutoff, "outcomes") and
                bool(re.search(r"\b(?:means|defined|when|while|consider|treat)\b", policy.quote, re.I)) and
                bool(re.search(r"\b(?:fewer than|less than|below)\b", policy.quote, re.I)))
    if policy.kind == "explicit_current_designation":
        current = {row.limit_id: row for row in _current_designations(evidence, rule.target)}
        return (policy.count_cutoff is None and bool(policy.record_ids) and
                set(policy.record_ids) <= set(current) and all(re.search(
                    r"\b(?:currently unproven|status\s*[:=]\s*unproven)\b", current[key].reason or "", re.I)
                    for key in policy.record_ids))
    return False


def unproven_applies(evidence, rule, placement, facts):
    """True/False are supported interpretations; None means applicability needs review."""
    if not unproven_policy_supported(evidence, rule):
        return None
    policy = rule.unproven_interpretation
    if policy.kind == "unresolved":
        return None
    if policy.kind == "explicit_current_designation":
        return True if any(row.limit_id in policy.record_ids and (row.scope_id, row.ad_id) == placement
                           for row in _current_designations(evidence, rule.target)) else None
    if len(facts) != 1 or facts[0].qualifying_status != "confirmed" or facts[0].qualifying_count is None:
        return None
    return facts[0].qualifying_count < policy.count_cutoff


def snapshot_attachment_problem(evidence, hint):
    link = hint.attachment
    if link is None or not supported_citation(evidence, link.source_id, link.context):
        return "mapped snapshot instruction lacks an exact attachment context"
    if link.source_id != hint.authority.source_id or hint.authority.quote not in link.context:
        return "snapshot instruction and authority do not share a source context"
    metrics = [item for item in hint.target.bindings if item.mapping_id == link.metric_mapping_id and
               item.kind == ("event" if hint.kind == "primary_series" else "metric")]
    if len(metrics) != 1 or not link.metric_quote or link.metric_quote not in metrics[0].quote:
        return "snapshot instruction is not attached to its mapped metric description"
    if metrics[0].source_id != link.source_id or link.metric_quote not in link.context:
        return "snapshot metric antecedent is outside the instruction context"
    if not link.instruction_quote or link.instruction_quote not in hint.authority.quote:
        return "snapshot directive is absent from its cited authority"
    targets = [item for item in hint.target.bindings if item.kind in ("scope", "ad", "case")]
    if set(link.target_mapping_ids) != {item.mapping_id for item in targets}:
        return "snapshot instruction target attachment differs from its mapped target"
    start = link.context.index(link.instruction_quote)
    if hint.kind == "latest_secondary":
        marker = re.search(r"\blatest\b", link.instruction_quote, re.I)
    elif hint.kind == "secondary_window":
        marker = next((match for match in re.finditer(r"\b(?:\d+|[a-z]+)(?:-|\s+)days?\b",
                       link.instruction_quote, re.I) if hint.value.isdecimal() and
                       cited_number(match.group(), int(hint.value), "days")), None)
    else:
        marker = re.search(re.escape(hint.value), link.instruction_quote)
    if marker is None:
        return "snapshot directive does not contain its declared instruction or units"
    position = start + marker.start()
    # A nearer market in the instruction context cannot be borrowed by a different target.
    markets = [(match.start(), scope.scope_id) for scope in evidence.scopes if scope.region
               for match in re.finditer(re.escape(scope.region), link.context, re.I) if match.start() <= position]
    if markets:
        nearest = max(at for at, _ in markets)
        possible = {scope_id for at, scope_id in markets if at == nearest}
        if hint.target.kind == "case" or not any(hint.target.matches((scope, hint.target.ad_id)) for scope in possible):
            return "snapshot directive is attached to another or a narrower market"
    if hint.target.kind != "case" and not all(item.source_id == link.source_id and item.quote in link.context
                                              for item in targets):
        return "snapshot target description is outside the instruction context"
    if hint.kind == "latest_secondary":
        latest = re.search(r"\blatest\b", link.instruction_quote, re.I)
        if not latest:
            return "latest-publication instruction is absent"
        if re.search(r"\blatest\s+(?:(?:published|available|supplied|current)\s+)?"
                     r"(?:video|clip|image|creative|inventory|artwork|caption)\b", link.instruction_quote, re.I):
            return "latest media/inventory instruction cannot authorize a secondary audit snapshot"
        latest_at = position
        metric_at = link.context.find(link.metric_quote)
        gap = (link.context[metric_at + len(link.metric_quote):latest_at] if metric_at < latest_at else
               link.context[latest_at + len(latest.group()):metric_at])
        allowed = {"use", "its", "the", "this", "audit", "report", "snapshot", "published", "signed",
                   "available", "before", "booking", "for", "of", "check", "apply", "choose", "read"}
        if set(re.findall(r"\b[a-z]+\b", gap.lower())) - allowed:
            return "latest instruction has intervening subject matter; metric attachment needs review"
    return None


def playback_requirements(text):
    exact = bool(re.search(r"\b(?:exact|precise|frame-accurate)\s+(?:playback\s+)?"
                           r"(?:time|timestamp|frame)|\bat exactly \d", text, re.I))
    continuous = bool(re.search(r"\b(?:throughout|every frame|continuous(?:ly)?|entire playback|"
                                r"whole video|entire (?:video|clip|interval))\b", text, re.I))
    return exact, continuous


def playback_terms(evidence, target=None):
    return evidence.request.question + "\n" + evidence.brief.text + "\n" + "\n".join(
        row.reason or "" for placement, rows in current_ad_limits(evidence)
        if target is None or target.matches(placement) for row in rows)


def strict_time_downgrade_problem(evidence, quote, target=None):
    exact, _ = playback_requirements(playback_terms(evidence, target))
    if exact:
        return "source requires strict timing; approximate observations cannot certify that requirement"
    return None
