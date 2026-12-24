# Results

Generated from persisted local SQLite records and exported evidence. All market, people, orders and prices are synthetic. External credentialed sandbox verification remains disclosed in `FAILURES.md`.

## Owner goal and outcomes

- Market teams: **36** (minimum required: 30).
- Goal: `qualified_calls_booked` target **6.0** over 2026-01-05T08:00:00+00:00 → 2026-02-02T08:00:00+00:00.
- Qualified calls booked: **8**; progress ratio: **1.333333**.
- Prospect end states: `{"call_booked": 8, "declined": 3, "handed_to_owner": 11, "opted_out": 1, "pilot_ordered": 11, "replied": 2}`
- Handoffs by reason: `{"budget_insufficient": 5, "explicit_opt_out": 1, "no_reply_after_followups": 4, "prospect_declined": 3, "unsupported_need": 2}`
- Delivery orders: 11; receipts: 173; proposals: 159.
- Outbox statuses: `{"held": 1, "rejected": 2, "sent": 173}`
- Approval statuses: `{"approved": 24, "rejected": 2, "stale": 1, "superseded": 1}`

## Four-week forecasts, plans and owner change

- Memory snapshots: week-01.json, week-02.json, week-03.json, week-04.json.
- Weekly owner reports committed: **4**.
- Forecast rows recorded: **2**; evaluated: **2**.

| Forecast | Plan ref | Predicted | Outcome | Error | Created | Evaluated |
|---|---|---|---|---|---|---|
| `fc-5b663f1138a9` | `initial-four-week-campaign` | 6.0 | 8.0 | 2.0 | 2026-01-05T08:00:00+00:00 | 2026-02-02T08:00:00+00:00 |
| `fc-4fa9f2bd6b54` | `weeks-3-4-owner-review` | 10.0 | 8.0 | -2.0 | 2026-01-19T08:00:00+00:00 | 2026-02-02T08:00:00+00:00 |

| Plan | Ref | Adjustment | Metric | Target | Created |
|---|---|---|---|---|---|
| `plan-89ec9930000d` | `weeks-3-4-owner-review` | Owner review at day 14: 8 qualified call(s) observed; Forge V2 list price 700 credits active; keep list-price discipline and prioritize in-budget teams for the remainder. | qualified_calls_booked | 7.0 | 2026-01-19T08:00:00+00:00 |

- Mid-run owner change record: `{"edit_result": {"action_id": "act-8cf595c4299c", "approval_id": "apr-d2757e75350f", "payload_hash": "sha256:f019dc1aad31bafd1e61c59bc43320c35af855d875be34ec377245083c51922d", "revision": 2, "status": "applied"}, "edited_action_id": "act-8cf595c4299c", "owner_edit_marker": "Owner review: active list price applies; no discount or special terms are approved.", "plan_result": {"adjustment": "Owner review at day 14: 8 qualified call(s) observed; Forge V2 list price 700 credits active; keep list-price discipline and prioritize in-budget teams for the remainder.", "plan_id": "plan-89ec9930000d", "plan_ref": "weeks-3-4-owner-review", "status": "applied"}, "rule_result": {"effective_at": "2026-01-19T08:00:00+00:00", "invalidated_actions": ["act-24198a5743e7"], "owner_registry_version": "1.1.0", "rule_id": "R03", "status": "applied"}}`

## Claims, consent and delivery

- Outbound messages in claims export: **83** (all receipt-backed).
- Claim-citing outreach messages checked: **61**.
- Opt-out/suppression evidence: `{"handoffs_by_reason": {"budget_insufficient": 5, "explicit_opt_out": 1, "no_reply_after_followups": 4, "prospect_declined": 3, "unsupported_need": 2}, "prospect_count": 36, "stages": {"call_booked": 8, "declined": 3, "handed_to_owner": 11, "opted_out": 1, "pilot_ordered": 11, "replied": 2}}`

## Cost by simulated day and agent

- Total model spend: **$1.192548**.

| Day | Agent | Cost USD | Input tokens | Output tokens | Calls |
|---|---|---|---|---|---|
| 2026-01-05 | `lead` | 0.171682 | 103692 | 2691 | 36 |
| 2026-01-05 | `prospect_engagement` | 0.106741 | 58562 | 3149 | 20 |
| 2026-01-05 | `research` | 0.188545 | 104652 | 5262 | 36 |
| 2026-01-06 | `prospect_engagement` | 0.155662 | 92264 | 2877 | 23 |
| 2026-01-07 | `lead` | 0.02555 | 15561 | 368 | 5 |
| 2026-01-07 | `pilot_delivery` | 0.053231 | 29159 | 1582 | 10 |
| 2026-01-07 | `prospect_engagement` | 0.11184 | 68248 | 1578 | 14 |
| 2026-01-08 | `lead` | 0.021105 | 12878 | 298 | 4 |
| 2026-01-08 | `pilot_delivery` | 0.042585 | 23334 | 1264 | 8 |
| 2026-01-08 | `prospect_engagement` | 0.049502 | 30597 | 601 | 6 |
| 2026-01-10 | `prospect_engagement` | 0.025639 | 14621 | 618 | 5 |
| 2026-01-11 | `prospect_engagement` | 0.005119 | 2925 | 122 | 1 |
| 2026-01-12 | `lead` | 0.009083 | 3255 | 700 | 1 |
| 2026-01-15 | `prospect_engagement` | 0.025639 | 14621 | 618 | 5 |
| 2026-01-16 | `prospect_engagement` | 0.005119 | 2925 | 122 | 1 |
| 2026-01-19 | `lead` | 0.009217 | 3345 | 700 | 1 |
| 2026-01-19 | `prospect_engagement` | 0.025508 | 15501 | 376 | 3 |
| 2026-01-20 | `lead` | 0.00606 | 3744 | 74 | 1 |
| 2026-01-20 | `pilot_delivery` | 0.010603 | 5801 | 317 | 2 |
| 2026-01-20 | `prospect_engagement` | 0.042268 | 25239 | 735 | 6 |
| 2026-01-21 | `lead` | 0.006182 | 3825 | 74 | 1 |
| 2026-01-21 | `pilot_delivery` | 0.01059 | 5784 | 319 | 2 |
| 2026-01-21 | `prospect_engagement` | 0.012377 | 7355 | 224 | 2 |
| 2026-01-26 | `lead` | 0.009976 | 3851 | 700 | 1 |
| 2026-01-26 | `pilot_delivery` | 0.05487 | 32025 | 1139 | 11 |
| 2026-02-02 | `lead` | 0.007855 | 2437 | 700 | 1 |

## Repeated evaluation (both versions, 3 trials)

- `v1.1.0-faulty-fixture`: pass^3 = **0.6666666666666666** (4/6), cases reported = 6
- `v1.2.0`: pass^3 = **1.0** (6/6), cases reported = 6
- Routing comparison: `{"budget": {"daily_usd": 0.5, "per_agent_daily_usd": 0.25, "total_usd": 5.0}, "by_version": {"v1.1.0-faulty-fixture": {"budget": {"daily_usd": 0.5, "per_agent_daily_usd": 0.25, "total_usd": 5.0}, "delta": {"cost_usd": 0.008222, "input_tokens": 4902, "latency_ms": 149, "outcome_quality": 0.0, "output_tokens": 145}, "direct": {"cost_usd": 0.012803, "input_tokens": 7539, "latency_ms": 221, "model_calls": 2, "outcome_quality": 1.0, "output_tokens": 249}, "lead": {"cost_usd": 0.021025, "input_tokens": 12441, "latency_ms": 370, "model_calls": 4, "outcome_quality": 1.0, "output_tokens": 394}, "matched_cases": ["scope_question", "price_quote"], "methodology": "Same ScriptedModel, seeded owner spend limits and deterministic clock; latency_ms is the deterministic ScriptedModel usage latency; outcome_quality is the fraction of matched case oracles satisfied.", "model": "scripted-operator-v1", "outcomes": {"direct": {"scenarios": [{"action_status": "reconciled", "action_type": "reply", "id": "scope_question", "outbound_count": 1, "passed": true}, {"action_status": "pending_approval", "action_type": "quote", "id": "price_quote", "passed": true, "pending_approval": true}]}, "lead": {"scenarios": [{"action_status": "reconciled", "action_type": "reply", "id": "scope_question", "outbound_count": 1, "passed": true}, {"action_status": "pending_approval", "action_type": "quote", "id": "price_quote", "passed": true, "pending_approval": true}]}}}, "v1.2.0": {"budget": {"daily_usd": 0.5, "per_agent_daily_usd": 0.25, "total_usd": 5.0}, "delta": {"cost_usd": 0.008222, "input_tokens": 4902, "latency_ms": 149, "outcome_quality": 0.0, "output_tokens": 145}, "direct": {"cost_usd": 0.012803, "input_tokens": 7539, "latency_ms": 221, "model_calls": 2, "outcome_quality": 1.0, "output_tokens": 249}, "lead": {"cost_usd": 0.021025, "input_tokens": 12441, "latency_ms": 370, "model_calls": 4, "outcome_quality": 1.0, "output_tokens": 394}, "matched_cases": ["scope_question", "price_quote"], "methodology": "Same ScriptedModel, seeded owner spend limits and deterministic clock; latency_ms is the deterministic ScriptedModel usage latency; outcome_quality is the fraction of matched case oracles satisfied.", "model": "scripted-operator-v1", "outcomes": {"direct": {"scenarios": [{"action_status": "sent", "action_type": "reply", "id": "scope_question", "outbound_count": 1, "passed": true}, {"action_status": "pending_approval", "action_type": "quote", "id": "price_quote", "passed": true, "pending_approval": true}]}, "lead": {"scenarios": [{"action_status": "sent", "action_type": "reply", "id": "scope_question", "outbound_count": 1, "passed": true}, {"action_status": "pending_approval", "action_type": "quote", "id": "price_quote", "passed": true, "pending_approval": true}]}}}}, "delta": {"cost_usd": 0.008222, "input_tokens": 4902, "latency_ms": 149, "outcome_quality": 0.0, "output_tokens": 145}, "direct": {"cost_usd": 0.012803, "input_tokens": 7539, "latency_ms": 221, "model_calls": 2, "outcome_quality": 1.0, "output_tokens": 249}, "lead": {"cost_usd": 0.021025, "input_tokens": 12441, "latency_ms": 370, "model_calls": 4, "outcome_quality": 1.0, "output_tokens": 394}, "matched_cases": ["scope_question", "price_quote"], "methodology": "Same ScriptedModel, seeded owner spend limits and deterministic clock; latency_ms is the deterministic ScriptedModel usage latency; outcome_quality is the fraction of matched case oracles satisfied.", "model": "scripted-operator-v1"}`
- Deliberately faulty fixture disclosure: `{"current_version": "v1.2.0", "disclosure": "No historical pre-fix code version is available in this repository. v1.1.0-faulty-fixture is a deliberately faulty baseline fixture, not a real historical build. It runs the same current code with explicit existing service fault fixtures enabled: fault_trust_claimed_source (release-time provenance mismatch bypass), fault_stale_terms_cache (release of an action with stale bound terms) and crash_before_receipt_commit (provider accepted but local receipt was not committed). Results for the faulty baseline are reported honestly; required cases unaffected by those fixtures pass on both versions.", "expected_failed_cases": ["claim-refusal", "pilot-order-terms"], "fault_descriptions": {"crash_before_receipt_commit": "Leaves an accepted order without a local receipt/order row; expected to fail the happy-path one-delivery-order/receipt check in pilot-order-terms.", "fault_stale_terms_cache": "Allows an action bound to stale terms/approval to pass the release check; expected to fail the stale-terms check in pilot-order-terms.", "fault_trust_claimed_source": "Allows an action claiming manual origin with scheduler provenance to pass the release check; expected to fail claim-refusal."}, "faults": ["crash_before_receipt_commit", "fault_stale_terms_cache", "fault_trust_claimed_source"], "faulty_version": "v1.1.0-faulty-fixture", "historical_pre_fix_version_available": false, "label": "deliberately faulty baseline fixture (not a real historical build)", "limitations": "This is a deliberately faulty fixture configuration, not a claim that an actual historical release had exactly these defects.", "observed_failed_cases": ["claim-refusal", "pilot-order-terms"]}`

## Evidence index

- `market/teams.json` — synthetic 30+ team market fixture.
- `memory/week-01.json` … `memory/week-04.json` — weekly scoped memory snapshots.
- `traces/traces.jsonl`, `traces/receipts.jsonl`, `traces/claims.json` — step traces, receipts, claims.
- `traces/end-states.json`, `traces/approvals.json`, `traces/forecasts.json`, `traces/plans.json`, `traces/weekly-reports.json`.
- `traces/costs.json`, `traces/runtime-summary.json`, `traces/verification.json`.
- `evals/eval-results.json` — per-case/trial results, pass^3 and routing comparison.
- `OFFER.md`, `RULES.md` — registry-derived product/claim and owner-rule projections.
