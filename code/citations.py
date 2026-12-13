"""Resolve exact source spans under the consuming claim's field policy."""
from dataclasses import dataclass

from data import Request, current_ad_limits, visible_assignments
from model import ModelCallError, canonical


SECONDARY_FIELDS = ("secondary_limit_pct", "secondary_metric", "secondary_operator")


@dataclass(frozen=True)
class SourceSpan:
    source_id: str
    container: str
    start: int
    end: int
    text: str
    fields: tuple[str, ...] = ()


def request_payload(request: Request) -> dict:
    return {"source_id": request.case_id, "question": request.question,
            "as_of": str(request.as_of), "deadline": str(request.decision_deadline),
            "campaign_id": request.campaign_id, "budget_usd": str(request.budget_usd),
            "objective": request.objective, "success_event": request.success_event,
            "outcome_value_usd": str(request.outcome_value_usd) if request.outcome_value_usd is not None else None,
            "incentive_cost_usd": str(request.incentive_cost_usd) if request.incentive_cost_usd is not None else None,
            "secondary_metric": request.secondary_metric, "secondary_operator": request.secondary_operator,
            "secondary_limit_pct": str(request.secondary_limit_pct)}


def resolve_citation(evidence, source_id, quote, *, fields=(), target=None):
    """Default to prose only. Structured evidence must match the entire requested field set."""
    request = evidence.request
    if not isinstance(quote, str) or not quote.strip():
        raise ModelCallError("empty source citation")
    if source_id == request.source.source_id:
        if fields:
            payload = request_payload(request)
            if all(name not in ("question", "source_id") and payload.get(name) is not None for name in fields):
                # Canonical key/value pairs must be adjacent and complete, including the operator.
                token = canonical({name: payload[name] for name in fields}).decode()[1:-1]
                body = canonical(payload).decode()
                start = body.find(token)
                if start != -1 and quote == token:
                    return SourceSpan(source_id, "request.fields", start, start + len(token), quote, fields)
                if start != -1 and len(fields) == 1 and quote == payload[fields[0]]:
                    if list(payload.values()).count(quote) != 1:
                        raise ModelCallError("ambiguous bare CSV value requires its field name")
                    start += len(canonical(fields[0]).decode()) + 2
                    if body[start:start + len(quote)] == quote:
                        return SourceSpan(source_id, "request.fields", start, start + len(quote), quote, fields)
            if quote in payload.values() and quote != request.question:
                raise ModelCallError("CSV value belongs to a different field")
        container, body = "request.question", request.question
    elif source_id == evidence.brief.source.source_id:
        container, body = "brief.text", evidence.brief.text
    elif fields == ("comparison_arm",):
        arms = [a.arm for a in visible_assignments(evidence) if a.complete and
                a.arm.comparison_id == source_id and quote == a.arm.arm_id]
        if len(arms) != 1:
            raise ModelCallError("comparison citation does not identify a visible assigned arm")
        return SourceSpan(source_id, "ab_tests.arm_id", 0, len(quote), quote, fields)
    else:
        rows = [row for placement, revisions in current_ad_limits(evidence) for row in revisions
                if row.limit_id == source_id and target is not None and target.kind == "placement"
                and placement == (target.scope_id, target.ad_id)]
        if fields or len(rows) != 1 or not rows[0].reason:
            raise ModelCallError("unknown or inapplicable citation source")
        container, body = "ad_limits.reason", rows[0].reason
    if quote not in body:
        raise ModelCallError("citation lacks exact prose or matching CSV field support" +
                             (" for " + ", ".join(fields) if fields else ""))
    start = body.index(quote)
    return SourceSpan(source_id, container, start, start + len(quote), quote)


def supported_citation(evidence, source_id, quote, *, fields=(), target=None):
    try:
        resolve_citation(evidence, source_id, quote, fields=fields, target=target)
    except ModelCallError:
        return False
    return True
