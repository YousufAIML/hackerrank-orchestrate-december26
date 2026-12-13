"""Small cold/warm runtime probe; reads no worked answers and prints no credentials."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "code"))

from agent import run_case
from data import DATASET, DatasetReader, read_requests
from model import ModelConfig, ModelGateway
from smoke_artifacts import SmokeArtifacts


def summarize(cases, label):
    records = [record for case in cases for record in case.calls]
    charged = [record for record in records if not record.cache_hit]
    costs = [record.estimated_cost_usd for record in charged]
    return {
        "pass": label,
        "model_calls": sum(record.attempts for record in charged),
        "role_cache_misses": len(charged),
        "cache_hits": sum(record.cache_hit for record in records),
        "retries": sum(max(0, record.attempts - 1) for record in charged),
        "input_tokens": sum(record.input_tokens for record in charged),
        "output_tokens": sum(record.output_tokens for record in charged),
        "provider_cached_input_tokens": sum(record.provider_cached_input_tokens for record in charged),
        "usage_complete": all(record.usage_complete for record in charged),
        "roles_with_missing_usage": [record.role for record in charged if not record.usage_complete],
        "estimated_cost_usd": str(sum(costs, Decimal(0))) if all(
            cost is not None for cost in costs) else None,
        "cases": [{"case_id": case.plan.case_id,
                   "allocations": len(case.plan.allocations),
                   "balance_usd": str(case.plan.unallocated_budget_usd),
                   "review_reason_count": len(case.plan.review_reasons) + len(case.review_reasons),
                   "review_reasons": list(case.plan.review_reasons) + list(case.review_reasons),
                   "definition_relations": [item.relation for item in case.definition_judgments],
                   "creative_clearances": [{"ad_id": item.ad_id, "requirement": item.requirement,
                                            "requirement_id": item.requirement_id,
                                            "clearance": item.clearance, "coverage_gaps": list(item.coverage_gaps)}
                                           for item in case.creative_reviews],
                   "call_roles": [record.role for record in case.calls],
                   "call_errors": [error for record in case.calls for error in record.errors]}
                  for case in cases],
    }


def run_smoke(requests, reader, config, run_dir, *, transport=None, cache_only=False, max_attempts=1):
    """Persist diagnostics before returning; cache-only never invokes a transport."""
    run_dir = Path(run_dir)
    if cache_only:
        if not (run_dir / "cache").is_dir():
            raise ValueError("cache-only requires an existing run cache")
        artifact_root = run_dir / ("replay-" + uuid4().hex[:8])
    else:
        run_dir.mkdir(parents=True, exist_ok=False)
        artifact_root = run_dir
    secret = config.api_key
    if cache_only:
        config = replace(config, api_key="")
    artifacts = SmokeArtifacts(artifact_root, (secret,))
    artifacts.write("manifest.json", {"cases": [request.case_id for request in requests],
                    "provider": config.provider, "models": config.models, "efforts": config.efforts,
                    "cache_only": cache_only, "max_attempts": max_attempts,
                    "warm_provider_access": False, "purpose": "smoke diagnostics; not scored traces"})
    results = {}
    for label in (("cache_only",) if cache_only else ("cold", "warm")):
        local_config = config if label == "cold" and not cache_only else replace(config, api_key="")
        gateway = ModelGateway(local_config, run_dir / "cache", transport,
                               artifacts=SmokeArtifacts(artifact_root / label, (secret,)),
                               allow_provider=not cache_only and label == "cold", max_attempts=max_attempts)
        cases = []
        for request in requests:
            case = run_case(request, reader, gateway)
            cases.append(case)
            # Preserve each completed case's accounting before starting another case.
            artifacts.write(label + "/summary.json", summarize(cases, label))
        results[label] = summarize(cases, label)
        artifacts.write(label + "/summary.json", results[label])
    result = {"status": "completed", "artifact_directory": str(artifact_root), **results}
    result = artifacts.sanitize(result)
    artifacts.write("summary.json", result)
    return result


def representative_requests():
    """First CSV-order matches to declared coverage needs, selected without answer labels."""
    requests = (*read_requests(DATASET / "sample_marketing_requests.csv"), *read_requests())
    requirements = (("natural-language mapping", "city name alone"),
                    ("conditional minimum", "before funding an unproven option"),
                    ("snapshot/creative applicability", "actual clips against the latest inventory note"))
    chosen = [next(row for row in requests if wording in row.question) for _, wording in requirements]
    if len({row.case_id for row in chosen}) != len(chosen):
        raise ValueError("representative coverage selection must use distinct examples")
    return tuple(chosen)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", type=int, choices=(1, 2, 3), default=2)
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--cache-only", action="store_true")
    parser.add_argument("--representative", action="store_true")
    parser.add_argument("--case-id", help="Run exactly this request, without reading sample answers")
    parser.add_argument("--max-attempts", type=int, choices=(1, 2), default=1)
    args = parser.parse_args()
    config = ModelConfig.load()
    if args.cache_only and args.run_dir is None:
        parser.error("--cache-only requires --run-dir")
    if not config.api_key and not args.cache_only:
        print(json.dumps({"status": "skipped", "reason": "LLM_API_KEY is not configured"}))
        return
    requests = (representative_requests()[:args.cases] if args.representative else
                sorted(read_requests(DATASET / "sample_marketing_requests.csv"),
                       key=lambda request: request.case_id)[:27][:args.cases])
    if args.case_id is not None:
        matches = {r.case_id: r for r in (*read_requests(DATASET / "sample_marketing_requests.csv"), *read_requests())}
        if args.case_id not in matches or args.representative:
            parser.error("--case-id must exist and cannot be combined with --representative")
        requests = (matches[args.case_id],)
    run_dir = args.run_dir or ROOT / ".smoke_runs" / (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex[:8])
    # Persistent diagnostic artifacts belong only under the ignored smoke root.
    if not run_dir.resolve().is_relative_to((ROOT / ".smoke_runs").resolve()):
        parser.error("--run-dir must be under the ignored .smoke_runs directory")
    with DatasetReader() as reader:
        result = run_smoke(requests, reader, config, run_dir, cache_only=args.cache_only,
                           max_attempts=args.max_attempts)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
