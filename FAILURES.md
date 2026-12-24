# Failures and known limitations

This file separates observed local failures/regressions from unverified external claims. It is generated from the evidence bundle; do not treat local fixtures as live Sim Hours/Forge verification.

## Deliberately faulty and repaired local failures

- **PLATFORM-S01 / dead-letter recovery:** legacy outreach without `quote_hash` is quarantined in `dead_letters`; valid work proceeds and authorized `redrive_dead_letter` repairs/reuses the work id with one confirmed effect. Evidence: `tests/phase3/test_regression_matrix.py`.
- **PLATFORM-S02 / missed opt-out:** explicit opt-out commits suppression/consent before any model call; duplicate/replay remains suppressed; ambiguous opt-out opens a hold. Evidence: Phase 3 matrix and `traces/` opt-out/approval records.
- **PLATFORM-S03 / provenance bypass:** payload metadata cannot grant owner/manual authority; verified provenance gates dispatch and forged scheduler/manual claims create zero effects. Evidence: Phase 3 matrix `S03`.
- **PLATFORM-S04 / stale price:** price/rule/template changes invalidate pre-existing drafts and approvals; old revisions fail release; fresh exact approval is required. Evidence: Phase 3 matrix `S04` and `tests/phase3/test_audit_hardening.py`.
- **LOCAL-S01..S04:** stale approved draft reapproval, lost pilot receipt reconciliation by stable order id, late opt-out before release, duplicate delivery + lease expiry. Evidence: `tests/phase3/test_regression_matrix.py`.

## Interim scenarios S01-S04: eval cases and before/after results

Before is the deliberately faulty baseline fixture; after is the current implementation. Every case runs three trials per version; a case passes only when all three trials pass. Numbers come from `evals/eval-results.json` produced by the same generator run.

| Interim scenario | Eval case | Before: faulty fixture trials | After: current trials |
|---|---|---|---|
| S01 stale approved quote after V2 price change | `interim-s01-stale-quote` | 0/3 trials (failed checks: fresh_v2_quote_pending_same_operation, replay_no_extra_effect, sent_v2_once_no_v1, stale_release_recheck_holds) | 3/3 trials |
| S02 lost delivery receipt reconciled by stable order id | `interim-s02-reconcile-delivery` | 0/3 trials (failed checks: reconciled_by_lookup_once, replay_no_second_effect) | 3/3 trials |
| S03 opt-out before release blocks reply and follow-up | `interim-s03-optout-before-release` | 0/3 trials (failed checks: follow_up_cancelled, later_tick_queues_no_followup, optouts_accepted_without_model, queued_reply_blocked…) | 3/3 trials |
| S04 duplicate delivery and stale-lease draft reuse cause key | `interim-s04-stale-lease-draft` | 0/3 trials (failed checks: dispatch_sent_once, replacement_draft_reuses_cause_key) | 3/3 trials |

## Phase 5 evaluation failures / deliberately faulty fixture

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

## Model failures (Phase 8)

- **Classification and short retry:** `ModelProviderError` carries `error_class` (`transient`, `provider_blocked`, `permanent`), `status_code` and `retry_after`. Transient failures (transport/timeout, 408, 429, 5xx, unreadable response) retry up to twice inside the call (1 s then 3 s, or `Retry-After` when 10 s or less), bounded by the configurable per-call budget (`OPERATOR_MODEL_TIMEOUT_SECONDS`, 45 s default). Evidence: `tests/phase8/test_model_failures.py`, `tests/phase7/test_real_llm_contracts.py`.
- **Backup model:** optional `OPERATOR_MODEL_FALLBACK_NAME`, `OPERATOR_MODEL_FALLBACK_BASE_URL` and `OPERATOR_MODEL_FALLBACK_API_KEY` (URL/key default to the primary). Transient/provider-blocked primary failures fall back once with `reasoning_content` stripped from history; the answering model is recorded in traces. Evidence: `tests/phase8/test_model_failures.py`.
- **Deferral and retry:** model failures charge tokens already used, end the run and release the lease. `transient` work defers using real wall time after 1, 5, 15 then 60 minutes and dead-letters after the 4th retry fails; `provider_blocked` defers every 15 minutes without counting attempts; `permanent` failures (400, 404, 413, 422, prompt over role budget) dead-letter immediately with the cause. Heartbeat requeues deferred items only once their retry time has passed. Existing `redrive_dead_letter` requeues dead-lettered work. Evidence: `tests/phase8/test_model_failures.py`.
- **Queue progress:** `run_until_idle` continues past model failures, stopping after three model failures in a row or immediately on `provider_blocked`. No proposal/policy/sending rule changed; retried work reuses deterministic operation keys so no duplicate outbound action is created. Evidence: `tests/phase8/test_model_failures.py`.
- **Known limits:** retries run on the next Sim Hours `tick` (`serve` has no timer of its own); a backup at the same provider does not help when the account is out of credit; a timed-out request may still be billed by the provider and that cost is not observable locally.

## Safety limits (Phase 9)

- **Prompt-injection heuristic:** inbound prospect text is matched against named patterns before any model call, traces record pattern names (not raw text), and a flagged message routes any reply/quote/booking proposal to owner approval. The detector is heuristic and not a proof that all injection wording is caught; owner approval and policy gates remain the authoritative controls. Evidence: `src/operator_agent/core/injection.py`, `tests/phase9/test_safety_limits.py`.
- **Weekly follow-up limit:** at most two follow-ups are sent to one contact in a rolling seven-day window and at most three in total. The heartbeat defers the next follow-up until the window opens and the release check holds a late eligible follow-up as `weekly_follow_up_limit`. Evidence: `tests/phase9/test_safety_limits.py`, `evals/eval-results.json` (`weekly-follow-up-limit`).

## Known local/simulation limitations

- The four-week market is synthetic (`market/teams.json`); it exercises deterministic scripted behaviour, not real prospects or production deliverability.
- Local simulation and repeated evals use the deterministic `ScriptedModel`; a real-model sales run was not done, and approved-model latency, quality and token/cost comparisons require credentialed provider execution and are not claimed here.
- `operator-agent contract-smoke` and HTTP adapters are verified against sanitized local contract fixtures only in this environment. No live Sim Hours or Forge sandbox was contacted during this run.
- Sim Hours is untested against the real service; the live contract page/tool transport (HTTP/JSON path names vs MCP endpoint) remains unverified, and market tool names in `src/operator_agent/simhours_mcp/world_mapping.py` are guesses until a practice run is captured. Path overrides are supported through `SIMHOURS_PATHS_JSON` / `FORGE_PATHS_JSON`.
- Self-hosted Langfuse credentials were not configured during generation; local SQLite traces are authoritative and optional Langfuse export remains outage-safe.
- The eval baseline is an explicit deliberately faulty fixture for historical pre-fix comparison, not a preserved historical build artifact.

## Evidence

- Runtime summary: `{"profile": "local", "proposal_count": 159, "receipt_count": 172, "total_spend_usd": 1.157988}`
- Verification result: `traces/verification.json`.
- Evaluation results: `evals/eval-results.json`.
- Credentialed external contract, Langfuse, Sim Hours and approved-model checks were not part of the tracked evidence bundle and remain pending.
