"""Production case planner and complete CSV command.

Run: python -B code/main.py --requests dataset/sample_marketing_requests.csv
     --output .runs/sample/output.csv --run-dir .runs/sample
Add --cache-only to replay an existing validated cache without provider access.
"""

from __future__ import annotations

from data import DatasetReader, Request
from evidence import DefinitionJudgment, SnapshotIntent, select_snapshots
from metrics import MetricIntent
from planning import Plan, PlanningIntent, allocate


def plan_case(request: Request, reader: DatasetReader, *,
              snapshot_intent: SnapshotIntent = SnapshotIntent(),
              definition_judgments: tuple[DefinitionJudgment, ...] = (),
              metric_intent: MetricIntent = MetricIntent(),
              planning_intent: PlanningIntent = PlanningIntent()) -> Plan:
    evidence = reader.load_case(request)
    selected = select_snapshots(evidence, snapshot_intent, definition_judgments)
    return allocate(evidence, selected, metric_intent, planning_intent)


def plan_case_runtime(request: Request, reader: DatasetReader, gateway):
    """Phase 4 production path; the deterministic plan_case remains injectable for tests."""
    from agent import run_case
    return run_case(request, reader, gateway)


def run(requests_path, output_path, run_dir, *, cache_only=False, max_attempts=2, cache_dir=None,
        requests_override=None):
    """Run ordered requests through the same case API used by diagnostics."""
    import argparse
    import hashlib
    import json
    from dataclasses import asdict
    from decimal import Decimal
    from pathlib import Path
    from agent import run_case
    from campaign_tools import CampaignTools
    from data import read_requests, visible_as_of
    from model import ModelConfig, ModelGateway, canonical
    from reporting import HEADER, csv_record, row_from_case, write_trace
    from smoke_artifacts import SmokeArtifacts

    requests = tuple(requests_override) if requests_override is not None else read_requests(Path(requests_path))
    directory = Path(run_dir)
    directory.mkdir(parents=True, exist_ok=True)
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    config = ModelConfig.load()
    secret = config.api_key
    if cache_only:
        from dataclasses import replace
        config = replace(config, api_key="")
    artifacts = SmokeArtifacts(directory / "diagnostics", (secret,))
    gateway = ModelGateway(config, Path(cache_dir) if cache_dir else directory / "cache", artifacts=artifacts,
                           allow_provider=not cache_only, max_attempts=max_attempts)
    header = (",".join(HEADER) + "\n").encode("utf-8")
    results = []
    with DatasetReader() as reader, output.open("wb") as stream:
        stream.write(header)
        for ordinal, request in enumerate(requests, 1):
            tools = CampaignTools(reader)
            trace_path = directory / "traces" / (request.case_id + ".json")
            trace_path.parent.mkdir(parents=True, exist_ok=True)
            trace_path.write_bytes(canonical({"schema_version": 1, "case_id": request.case_id,
                "state": "started", "row_number": ordinal}) + b"\n")
            before = len(gateway.records)
            case = run_case(request, tools, gateway)
            evidence = reader.load_case(request)
            row = row_from_case(evidence, case)
            record = csv_record(row)
            stream.write(record)
            stream.flush()
            diagnostic_path = directory / "diagnostics/cases" / (request.case_id + ".json")
            diagnostic = json.loads(diagnostic_path.read_bytes()) if diagnostic_path.exists() else {}
            journal_path = directory / "diagnostics/attempts.jsonl"
            keys = {call.cache_key for call in case.calls}
            diagnostic["model_attempts"] = [event for line in journal_path.read_text(encoding="utf-8").splitlines()
                if (event := json.loads(line)).get("cache_key") in keys] if journal_path.exists() else []
            diagnostic["tool_activity"] = tools.activity
            write_trace(trace_path, evidence, case, ordinal, record, diagnostic)
            results.append({"case_id": request.case_id, "allocations": len(case.plan.allocations),
                            "review_reasons": list(case.plan.review_reasons) + list(case.review_reasons),
                            "calls": len(gateway.records) - before})
    calls = gateway.records
    charged = [call for call in calls if not call.cache_hit]
    summary = {"requests": len(requests), "provider_attempts": sum(c.attempts for c in charged),
               "cache_hits": sum(c.cache_hit for c in calls), "input_tokens": sum(c.input_tokens for c in charged),
               "output_tokens": sum(c.output_tokens for c in charged),
               "provider_cached_input_tokens": sum(c.provider_cached_input_tokens for c in charged),
               "estimated_cost_usd": str(sum((c.estimated_cost_usd or Decimal(0) for c in charged), Decimal(0)))
                    if all(c.estimated_cost_usd is not None for c in charged) else None,
               "cost_complete": False, "cost_limitation": "cache-write unit pricing unverified",
               "cases": results}
    (directory / "usage.json").write_bytes(canonical(summary) + b"\n")
    from usage import summarize_attempts, markdown_usage
    usage = summarize_attempts(directory / "diagnostics/attempts.jsonl", len(requests))
    (directory / "usage_detail.json").write_bytes(canonical(usage) + b"\n")
    (directory / "usage_report.md").write_text(markdown_usage(usage, len(requests)),
        encoding="utf-8", newline="\n")
    return summary


def main():
    import argparse
    import json
    from pathlib import Path
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--cache-only", action="store_true")
    parser.add_argument("--max-attempts", type=int, choices=(1, 2), default=2)
    args = parser.parse_args()
    result = run(args.requests, args.output, args.run_dir,
                 cache_only=args.cache_only, max_attempts=args.max_attempts)
    print(json.dumps({k: v for k, v in result.items() if k != "cases"}, indent=2))


if __name__ == "__main__":
    main()
