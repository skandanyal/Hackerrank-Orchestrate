# HackerRank Orchestrate · December 2026 Solution (`code/`)

Deterministic evidence retrieval, disk-cached multimodal creative inspection, verified campaign planning, and automated evaluation for **Are the Campaigns Working?**.

## 1. Setup & Environment Requirements

- **Python:** 3.12+
- **Dependencies:** `google-genai`, `python-dotenv`, `pytest`
- **Environment Configuration (`.env` at repository root — never commit or package `.env`):**
  ```env
  GEMINI_API_KEY=<your-api-key>
  GEMINI_MODEL=gemini-3.5-flash-lite
  GEMINI_TEMPERATURE=0.2
  GEMINI_MAX_RPM=10
  ```

## 2. Reproducing `output.csv` and Evaluation Results

Run all commands from the repository root:

1. **Generate `output.csv` (500 scored requests):**
   ```bash
   python3 code/main.py --input dataset/marketing_requests.csv --output output.csv --rpm 10 --resume
   ```
   - `--rpm 10` paces live Gemini calls under free-tier RPM limits; `--resume` skips cases already saved in `code/traces/cases/<case_id>.json`.
   - `--dry-run` runs the full pipeline deterministically without calling external APIs.

2. **Run the Evaluator & Usage Report:**
   ```bash
   python3 code/evaluation/main.py --requests dataset/marketing_requests.csv --output-csv output.csv
   ```
   - Writes per-case verdicts to `code/evaluation/evaluation.md` and token/cost totals to `code/evaluation/usage_report.md`.

3. **Run the Automated Test Suite:**
   ```bash
   pytest -v code/tests/
   ```

## 3. Architecture & How the Agent Works

- **Deterministic Evidence Layer (`code/evidence.py`):**
  - Opens all 8 SQLite databases in `dataset/` in read-only mode (`?mode=ro`) and loads the matching brief from `dataset/campaign_briefs/`.
  - Strictly filters all records by `reported_on <= as_of` (`delivery_date <= as_of`, `effective_on <= as_of`), selecting the latest snapshot up to `as_of`.
  - Separates `campaign` ads from `peer` ads, computes effective spend caps (`case_scopes.max_spend_usd`, `ad_limits.max_spend_usd`, `remaining_capacity`), and aggregates primary (`cost_per_outcome`, `max_confirmed_outcomes`, `net_value`) and secondary metrics (`confirmed`, `pending`, `unavailable`).
- **Creative Inspection (`code/creative_inspector.py`):**
  - Inspects copy, CTA, images (`.jpg`), and videos (`.mp4`) once per `ad_id`, caching structured analyses in `code/cache/creatives.json`.
  - Prompts VLMs for exact `MM:SS–MM:SS` scene timestamps and anchors downstream recommendations to `video_segment_metrics.sqlite` intervals.
- **A/B Comparisons & Planning (`code/agent.py`, `code/verifier.py`):**
  - Uses `ab_tests.sqlite` records (`reported_on <= as_of`) for `analyzed` comparisons (arm-level aggregated metrics) and only emits `status: "analyzed"` when a recorded `comparison_id` exists in `as_of` evidence.
  - Emits `status: "proposed"` (`comparison_id: null`) with `decision_rule` (plus `estimated_cost_usd`, `available_for_test_usd`, `fits_budget`, `fits_deadline` when specified) without subtracting proposed test costs from `unallocated_budget_usd`.
  - `code/verifier.py` deterministically repairs/syncs `decision_metrics_json`, enforces `eligible == 1`, `ad_source == "campaign"`, `effective_spend_cap_usd`, `meets_limit` rules, and budget reconciliation (`sum(allocation_usd) + unallocated_budget_usd == budget_usd`).

## 4. How the Evaluator Reviews Decisions (`code/evaluation/main.py`)

Each `case_id` receives a `PASS`, `WARN`, or `FAIL` verdict across three dimensions:
- **Evidence:** Verifies campaign brief presence, `as_of` cutoff compliance on `ab_tests` and `video_segment_metrics`, and per-case trace availability.
- **Reasoning:** Reconciles `decision_metrics_json` statuses and `meets_limit` against `code/evidence.py`, verifies `analyzed` `comparison_id`s exist in `as_of` evidence, and checks `evidence_refs_json` and `rationale`.
- **Decision:** Checks that every allocation targets an `eligible == 1`, `ad_source == "campaign"` pair, respects `effective_spend_cap_usd`, reconciles to `budget_usd`, and never funds placements whose secondary metric fails or is `pending` without support.

## 5. Nondeterminism & Reproducibility

- **LLM Sampling:** Even at `GEMINI_TEMPERATURE=0.2`, Gemini responses can vary slightly in wording (`rationale`, `creative_recommendations_json`, `comparisons_json`) across runs.
- **Deterministic Guardrails:** Metric math, `as_of` cutoffs, spend caps, `decision_metrics_json` syncing, and budget reconciliation are 100% deterministic in `code/evidence.py` and `code/verifier.py`.
- **Caching & Checkpointing:** `code/cache/creatives.json` and `code/traces/cases/<case_id>.json` (`--resume`) ensure repeated runs reuse cached creative analyses and completed case traces.
