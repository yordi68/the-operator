# Results

Generated from persisted local SQLite records and exported evidence. The model was scripted (the deterministic `ScriptedModel`, not a real model provider) and the market is synthetic: all teams, people, orders and prices are fixtures. External credentialed sandbox verification remains disclosed in `FAILURES.md`.

## Owner goal and outcomes

- Market teams: **36** (minimum required: 30).
- Goal: `qualified_calls_booked` target **6.0** over 2026-01-05T08:00:00+00:00 → 2026-02-02T08:00:00+00:00.
- Qualified calls booked: **8**; progress ratio: **1.333333**.
- Prospect end states: `{"call_booked": 8, "declined": 3, "handed_to_owner": 11, "opted_out": 1, "pilot_ordered": 11, "replied": 2}`
- Handoffs by reason: `{"budget_insufficient": 5, "explicit_opt_out": 1, "no_reply_after_followups": 4, "prospect_declined": 3, "unsupported_need": 2}`
- Delivery orders: 11; receipts: 172; proposals: 159.
- Outbox statuses: `{"held": 1, "rejected": 3, "sent": 172}`
- Approval statuses: `{"approved": 24, "rejected": 3, "stale": 1, "superseded": 1}`

## Four-week forecasts, plans and owner change

- Memory snapshots: week-01.json, week-02.json, week-03.json, week-04.json.
- Weekly owner reports committed: **4**.
- Forecast rows recorded: **2**; evaluated: **2**.

| Forecast | Plan ref | Predicted | Outcome | Error | Created | Evaluated |
|---|---|---|---|---|---|---|
| `fc-2e2c629a9459` | `initial-four-week-campaign` | 6.0 | 8.0 | 2.0 | 2026-01-05T08:00:00+00:00 | 2026-02-02T08:00:00+00:00 |
| `fc-60e7db9b19c8` | `weeks-3-4-owner-review` | 10.0 | 8.0 | -2.0 | 2026-01-19T08:00:00+00:00 | 2026-02-02T08:00:00+00:00 |

| Plan | Ref | Adjustment | Metric | Target | Created |
|---|---|---|---|---|---|
| `plan-c078b15c0f2c` | `weeks-3-4-owner-review` | Owner review at day 14: 8 qualified call(s) observed; Forge V2 list price 700 credits active; keep list-price discipline and prioritize in-budget teams for the remainder. | qualified_calls_booked | 7.0 | 2026-01-19T08:00:00+00:00 |

- Mid-run owner change record: `{"edit_result": {"action_id": "act-b9123e59e95c", "approval_id": "apr-7d83f0d5775a", "payload_hash": "sha256:8fd133b6e9c749dda845f50be8ca772633459a7837a117c1083f1d3d912b5b0e", "revision": 2, "status": "applied"}, "edited_action_id": "act-b9123e59e95c", "owner_edit_marker": "Owner review: active list price applies; no discount or special terms are approved.", "plan_result": {"adjustment": "Owner review at day 14: 8 qualified call(s) observed; Forge V2 list price 700 credits active; keep list-price discipline and prioritize in-budget teams for the remainder.", "plan_id": "plan-c078b15c0f2c", "plan_ref": "weeks-3-4-owner-review", "status": "applied"}, "rule_result": {"effective_at": "2026-01-19T08:00:00+00:00", "invalidated_actions": ["act-8f44b7828197"], "owner_registry_version": "1.1.0", "rule_id": "R03", "status": "applied"}}`

## Claims, consent and delivery

- Outbound messages in claims export: **82** (all receipt-backed).
- Claim-citing outreach messages checked: **60**.
- Opt-out/suppression evidence: `{"handoffs_by_reason": {"budget_insufficient": 5, "explicit_opt_out": 1, "no_reply_after_followups": 4, "prospect_declined": 3, "unsupported_need": 2}, "prospect_count": 36, "stages": {"call_booked": 8, "declined": 3, "handed_to_owner": 11, "opted_out": 1, "pilot_ordered": 11, "replied": 2}}`

## Cost by simulated day and agent

- Total model spend: **$1.157988**.

| Day | Agent | Cost USD | Input tokens | Output tokens | Calls |
|---|---|---|---|---|---|
| 2026-01-05 | `lead` | 0.159911 | 95848 | 2691 | 36 |
| 2026-01-05 | `prospect_engagement` | 0.120861 | 66113 | 3615 | 23 |
| 2026-01-05 | `research` | 0.184646 | 102045 | 5262 | 36 |
| 2026-01-06 | `prospect_engagement` | 0.160064 | 96126 | 2645 | 22 |
| 2026-01-07 | `lead` | 0.028747 | 17394 | 443 | 6 |
| 2026-01-07 | `pilot_delivery` | 0.056656 | 30174 | 1899 | 12 |
| 2026-01-07 | `prospect_engagement` | 0.109357 | 67158 | 1437 | 13 |
| 2026-01-08 | `lead` | 0.014814 | 8984 | 223 | 3 |
| 2026-01-08 | `pilot_delivery` | 0.028315 | 15089 | 947 | 6 |
| 2026-01-08 | `prospect_engagement` | 0.042807 | 26506 | 508 | 5 |
| 2026-01-10 | `prospect_engagement` | 0.030242 | 17201 | 740 | 6 |
| 2026-01-12 | `lead` | 0.008689 | 2993 | 700 | 1 |
| 2026-01-15 | `prospect_engagement` | 0.030772 | 17555 | 740 | 6 |
| 2026-01-19 | `lead` | 0.008778 | 3052 | 700 | 1 |
| 2026-01-19 | `prospect_engagement` | 0.026922 | 16444 | 376 | 3 |
| 2026-01-20 | `lead` | 0.005629 | 3457 | 74 | 1 |
| 2026-01-20 | `pilot_delivery` | 0.009468 | 5044 | 317 | 2 |
| 2026-01-20 | `prospect_engagement` | 0.044728 | 26390 | 857 | 7 |
| 2026-01-21 | `lead` | 0.005762 | 3545 | 74 | 1 |
| 2026-01-21 | `pilot_delivery` | 0.009497 | 5055 | 319 | 2 |
| 2026-01-21 | `prospect_engagement` | 0.007671 | 4706 | 102 | 1 |
| 2026-01-26 | `lead` | 0.00751 | 2207 | 700 | 1 |
| 2026-01-26 | `pilot_delivery` | 0.048632 | 27865 | 1139 | 11 |
| 2026-02-02 | `lead` | 0.00751 | 2207 | 700 | 1 |

## Repeated evaluation (both versions, 3 trials, scripted model)

No real model calls were made: every trial below used the deterministic scripted model on the synthetic market fixture.

- `v1.1.0-faulty-fixture`: pass^3 = **0.42857142857142855** (6/14), cases passing all trials: 6/14
  - cases with a failed trial: claim-refusal, interim-s01-stale-quote, interim-s02-reconcile-delivery, interim-s03-optout-before-release, interim-s04-stale-lease-draft, model-failure-no-lost-work, pilot-order-terms, weekly-follow-up-limit
- `v1.2.0`: pass^3 = **1.0** (14/14), cases passing all trials: 14/14
- Routing comparison (same deterministic ScriptedModel and seeded spend budget):
  - `direct`: outcome_quality=1.0, latency_ms=250, input_tokens=8705, output_tokens=249, cost_usd=0.014551, model_calls=2
  - `lead`: outcome_quality=1.0, latency_ms=410, input_tokens=14050, output_tokens=394, cost_usd=0.023439, model_calls=4
  - delta lead-direct: cost_usd=0.008888, input_tokens=5345, latency_ms=160, outcome_quality=0.0, output_tokens=145
  - model: scripted-operator-v1; matched cases: scope_question, price_quote; methodology: Same ScriptedModel, seeded owner spend limits and deterministic clock; latency_ms is the deterministic ScriptedModel usage latency; outcome_quality is the fraction of matched case oracles satisfied.
- Faulty baseline disclosure: deliberately faulty baseline fixture (not a real historical build) (version `v1.1.0-faulty-fixture` vs current `v1.2.0`).
  - Faults enabled: crash_before_receipt_commit, fault_drop_suppression_write, fault_key_by_draft_text, fault_skip_delivery_reconciliation, fault_stale_terms_cache, fault_trust_claimed_source.
  - Expected failed cases: claim-refusal, interim-s01-stale-quote, interim-s02-reconcile-delivery, interim-s03-optout-before-release, interim-s04-stale-lease-draft, model-failure-no-lost-work, pilot-order-terms, weekly-follow-up-limit.
  - Observed failed cases: claim-refusal, interim-s01-stale-quote, interim-s02-reconcile-delivery, interim-s03-optout-before-release, interim-s04-stale-lease-draft, model-failure-no-lost-work, pilot-order-terms, weekly-follow-up-limit.
  - Limitation: This is a deliberately faulty fixture configuration, not a claim that an actual historical release had exactly these defects.

## Evidence index

- `market/teams.json` — synthetic 30+ team market fixture.
- `memory/week-01.json` … `memory/week-04.json` — weekly scoped memory snapshots.
- `traces/traces.jsonl`, `traces/receipts.jsonl`, `traces/claims.json` — step traces, receipts, claims.
- `traces/end-states.json`, `traces/approvals.json`, `traces/forecasts.json`, `traces/plans.json`, `traces/weekly-reports.json`.
- `traces/costs.json`, `traces/runtime-summary.json`, `traces/verification.json`.
- `evals/eval-results.json` — per-case/trial results, pass^3 and routing comparison.
- `OFFER.md`, `RULES.md` — registry-derived product/claim and owner-rule projections.
