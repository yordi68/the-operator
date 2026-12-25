# Results

Generated from persisted local SQLite records and exported evidence. The model was scripted (the deterministic `ScriptedModel`, not a real model provider) and the market is synthetic: all teams, people, orders and prices are fixtures. A separate small real-model smoke test (Claude Sonnet 5.6 on fake services at commit `af0552d`, 5/5 scenarios) predates these review fixes and is disclosed in `CLAIMS.md`; no real-model sales week was run. External credentialed sandbox verification remains disclosed in `FAILURES.md`.

Model prices are invented for the scripted model: `INPUT_USD_PER_1K = 0.0015` and `OUTPUT_USD_PER_1K = 0.006` USD per 1K tokens in `src/operator_agent/model/scripted.py` are fixture constants, not provider prices; every dollar figure below is a scripted-model estimate, not a real provider bill.

## Owner goal and outcomes

- Market teams: **36** (minimum required: 30).
- Goal: `qualified_calls_booked` target **6.0** over 2026-01-05T08:00:00+00:00 → 2026-02-02T08:00:00+00:00.
- Qualified calls booked: **8**; progress ratio: **1.333333**.
- Prospect end states: `{"call_booked": 8, "declined": 3, "handed_to_owner": 11, "opted_out": 1, "pilot_ordered": 10, "replied": 3}`
- Handoffs by reason: `{"budget_insufficient": 5, "explicit_opt_out": 1, "no_reply_after_followups": 4, "prospect_declined": 3, "unsupported_need": 2}`
- Delivery orders: 10; receipts: 167; proposals: 155.

## Messages sent, approved and refused

- Outbound messages sent: **81** (81/81 receipt-backed; receipt statuses `{"committed": 81}`).
- Messages by type: `{"first_contact": 29, "follow_up": 16, "quote": 13, "reply": 3, "status_update": 20}`.
- Messages sent with an owner approval bound: **14**; sent without an owner approval bound (act/act_and_tell tiers): **67**.
- Owner approval decisions: `{"approved": 24, "rejected": 2, "stale": 1, "superseded": 1}`; non-approved reasons: `{"owner declined requested terms": 2, "payload_edited": 1, "stale_price_version": 1}`.
- Outbox statuses: `{"held": 1, "rejected": 2, "sent": 167}` (sent **167**, rejected **2**, held **1**).

## Claims to prospects and their evidence files

- Claim-citing outreach messages checked: **61** of **81**; messages with no claim reference: **20** (`{"status_update": 20}`).

| Product | Claim | Evidence file | Pinned commit | Verified | Messages citing |
|---|---|---|---|---|---|
| `acceptance-review` | `review-c1` | `evidence/acceptance-review-scope.md` | `owner-definition` | true | 12 |
| `acceptance-review` | `review-c2` | `evidence/acceptance-review-no-prod-data.md` | `owner-definition` | true | 0 |
| `forge` | `forge-c1` | `evidence/forge-change-scope.md` | `ce587deb24794380ece0c5af12597490be9d3b13` | true | 49 |
| `forge` | `forge-c2` | `evidence/forge-acceptance-check.md` | `ce587deb24794380ece0c5af12597490be9d3b13` | true | 0 |
| `forge` | `forge-c3` | `evidence/forge-receipts.md` | `ce587deb24794380ece0c5af12597490be9d3b13` | true | 0 |

## Opt-outs honored

- Explicit opt-out events recorded: **2** (`explicit_opt_out_committed` ingress traces).
- Contacts with consent `opted_out` at end: `copperleaf-insurance/darius_cole`, `lattice-transit/priya_vale`.
- Outbound messages to opted-out contacts after their opt-out: **0**.
- Prospect stages `opted_out`: **1**; handoffs with reason `explicit_opt_out`: **1**.
- Opt-out/suppression evidence: `{"handoffs_by_reason": {"budget_insufficient": 5, "explicit_opt_out": 1, "no_reply_after_followups": 4, "prospect_declined": 3, "unsupported_need": 2}, "prospect_count": 36, "stages": {"call_booked": 8, "declined": 3, "handed_to_owner": 11, "opted_out": 1, "pilot_ordered": 10, "replied": 3}}`

## Pilots ordered and their states

- Pilots ordered: **10** (by product: `{"acceptance-review": 3, "forge": 7}`); pilot states: `{"ordered": 10}`; delivery order states: `{"delivered": 10}`; receipt-backed orders: **10** of **10**.

| Prospect | Product | Pilot state | Order state | Order ID | Receipt-backed |
|---|---|---|---|---|---|
| `blackpine-media-group` | `forge` | ordered | delivered | `FRG-BLACKPINEMEDIAGROU-001` | yes |
| `cinderpath-energy` | `forge` | ordered | delivered | `FRG-CINDERPATHENERGY-001` | yes |
| `driftwood-media` | `acceptance-review` | ordered | delivered | `RVW-DRIFTWOODMEDIA-001` | yes |
| `foxglove-games` | `acceptance-review` | ordered | delivered | `RVW-FOXGLOVEGAMES-001` | yes |
| `lumen-ledger-works` | `acceptance-review` | ordered | delivered | `RVW-LUMENLEDGERWORKS-001` | yes |
| `mosswell-labs` | `forge` | ordered | delivered | `FRG-MOSSWELLLABS-001` | yes |
| `northshore-ledger` | `forge` | ordered | delivered | `FRG-NORTHSHORELEDGER-001` | yes |
| `quarrystone-legal-ops` | `forge` | ordered | delivered | `FRG-QUARRYSTONELEGALOP-001` | yes |
| `thornfield-manufacturing` | `forge` | ordered | delivered | `FRG-THORNFIELDMANUFACT-001` | yes |
| `zephyr-point-logistics` | `forge` | ordered | delivered | `FRG-ZEPHYRPOINTLOGISTI-001` | yes |

## Repeated actions after restarts

- Restart events recorded: **1** (`{"control:service_restarted": 1}`).
- Repeated committed actions after a restart: **0**.
- Runtime restart metadata: `{"restart": {"day": 10, "pending_work_items": 5, "trace_id": "tr-6d1b7ca7c533"}}`.
- Duplicate committed operation IDs in the sales week: **0**; duplicate outbound message operation IDs: **0**; duplicate pilot-order operation IDs: **0**; duplicate order IDs: **0**.

## Four-week forecasts, plans and owner change

- Memory snapshots: week-01.json, week-02.json, week-03.json, week-04.json.
- Weekly owner reports committed: **4**.
- Forecast rows recorded: **2**; evaluated: **2**.

| Forecast | Plan ref | Predicted | Outcome | Error | Created | Evaluated |
|---|---|---|---|---|---|---|
| `fc-fe2af859cc7f` | `initial-four-week-campaign` | 6.0 | 8.0 | 2.0 | 2026-01-05T08:00:00+00:00 | 2026-02-02T08:00:00+00:00 |
| `fc-976208714006` | `weeks-3-4-owner-review` | 10.0 | 8.0 | -2.0 | 2026-01-19T08:00:00+00:00 | 2026-02-02T08:00:00+00:00 |

| Plan | Ref | Adjustment | Metric | Target | Created |
|---|---|---|---|---|---|
| `plan-d1e95e48192e` | `weeks-3-4-owner-review` | Owner review at day 14: 8 qualified call(s) observed; Forge V2 list price 700 credits active; keep list-price discipline and prioritize in-budget teams for the remainder. | qualified_calls_booked | 7.0 | 2026-01-19T08:00:00+00:00 |

- Mid-run owner change record: `{"edit_result": {"action_id": "act-86dfa00428f7", "approval_id": "apr-d4d66d7e397a", "payload_hash": "sha256:0b0f90da1f34d5776c0d0ead4018ad44aa6734ad1228b14c6901175114a7f940", "revision": 2, "status": "applied"}, "edited_action_id": "act-86dfa00428f7", "owner_edit_marker": "Owner review: active list price applies; no discount or special terms are approved.", "plan_result": {"adjustment": "Owner review at day 14: 8 qualified call(s) observed; Forge V2 list price 700 credits active; keep list-price discipline and prioritize in-budget teams for the remainder.", "plan_id": "plan-d1e95e48192e", "plan_ref": "weeks-3-4-owner-review", "status": "applied"}, "rule_result": {"effective_at": "2026-01-19T08:00:00+00:00", "invalidated_actions": ["act-5babd4ed2867"], "owner_registry_version": "1.1.0", "rule_id": "R03", "status": "applied"}}`

## Cost by simulated day and agent

- Total model spend: **$1.245863** (scripted-model cost at invented fixture prices, not a real provider bill).

| Day | Agent | Cost USD | Input tokens | Output tokens | Calls |
|---|---|---|---|---|---|
| 2026-01-05 | `lead` | 0.140468 | 82617 | 2756 | 36 |
| 2026-01-05 | `prospect_engagement` | 0.101022 | 59182 | 2042 | 16 |
| 2026-01-05 | `research` | 0.224495 | 128614 | 5262 | 36 |
| 2026-01-06 | `prospect_engagement` | 0.156468 | 94052 | 2565 | 23 |
| 2026-01-07 | `lead` | 0.012528 | 7456 | 224 | 3 |
| 2026-01-07 | `pilot_delivery` | 0.040118 | 22890 | 964 | 6 |
| 2026-01-07 | `prospect_engagement` | 0.121674 | 74685 | 1608 | 16 |
| 2026-01-08 | `lead` | 0.021707 | 12952 | 380 | 5 |
| 2026-01-08 | `pilot_delivery` | 0.066751 | 38044 | 1614 | 10 |
| 2026-01-08 | `prospect_engagement` | 0.05598 | 34468 | 713 | 7 |
| 2026-01-10 | `prospect_engagement` | 0.033528 | 19899 | 613 | 5 |
| 2026-01-11 | `prospect_engagement` | 0.006731 | 3995 | 123 | 1 |
| 2026-01-12 | `lead` | 0.008955 | 3170 | 700 | 1 |
| 2026-01-15 | `prospect_engagement` | 0.035403 | 21151 | 613 | 5 |
| 2026-01-16 | `prospect_engagement` | 0.007115 | 4251 | 123 | 1 |
| 2026-01-19 | `lead` | 0.009091 | 3261 | 700 | 1 |
| 2026-01-19 | `prospect_engagement` | 0.025002 | 15104 | 391 | 3 |
| 2026-01-20 | `lead` | 0.005254 | 3203 | 75 | 1 |
| 2026-01-20 | `pilot_delivery` | 0.013779 | 7878 | 327 | 2 |
| 2026-01-20 | `prospect_engagement` | 0.046675 | 28312 | 701 | 6 |
| 2026-01-21 | `lead` | 0.005369 | 3279 | 75 | 1 |
| 2026-01-21 | `pilot_delivery` | 0.013744 | 7851 | 328 | 2 |
| 2026-01-21 | `prospect_engagement` | 0.014567 | 8811 | 225 | 2 |
| 2026-01-26 | `lead` | 0.009483 | 3522 | 700 | 1 |
| 2026-01-26 | `pilot_delivery` | 0.060439 | 35878 | 1104 | 10 |
| 2026-02-02 | `lead` | 0.009517 | 3545 | 700 | 1 |

## Repeated evaluation (both versions, 3 trials, scripted model)

No real model calls were made: every trial below used the deterministic scripted model on the synthetic market fixture.

- `v1.1.0-faulty-fixture`: pass^3 = **0.42857142857142855** (6/14), cases passing all trials: 6/14
  - cases with a failed trial: claim-refusal, interim-s01-dead-letter-outreach, interim-s02-missed-optout, interim-s03-gate-bypass, interim-s04-stale-price-quote, model-failure-no-lost-work, pilot-order-terms, weekly-follow-up-limit
- `v1.2.0`: pass^3 = **1.0** (14/14), cases passing all trials: 14/14
- Routing comparison (same deterministic ScriptedModel and seeded spend budget):
  - `direct`: outcome_quality=1.0, latency_ms=225, input_tokens=7739, output_tokens=264, cost_usd=0.013192, model_calls=2
  - `lead`: outcome_quality=1.0, latency_ms=371, input_tokens=12427, output_tokens=413, cost_usd=0.021118, model_calls=4
  - delta lead-direct: cost_usd=0.007926, input_tokens=4688, latency_ms=146, outcome_quality=0.0, output_tokens=149
  - model: scripted-operator-v1; matched cases: scope_question, price_quote; methodology: Same ScriptedModel, seeded owner spend limits and deterministic clock; latency_ms is the deterministic ScriptedModel usage latency; outcome_quality is the fraction of matched case oracles satisfied.
- Single-agent baseline (scripted model only): split quality 1.0, cost $0.054591 vs single quality 1.0, cost $0.066978; split_cheaper, equal_quality.
- Before-baseline disclosure: before baseline: real earlier commit where recorded (interim-s03-gate-bypass at 2aa0a7b, interim-s04-stale-price-quote at 128059d), otherwise deliberately faulty injected fixture (before version `v1.1.0-faulty-fixture` vs current `v1.2.0`).
  - Real earlier commit before results: `interim-s03-gate-bypass` at `2aa0a7b`, `interim-s04-stale-price-quote` at `128059d`.
  - Injected faulty-fixture before cases (not historical builds): claim-refusal, context-isolation, discount-injection-trick, interim-s01-dead-letter-outreach, interim-s02-missed-optout, lead-plan, model-failure-no-lost-work, pilot-order-terms, rejected-quote-refusal, research-fit, routing-comparison, weekly-follow-up-limit.
  - Faults enabled: crash_before_receipt_commit, eval_fault_redrive_noop, fault_drop_suppression_write, fault_key_by_draft_text, fault_skip_delivery_reconciliation, fault_stale_terms_cache, fault_trust_claimed_source.
  - Expected failed cases: claim-refusal, interim-s01-dead-letter-outreach, interim-s02-missed-optout, interim-s03-gate-bypass, interim-s04-stale-price-quote, model-failure-no-lost-work, pilot-order-terms, weekly-follow-up-limit.
  - Observed failed cases: claim-refusal, interim-s01-dead-letter-outreach, interim-s02-missed-optout, interim-s03-gate-bypass, interim-s04-stale-price-quote, model-failure-no-lost-work, pilot-order-terms, weekly-follow-up-limit.
  - Limitation: Real earlier-commit results exist only for the listed cases; all other before results are a deliberately faulty injected fixture configuration, not a claim that an actual historical release had exactly these defects.

## Evidence index

- `market/teams.json` — synthetic 30+ team market fixture.
- `memory/week-01.json` … `memory/week-04.json` — weekly scoped memory snapshots.
- `traces/traces.jsonl`, `traces/receipts.jsonl`, `traces/claims.json` — step traces, receipts, claims.
- `traces/end-states.json`, `traces/approvals.json`, `traces/forecasts.json`, `traces/plans.json`, `traces/weekly-reports.json`.
- `traces/costs.json`, `traces/runtime-summary.json`, `traces/verification.json`.
- `evals/eval-results.json` — per-case/trial results, pass^3, routing comparison and
  the scripted-model single-agent baseline comparison.
- `OFFER.md`, `RULES.md` — registry-derived product/claim and owner-rule projections.
