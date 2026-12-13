# Evidence-grounded campaign agent

Python 3.11+. Extract `code.zip` beside the supplied `dataset/` directory. Install dependencies:

```powershell
python -m pip install -r requirements.txt
```

Public defaults are in `code/config.example.json`: OpenAI `gpt-6.1-terra` for interpretation, definition classification, rationale, and image/video-frame inspection, with `medium` reasoning. Set `LLM_API_KEY` in your local environment (or a private root `.env`). Never include credentials in archives.

## Reproduce `output.csv` and Evaluation Reports

Run all 500 requests using twelve independent case workers and persistent restart checkpoints:

```powershell
python -B code/run_submission.py --requests dataset/marketing_requests.csv --output output.csv --run-dir .runs/reproduce --workers 12
python -B code/evaluation/output_validator.py output.csv dataset/marketing_requests.csv --strict
python -B code/evaluation/main.py output.csv dataset/marketing_requests.csv --traces .runs/reproduce/traces --report .runs/reproduce/evaluation.md
```

The primary API is `main.run(requests_path, output_path, run_dir, cache_only=False, max_attempts=2)`. `run_submission.run_full` adds bounded parallel execution and restart. Repeating the identical command resumes completed, source-matched cases. A new run directory performs a fresh run; `--cache-only` disables provider requests. Models use strict JSON schemas, grounded citations, full input/model/prompt/schema hashes, and at most one validation-feedback repair. Invalid responses remain separate from the validated cache.

## How the Solution Works and Uses Comparisons

The production path retrieves SQLite records in read-only mode, selects snapshots through one inclusive `as_of` predicate (`data.visible_as_of`), computes exact `Fraction`/`Decimal` metrics, requires confirmed passing secondary evidence, enforces signed scope/ad/shared limits and whole-block options, and reconciles every dollar. Models interpret language and inspect media; code computes all metrics and allocations.

- **Completed A/B comparisons (`comparisons.py`):** `data.visible_assignments` joins published `ab_tests` arm assignments to deliveries visible by `as_of`. `comparisons.comparison_facts` computes delivery-scoped primary and secondary metrics per arm only when assignment membership and confirmed reports are complete, reporting changed and held-fixed elements without asserting causal attribution across bundled changes.
- **Proposed tests (`test_feasibility.py`):** When a request or signed active limit note asks for a follow-up test, `proposed_test` constructs a controlled two-arm design, sums two-arm media costs plus any one-time setup/platform fee, checks `fits_budget` against `unallocated_budget_usd` (without debiting rollout dollars), and evaluates `fits_deadline` from delivery capacity and reporting lag where specified.

Video inspection samples supplied frames with nominal frame-index timestamps; it does not inspect audio or certify unseen intervals or exact playback time. Uncertain requirements remain local holds where supported. Unsupported crossed divisible caps and unit-to-dollar conversion remain under review. Runtime planning never reads `sample_output.csv` or test fixtures. Genuine business holds and model failures are recorded separately.

## How the Evaluator Reviews Decisions

`code/evaluation/main.py` independently reopens the `dataset/` SQLite tables and runs `output_validator.py --strict` alongside case-level checks:

1. **Contract & trace linkage:** Verifies exact CSV header, LF/UTF-8 encoding, 1:1 `case_id` coverage, compact single-line JSON, and exact SHA-256 match between each CSV row and its trace in `evaluation/traces/`.
2. **Evidence & cutoff lineage:** Confirms every cited `source_id` exists in case evidence and re-checks `delivery_date`, `reported_on`, and `effective_on` against `as_of`, plus requested event/stage/metric matching.
3. **Metrics & constraints:** Reconstructs primary (`cost_per_outcome`, `net_value`, `max_confirmed_outcomes`), secondary rates/counts/limits, scope/ad/shared cap debits, indivisible option projections, completed A/B arm values, creative observation citations, and proposed test feasibility arithmetic.
4. **Verdicts (`evaluation/evaluation.md`):** Emits one verdict (`pass`, `needs_review`, or `fail`) per scored request with reasons and verified steps. Unresolved semantic judgments, missing creative advice, or failed model validations stay `needs_review` rather than silent passes.

## Model Costs, Caching, and Nondeterminism

- **Reports:** `evaluation/usage_report.md` and `evaluation/usage.json` reconcile all cold provider attempts (including failed/retried attempts, reasoning tokens within output, cached input tokens, and cache-write tokens). `evaluation/generation_traces/` and `evaluation/provider_attempts.jsonl` preserve the cold LLM calls behind the warm-replayed CSV.
- **Cost accuracy & nondeterminism:** Rates in `code/usage.py` are Standard short-context estimates verified against OpenAI pricing docs rather than billing invoices; five cold attempts lacked provider usage fields, leaving complete cost `null`. Cold LLM interpretation is nondeterministic across fresh runs; `--cache-only` replay is deterministic for identical validated cache inputs.

Development diagnostics, historical review bundles, sample answer files, tests/fixtures, caches, virtual environments, credentials, and dataset files are excluded from this production archive. The source repository retains offline tests (`python -B -m unittest discover -s code/evaluation -p 'test_*.py' -v`).
