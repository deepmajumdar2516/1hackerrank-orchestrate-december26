# Marketing Decision Agent — HackerRank Orchestrate (December 2026)

A modular Python marketing budget allocation, creative inspection, A/B comparison, and evaluation system for the **"Are the Campaigns Working?"** challenge.

## 1. Setup & Dependencies

- Python 3.10+ (tested on Python 3.14.7)
- Minimal third-party dependencies (`code/requirements.txt`):
  ```bash
  pip install -r code/requirements.txt
  ```
- Optional media inspection tools for local asset fallback (already detected on Windows):
  - `ffmpeg` and `ffprobe` on `PATH` for image cropping, RGB statistics, and video frame extraction
  - Windows built-in `Windows.Media.Ocr` (WinRT) for on-screen OCR without external keys
- Optional LLM/VLM configuration: copy `code/.env.example` to `.env` and configure one of `GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `OLLAMA_MODEL`. If none is configured, the agent honestly runs in `local-deterministic-ocr` mode with `0` API calls/tokens recorded.

## 2. One-Command Reproduction

From the repository root:

```bash
# 1. Generate output.csv (500 scored requests) and code/traces/scored_traces.jsonl
python code/main.py

# 2. Run the 16-dimension evaluator and generate evaluation.md + usage_report.md
python code/evaluation/main.py
```

To run against the 37 worked sample requests first:

```bash
python code/main.py --dataset sample
```

## 3. Architecture

- `code/main.py` — CLI entry point reading `dataset/marketing_requests.csv` (or sample requests), running the agent, and writing UTF-8 LF `output.csv` plus per-case JSONL traces in `code/traces/`.
- `code/agent.py` — Central `MarketingDecisionAgent` orchestrating retrieval, creative inspection, A/B analysis, optimization, synthesis, and deterministic validation.
- `code/llm_client.py` — Multi-provider LLM/VLM client (`google`, `openai`, `anthropic`, `ollama`) with exact per-call token and cost accounting, plus honest local fallback.
- `code/tools/`:
  - `brief_retrieval.py` — Parses `dataset/campaign_briefs/*.md` by `campaign_id`.
  - `scope_retrieval.py` — Separates `case_scopes.sqlite` into eligible bookable, eligible zero-cap, ineligible, and peer scopes.
  - `performance_retrieval.py` — Joins `delivery_report`, `outcome_reports`, `secondary_reports`, and `ad_limits` with strict `reported_on <= as_of` and `effective_on <= as_of` cutoffs, snapshot replacement rules (excluding non-reconciled `Operational dashboard export` rows from final outcome counts), and multi-delivery pooling.
  - `creative_inspection.py` — Inspects copy, CTAs, copy-vs-scope language alignment, `video_segment_metrics`, and media assets (VLM when configured, or `ffprobe`/`ffmpeg` + batch WinRT OCR + RGB region statistics).
  - `comparison_analysis.py` — Analyzes `ab_tests.sqlite` (including multi-delivery arms), detects confounded multi-variable changes, and evaluates future test cost/sample/daily-capacity/deadline feasibility.
- `code/analysis/`:
  - `request_parser.py` — Extracts request-specific rules (min outcome thresholds, signed contributions, discrete options, full-budget reservations, shared ad caps, extra secondary audits, worst-case unresolved checkout bounds, test slots).
  - `metrics.py` — Exact primary (`cost_per_outcome`, `max_confirmed_outcomes`, `net_value`) and secondary rate calculations, projections, and sensitivity checks.
  - `marketing_reasoning.py` — Creative placement compliance, A/B synthesis, proposed test design, `evidence_refs_json`, and rationale generation.
  - `budget_optimizer.py` — Continuous, single-block reservation, and discrete option optimizers respecting budget, scope caps, active ad caps, and shared caps.
  - `constraints.py` — Deterministic post-plan validation of budget reconciliation, eligibility, limits, secondary limits, schema, and `source_id` integrity.
- `code/evaluation/`:
  - `evaluator.py` & `main.py` — 16-dimension independent verifier producing `PASS` / `PARTIAL` / `FAIL` verdicts in `code/evaluation/evaluation.md` and token/cost totals in `code/evaluation/usage_report.md`.

## 4. How Comparisons & Evaluation Work

- **Completed A/B comparisons**: Arms are reconstructed by pooling their assigned `delivery_id`s visible at `as_of`, checking primary and secondary metrics per arm, and testing whether multiple creative/CTA/destination/flavor dimensions varied simultaneously. Single-element attribution is only claimed when other factors are held fixed; confounded tests are attributed to the full variant package and paired with a single-variable follow-up proposal.
- **Proposed tests**: Keep test budgets (`estimated_cost_usd`) strictly separate from `allocations_json` and `unallocated_budget_usd`, comparing total arm media + one-time setup fees against `unallocated_budget_usd`, and checking sample availability, daily capacity, and review days against stated deadlines.
- **Evaluator**: Independently re-queries the raw SQLite databases at `as_of` across 16 rubric dimensions, flags any constraint/cutoff/math failure as `FAIL`, flags unverified semantic visual limitations or sample differences as `PARTIAL`, and never auto-passes failing cases.

## 5. Nondeterminism & Model Limitations

- In `local-deterministic-ocr` mode (used when no LLM/VLM API key is configured), execution is deterministic and incurs `$0` API cost (`0` tokens). However, purely semantic visual checks that require object/pose recognition beyond OCR text and RGB color/crop signals cannot be verified without a VLM; those cases are honestly flagged as unverified rather than fabricated.
- If an external LLM/VLM API key is configured, non-zero temperature or provider updates can introduce minor phrasing variation in rationales while numeric allocations remain deterministically verified.

## 6. Verified Execution Results

- **Sample Worked Set (`sample_marketing_requests.csv` vs `sample_output.csv`)**: `37/37` validation checks passed and `37/37` exact allocation + unallocated budget matches (`PASS=37, PARTIAL=0, FAIL=0`).
- **Full Scored Set (`dataset/marketing_requests.csv` -> `output.csv`)**: `500/500` predictions generated and validated (`Validation passed: 500/500`, `0` missing/`None%` rationales, UTF-8 LF formatting verified).
- **16-Dimension Evaluation (`code/evaluation/evaluation.md`)**: `PASS=495`, `PARTIAL=5`, `FAIL=0`. All 5 `PARTIAL` cases (`case_86`, `case_246`, `case_268`, `case_391`, `case_627`) are non-OCR semantic visual checks honestly held unallocated without VLM access.
- **Measured Model Usage (`code/evaluation/usage_report.md`)**: Provider `local-deterministic-ocr`, engine `deterministic-marketing-engine+winrt-ocr-ffmpeg`, `0` API calls, `0` input/output tokens, `$0.000000` measured cost.

