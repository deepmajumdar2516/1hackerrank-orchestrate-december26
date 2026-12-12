# Dataset & Data Architecture Report

This document summarizes the verified schemas, foreign-key relationships, cutoff rules, metric denominators, and operational nuances discovered across `dataset/` before agent implementation.

## 1. CSV Schemas

### `dataset/marketing_requests.csv` (500 scored rows) & `dataset/sample_marketing_requests.csv` (37 worked rows)
Columns (13):
1. `case_id` (PK, e.g. `case_36` .. `case_642`; 0 overlap between sample and scored sets)
2. `campaign_id` (FK -> `ads.campaign_id` and `dataset/campaign_briefs/*.md`, 30 campaigns: `campaign_01` .. `campaign_30`)
3. `question` (natural-language decision request; may include min outcome thresholds, signed contribution terms, discrete booking options, shared ad caps, audit rules, test costs/fees/daily capacities, or unresolved audit worst-case rules)
4. `as_of` (ISO `YYYY-MM-DD`; strict evidence cutoff for all reporting tables and `ad_limits`)
5. `decision_deadline` (ISO `YYYY-MM-DD`; decision date constraint; pending reports settling after `decision_deadline` cannot settle before decision)
6. `budget_usd` (numeric request budget; range 120–215 in scored set, 0–200 in sample set)
7. `objective` (`cost_per_outcome`, `net_value`, `max_confirmed_outcomes`)
8. `success_event` (matches `outcome_reports.event` when `stage='outcome'`)
9. `outcome_value_usd` (numeric unit contribution; populated on 36 of 52 `net_value` scored requests; the remaining 16 `net_value` requests specify signed per-order/unit contribution terms in `question` and/or `ad_limits.reason`)
10. `incentive_cost_usd` (per-order incentive/offer credit subtracted from `signed_contribution` when present; 10 scored rows)
11. `secondary_metric` (target secondary safety metric name; 33 distinct values in scored set)
12. `secondary_operator` (`<=` [490 scored] or `>=` [10 scored])
13. `secondary_limit_pct` (percentage threshold, e.g., `2`..`20` for `<=` and `75`..`95` for `>=`)

### `dataset/sample_output.csv` (37 rows) & `dataset/output.csv` (header template)
Columns (8, exact required order):
1. `case_id`
2. `allocations_json` (JSON array of `{"ad_variant_id", "scope": {"scope_id"}, "allocation_usd"}`)
3. `unallocated_budget_usd` (`budget_usd - sum(allocation_usd)`; rollout allocations only)
4. `decision_metrics_json` (JSON array of per-(ad, scope) primary & secondary metric objects with `status`, `operator`, `limit`, `meets_limit`)
5. `creative_recommendations_json` (JSON array of creative keep/edit/create objects with `ad_variant_id`, `element`, `proposed_change`, `reference`, `reason`, `source_id`)
6. `comparisons_json` (JSON array of `status="analyzed"` completed tests and `status="proposed"` future A/B test designs)
7. `evidence_refs_json` (JSON array of `{"source_id", "detail"}`)
8. `rationale` (concise evidence-backed explanation)

## 2. SQLite Tables, Primary Keys, and Foreign Keys

1. `case_scopes.sqlite` -> `case_scopes` (1,239 rows; 45 peer rows with `case_id IS NULL`)
   - PK: `scope_id`
   - FK: `case_id` -> requests (`NULL` for peer benchmark scopes)
   - Fields: `country`, `region`, `audience`, `platform`, `channel`, `device`, `os`, `language`, `age_band`, `eligible` (`1`, `0`, or `NULL`), `max_spend_usd` (`>= 0` or `NULL`; `0.0` means exhausted/closed slot)
2. `ads.sqlite` -> `ads` (221 rows: 207 `campaign`, 14 `peer`)
   - PK: `ad_id`; UNIQUE `(campaign_id, ad_id)`
   - Fields: `campaign_id`, `ad_copy`, `cta`, `media_path` (may be empty `''`, a single relative path, or `\n`-separated carousel paths — 6 rows), `ad_source` (`campaign` | `peer`), `brand`
3. `ad_limits.sqlite` -> `ad_limits` (792 rows; 424 unique `(scope_id, ad_id)` pairs)
   - PK: `limit_id`
   - FKs: `scope_id` -> `case_scopes.scope_id`, `ad_id` -> `ads.ad_id`
   - Fields: `max_spend_usd`, `remaining_capacity`, `effective_on`, `reported_on`, `reason`
   - Note: Multiple rows per `(scope_id, ad_id)` represent provisional, signed current, and future revised clearances! Must filter `reported_on <= as_of AND effective_on <= as_of` and select the latest effective row. `reason` frequently carries placement-specific creative clearance rules, test pricing/capacity/settlement timelines, discrete block prices, or signed per-order contribution terms!
4. `delivery_report.sqlite` -> `delivery_report` (2,155 rows)
   - PK: `delivery_id`
   - FKs: `scope_id` -> `case_scopes.scope_id`, `ad_id` -> `ads.ad_id`
   - Fields: `delivery_date`, `impressions`, `clicks`, `interactions`, `video_starts`, `spend_usd`
   - Note: 10 `(scope_id, ad_id)` pairs in scored cases span 2 `delivery_id`s (e.g., an A/B arm split into two deliveries). Must pool when appropriate (`spend`, `outcomes`, `numerator/denominator`), not overwrite or drop one!
5. `outcome_reports.sqlite` -> `outcome_reports` (4,571 rows)
   - PK: `report_id`; UNIQUE `(delivery_id, event, reported_on)`
   - FK: `delivery_id` -> `delivery_report.delivery_id`
   - Fields: `event`, `stage` (`funnel` | `outcome`), `count` (`>=0` or `NULL`), `reported_on`, `settles_on` (`NULL` unless `count IS NULL`), `measurement_definition`
   - Critical snapshot rule: Filter `reported_on <= as_of`. Multiple snapshots can exist per `(delivery_id, event)`:
     - A later signed reconciliation (`Signed review replacing...`, `Final attributed outcome...`, `Final unique qualifying outcomes...`, `Signed return reconciliation...`) **replaces** earlier cumulative snapshots (do NOT sum snapshots!).
     - Entries marked `Operational dashboard export` (e.g., `case_164`, `case_323`) are non-reconciled operational counts and do NOT replace the latest signed seven-day reconciliation.
     - Entries with `count IS NULL` have `settles_on` indicating expected settlement date.
6. `secondary_reports.sqlite` -> `secondary_reports` (2,193 rows)
   - PK: `report_id`; UNIQUE `(delivery_id, metric, reported_on)`
   - FK: `delivery_id` -> `delivery_report.delivery_id`
   - Fields: `metric`, `numerator` (`0 <= numerator <= denominator` or `NULL`), `denominator` (`>= 0`), `window_days`, `reported_on`, `settles_on`
   - Critical rule: Filter `reported_on <= as_of`. Rate is `100.0 * numerator / denominator` (undefined/unavailable if `denominator == 0`; `pending` if `numerator IS NULL`).
   - 10 scored cases have **two distinct** secondary metrics on their deliveries (e.g., `live_mode_misrouting_rate` AND `first_attempt_assigned_test_link_share`): the request specifies the primary audit metric in `secondary_metric`, and may impose a separate constraint on the other metric in `question` (e.g., `case_382`, `case_429`).
   - When multiple snapshots of the same `(delivery_id, metric)` exist at `reported_on <= as_of`, take the latest `reported_on <= as_of` (note `case_189` where a pending `2026-11-12` snapshot supersedes `2026-11-09` and triggers deferral).
7. `ab_tests.sqlite` -> `ab_tests` (210 rows; 98 unique `comparison_id`s; 96 in scored cases)
   - PK: `(comparison_id, arm_id, delivery_id)`
   - FK: `delivery_id` -> `delivery_report.delivery_id`
   - Fields: `assignment_method`, `changed_element`, `held_fixed`, `reported_on`
   - 14 comparisons have 3 rows (one arm spanning 2 deliveries).
8. `video_segment_metrics.sqlite` -> `video_segment_metrics` (594 rows; 270 deliveries; 26 scored cases)
   - PK: `segment_report_id`
   - FK: `delivery_id` -> `delivery_report.delivery_id`
   - Fields: `segment_start_ms`, `segment_end_ms`, `playbacks_at_start`, `playbacks_at_end`, `cta_clicks`, `reported_on`
   - Timestamps are measured from the start of the linked original video in `ads.media_path`. Some deliveries only served a sub-clip (e.g., `400–4400ms` vs `31700–35800ms`).

## 3. Campaign Briefs & Media Assets
- `dataset/campaign_briefs/*.md`: 30 Markdown briefs (`campaign_01` .. `campaign_30`) defining total budget, testing allowance, decision deadline, primary metric, and qualifying outcome.
- `dataset/media/`: 88 distinct files (60 `.jpg`, 28 `.mp4`) across 37 brand folders (30 client brands + 7 peer brands). All referenced `media_path` entries exist on disk once `\n`-separated multi-image carousels are split.
