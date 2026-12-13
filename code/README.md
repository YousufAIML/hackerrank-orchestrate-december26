# Agent runtime (Phases 4–5)

`main.run(requests_path, output_path, run_dir, *, cache_only=False, max_attempts=2)` is the production API. It reads a requests CSV in input order, invokes `agent.run_case` through read-only `CampaignTools`, writes the output contract directly, and persists one finalized trace linked by SHA-256 to each exact CSV record. A started checkpoint remains if a case crashes. Models interpret request/brief meaning and inspect supplied creative; code selects dated evidence, computes metrics and forecasts, checks restrictions, and allocates. `--cache-only` disables provider access and revalidates any reused responses. Missing or rejected judgments hold affected spending for review.

Run sample requests:

```powershell
python -B code/main.py --requests dataset/sample_marketing_requests.csv --output .runs/sample/output.csv --run-dir .runs/sample --max-attempts 2
python -B code/evaluation/output_validator.py .runs/sample/output.csv dataset/sample_marketing_requests.csv --strict
python -B code/evaluation/main.py .runs/sample/output.csv dataset/sample_marketing_requests.csv --traces .runs/sample/traces --report .runs/sample/evaluation.md
python -B code/evaluation/sample_scorer.py .runs/sample/output.csv --structured
```

Run the same validated responses without provider access:

```powershell
python -B code/main.py --requests dataset/sample_marketing_requests.csv --output .runs/sample/replay.csv --run-dir .runs/sample --cache-only
```

The run directory contains `cache/`, `diagnostics/inputs`, `attempt_inputs`, `validated`, `failures`, `attempts.jsonl`, `traces/<case_id>.json`, `usage_detail.json`, and `usage_report.md`. Invalid responses remain in `failures/`, separate from the validated cache. The evaluator reopens SQLite sources, checks the CSV contract, row linkage, report lineage/cutoff, metric operands and thresholds, eligible placements, source caps, completed arm assignments, proposed test arithmetic, and cap debits. It reports `pass`, `fail`, or `needs_review` per case. It flags an explicitly requested creative analysis that lacks an inspected recommendation. Semantic truth of visual observations remains a review matter; code verifies their source citation and coverage metadata.

The one-time scored 500-case run, final `output.csv` and submission archives are Phase 6 work. Do not use sample answers as runtime input or edit generated rows by hand.

The qualification replay under `.runs/phase45-pilot-delivery/` and `.runs/phase45-samples-delivery/` is provider disabled and retains all validated cache hits, CSVs, source decisions, and traces. The serializer emits metric rows for eligible scopes; the trace still records excluded histories and why they could not fund. It cites the request, funded scopes and ads, active signed ad limits, reports, and inspected assets. The evaluator independently flags missing semantic authority and unresolved shared-cap authority; its `needs_review` verdict preserves material creative holds. Source-backed scenario arithmetic covers stated per-arm affordability, fixed-cohort pending audit bounds, late-order tolerance, inspected video-segment click rates, observed spend ratios, descriptive cross-scope aggregates, cap headroom, and explicitly requested one-event hypotheticals. A pending audit never clears the confirmed-secondary funding gate. The handoff package is under ignored `code/review/phase5-final/`; exclude that review folder when staging Phase 6 `code.zip`.

## Final scored run

Use `python -B code/run_submission.py --requests dataset/marketing_requests.csv --output output.csv --run-dir .runs/final --workers 12`. Every new LLM role uses GPT-6.1 Terra with medium reasoning. The runner persists cases independently, resumes only matching request/brief/source/model checkpoints, and assembles untouched API-generated records in original order. Full evaluator, usage reports, traces and clean archive creation follow the run. `code/SUBMISSION_README.md` is the reproduction guide staged into code.zip.
