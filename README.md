<div align="center">

# Are the Campaigns Working?

**Evidence-grounded campaign budget allocation agent with deterministic arithmetic, cutoff-enforced SQLite retrieval, multimodal creative checks, and an independent label-free evaluator.**

[![Python 3.11+](https://img.shields.io/badge/Python-3.11+-3776ab?style=for-the-badge&logo=python&logoColor=white)](code/requirements.txt)
[![OpenAI Responses](https://img.shields.io/badge/Model-gpt--6.1--terra-412991?style=for-the-badge)](code/config.example.json)
[![Offline Tests](https://img.shields.io/badge/Offline%20Tests-187%20passing-2ea44f?style=for-the-badge)](code/evaluation)
[![CSV Contract](https://img.shields.io/badge/Strict%20CSV-500%2F500%20pass-2ea44f?style=for-the-badge)](code/evaluation/output_validator.py)
[![Evaluator](https://img.shields.io/badge/Evaluator-297%20pass%20%7C%20203%20review%20%7C%200%20fail-f2b441?style=for-the-badge)](code/evaluation/main.py)

</div>

> 500 marketing requests across 30 client campaigns in, reconciled CSV allocations and SHA-256-linked
> traces out. Every number, cutoff decision, cap debit, and budget balance in `output.csv` comes from
> deterministic Python over read-only SQLite records—never from LLM arithmetic. Where evidence is
> pending, ambiguous, uninspected, or failed strict citation validation, it stays an explicit review
> hold instead of guessing.

---

## Get started

Python 3.11+ (tested on Windows PowerShell). Read-only over the supplied `dataset/` directory; requires an OpenAI-compatible `LLM_API_KEY` only for cold LLM runs (warm `--cache-only` replays run offline at `$0`).

```powershell
git clone https://github.com/interviewstreet/hackerrank-orchestrate-december26.git
cd hackerrank-orchestrate-december26
python -m pip install -r code/requirements.txt

# Configure local secret (never committed; .env is gitignored)
# Set LLM_API_KEY in environment or root .env; defaults live in code/config.example.json

# Run all 500 requests (12 parallel workers, restartable checkpoints + validated cache)
python -B code/run_submission.py --requests dataset/marketing_requests.csv --output output.csv --run-dir .runs/final --workers 12

# Validate strict CSV/JSON contract and run the independent label-free evaluator
python -B code/evaluation/output_validator.py output.csv dataset/marketing_requests.csv --strict
python -B code/evaluation/main.py output.csv dataset/marketing_requests.csv --traces .runs/final/traces --report .runs/final/evaluation.md
```

Already have a validated cache under `.runs/final/cache/`? Add `--cache-only` to reproduce `output.csv` deterministically with zero provider calls.

---

## What it does

```text
dataset/ SQLite (ro) ─► visible_as_of(as_of) ─► select_snapshots (DefinitionJudgment)
                                                           │
  LLM roles (strict JSON schema + source span validation)  ▼
  ├─ interpret ──► citations, RecordMappings, BookingContract, CreativeChecks
  ├─ definition ─► matching / upstream / incompatible / uncertain + supersessions
  ├─ creative ───► copy quotes + PIL images + OpenCV video midpoint frames (max 4)
  └─ rationale ──► selects fact_ids from code-owned ledger (no free-text numbers)
                                                           │
                                                           ▼
  planning.allocate (Decimal / Fraction) ─► reporting.row_from_case ─► output.csv + SHA-256 trace
                                                           │
                                                           ▼
                              code/evaluation/main.py (independent SQLite re-check)
```

1. **Retrieve read-only with one inclusive cutoff.** `DatasetReader` opens all 8 SQLite files with `?mode=ro` and `PRAGMA query_only=ON`. Every delivery, outcome report, secondary report, active ad limit, comparison assignment, and video segment passes through `data.visible_as_of(record, as_of)`.
2. **Gate snapshots on semantic compatibility, not recency alone.** `evidence.select_snapshots` requires a validated `DefinitionJudgment` per visible `(brief, measurement_definition)` pair. Pending replacements supersede older counts without backfilling; conflicting authority ranks hold the delivery for review.
3. **Separate LLM language/media judgment from deterministic math.** Models extract citations, `RecordMapping` witnesses, booking modes, and visual/copy observations under strict JSON schemas (`phase4-10`). Code checks exact substrings, decodes images (`PIL`) and video segment midpoints (`cv2`), and blocks unverified claims.
4. **Allocate with exact `Decimal` and `Fraction` arithmetic.** `planning.allocate` requires eligible client scopes, confirmed primary metrics, and confirmed passing secondary limits. Divisible runs rank by exact objective and respect scope, ad, and shared caps; indivisible bookings enumerate exact whole-block subsets (up to 20 options).
5. **Audit independently.** `code/evaluation/main.py` reopens SQLite from scratch, verifies CSV-to-trace SHA-256 linkage, reconstructs every primary/secondary metric, cap debit, option projection, A/B arm, creative citation, and proposed test budget/deadline, and writes one verdict per case to `evaluation.md`.

---

## Measured results

All numbers below come from the final scored run (`.runs/final/` and `.runs/final-generation/`) using `gpt-6.1-terra` with `medium` reasoning across all five configured model roles (`interpret`, `definition`, `rationale`, `creative_image`, `creative_video`).

| Metric | Measured Result |
| --- | --- |
| Scored requests processed | **500 / 500** (`407` funded, `93` held at `$0` allocated) |
| Strict CSV & JSON schema validator | **500 / 500 PASS** (UTF-8, LF endings, compact single-line JSON, exact budget reconciliation) |
| Independent evaluator verdicts | **297 `pass` (59.4%)**, **203 `needs_review` (40.6%)**, **0 `fail`** |
| Cold generation provider attempts | **1,774** (`1,558` validated, `216` failed across 136 cases with `model_errors`) |
| Cold token consumption | **7,615,107** input (`2,091,410` cached, `5,491,744` cache-write) + **1,347,781** output (`671,931` reasoning) = **8,962,888** total (**17,925.776** avg/request) |
| Estimated token cost (`gpt-6.1-terra` Standard) | **USD 13.74010850** across 1,769 priced attempts (**5 attempts missing usage**, so complete cost is `null`) |
| Warm `--cache-only` replay | **1,566 cache hits**, **0 provider calls**, **0 allocation changes** |
| Offline unit & regression suite | **187 / 187 tests OK** (`18.023s`) |

> **Important honesty note:** `297 pass / 0 fail` reflects internal evidence, arithmetic, and contract consistency from the label-free evaluator—not ground-truth accuracy against unreleased official answers. On the 37 published worked examples (`sample_output.csv`), an earlier pre-Terra deterministic replay matched **37/37** placements, amounts, and balances (`36/37` array order).

---

## Reliability, enforced in code

- **One cutoff function everywhere.** Retrieval, selection, reporting, and the independent evaluator share `data.visible_as_of`. Future deliveries, reports, and future-effective ad limits cannot leak into active funding.
- **Confirmed secondary funding gate.** No placement is funded on a pending, missing, or partial-window secondary metric—even if an optimistic/best-case scenario bound passes numerically.
- **No model-written numbers in `rationale`.** In `rationale.py`, the LLM returns only `fact_ids` from a code-built `rationale_facts` dictionary (`required_fact_ids` enforced); Python renders every dollar, percent, count, and report ID.
- **Validated SHA-256 cache & separated failures.** `ModelGateway` hashes role, provider, model revision, effort, prompt/schema contents and versions, payload, and asset SHA-256s. Failed responses are logged under `diagnostics/failures/` and `attempts.jsonl` and never enter `cache/`.
- **Atomic, row-linked traces & secret redaction.** `reporting.write_trace` commits each trace atomically with `request_sha256`, `brief_sha256`, and `csv_row_sha256`. `package_submission.py` and `check_submission_archives.py` block `.env` files and redact key patterns before archiving.

---

## Why 203 cases are `needs_review` (honest breakdown)

Rather than silently falling back or relaxing validation gates when the LLM mis-cited a mapping or video evidence was sparse, the runtime preserves holds and surfaces them:

| Category | Count / Pattern | Root Cause |
| --- | ---: | --- |
| Unresolved `interpret` extraction | **67 cases** (`189` failed cold attempts) | Strict citation & mapping validation rejected bad drafts; top error was `mapping references do not match target and subject kinds` (`93` cold failures) |
| Primary snapshot holds | **91 cases** | Missing/competing/uncertain `DefinitionJudgment`, or blocked by unresolved interpretation |
| Model booking-mode uncertainty | **64 cases** | Model returned `booking.mode="uncertain"` when visible dollar caps were ordinary divisible terms; resolved safely as divisible with a review flag |
| Creative & video coverage holds | **42** creative reqs / **17** missing advice | Sparse video frame sampling (`sampled_frames_only`), no audio inspection, or `decisive video judgment lacks a verified served interval` (`18` cold failures) |
| Business & structural holds | **33** placement restrictions, **20** unproven counts, **11** unbacked shared caps, **10** multi-delivery histories | Genuine source ambiguity, missing non-overlap proof for multi-delivery pooling, or unvalidated shared-cap prose |

---

## Quick CLI & API

The production entry points live under `code/`:

```python
from pathlib import Path
from main import run

# Programmatic API (writes CSV row-by-row with atomic SHA-256 traces)
summary = run(
    Path("dataset/sample_marketing_requests.csv"),
    Path(".runs/sample/output.csv"),
    Path(".runs/sample"),
    cache_only=True,   # set False for cold/warm provider access
    max_attempts=2,
)
```

Useful CLIs:
```powershell
# Score against the 37 worked sample plans (27 dev / 10 holdout split)
python -B code/evaluation/sample_scorer.py .runs/sample/output.csv --structured

# Build clean submission archives (code.zip, chat_transcript.zip) and check for leaked .env files
python -B code/package_submission.py --run-dir .runs/final --code-only
python -B code/evaluation/check_submission_archives.py
```

---

## Tests

```powershell
python -B -m unittest discover -s code/evaluation -p "test_*.py" -v
```

| Suite | Files | Cases | What it covers |
| --- | ---: | ---: | --- |
| Output contract & sample scoring (`test_phase0*`) | 2 | 29 | Strict CSV/JSON schema, LF endings, structured scoring, budget reconciliation |
| Evidence, metrics & planning (`test_phase2b`, `test_phase3`) | 2 | 41 | `visible_as_of`, snapshot lineage, `Fraction`/`Decimal` math, fixed-option enumeration, cap debits |
| Semantic validation & constraints (`test_booking_finance`, `test_creative_associations`, `test_deterministic_evidence`, `test_evidence_policy`, `test_instruction_attachments`, `test_pilot_repairs`, `test_release_mapping_validation`, `test_requirement_identity`, `test_runtime_constraints`, `test_saved_interpretations`, `test_phase4*`) | 11 | 74 | Citation resolution, `RecordMapping` ambiguity, unproven count rules, video interval coverage, creative check IDs, rejected-draft regressions |
| Runtime, diagnostics & packaging (`test_phase5`, `test_smoke_diagnostics`, `test_evaluator_authority`, `test_submission_*`, `test_usage_pricing`, `test_final_run_regressions`) | 8 | 43 | Trace hash linkage, independent evaluator authority, cache-write pricing, archive `.env` blocking, warm-replay regressions |
| **Total** | **23** | **187** | **187 / 187 OK (`18.023s`)** |

---

## Documentation

[Problem Statement](problem_statement.md) · [Output Contract](CONTRACT.md) · [Architecture](ARCHITECTURE.md) · [Data Profile](DATA_PROFILE.md) · [Phase 1b Findings](FINDINGS.md) · [Submission Guide](SUBMISSION.md) · [Runtime Guide](code/README.md) · [Code ZIP README](code/SUBMISSION_README.md) · [Trace Export Guide](agent_trace_instructions.md)

---

## Limitations

- **67 requests remain unfunded due to `interpret` validation failures.** Fixing the `mapping_ids` / target-kind mismatch in `PROMPTS["interpret"]` or adding a targeted retry pass requires new paid API calls, so those 67 cases remain held in this run.
- **Sparse video sampling with nominal timestamps.** `creative.py` decodes up to 4 served-segment midpoint frames using OpenCV frame indices (`nominal_frame_index`, `approximate`); audio is never transcribed or inspected, and continuous intervals or exact presentation timestamps cannot be certified.
- **Conservative structural holds.** Crossed divisible cap pools, multi-delivery cohorts without non-overlap proof, and unit-only `remaining_capacity` limits without dollar conversion are held for review rather than heuristically approximated.
- **Incomplete cost accounting on 5 attempts.** Five cold provider attempts lacked usage fields in the HTTP/transport response, leaving exact total USD cost `null` even though the remaining 1,769 attempts total `USD 13.74010850`.
- **Transcript archive state.** `code/package_submission.py` currently exports `~/.codex/sessions/rollout-*.jsonl` only; multi-tool sessions (such as Antigravity traces) must be staged manually per [agent_trace_instructions.md](agent_trace_instructions.md) before finalizing `chat_transcript.zip`.

---

## Roadmap

1. **Recover the 67 failed `interpret` cases** by simplifying `mapping_ids` schema requirements or feeding exact schema-vs-target mismatch hints on attempt 2.
2. **Exact constrained optimization for crossed divisible caps** (replacing the current review hold when two divisible cap pools overlap without nesting).
3. **Multi-tool session staging in `package_submission.py`** so both Codex and Antigravity session logs export cleanly into `agent-trace.zip`.
