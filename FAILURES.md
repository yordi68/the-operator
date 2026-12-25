# Failures and known limitations

This file separates observed local failures/regressions from unverified external claims. It is generated from the evidence bundle; do not treat local fixtures as live Sim Hours/Forge verification.

## Deliberately faulty and repaired local failures

- **PLATFORM-S01 / dead-letter recovery:** legacy outreach without `quote_hash` is quarantined in `dead_letters`; valid work proceeds and authorized `redrive_dead_letter` repairs/reuses the work id with one confirmed effect. Evidence: `tests/phase3/test_regression_matrix.py`.
- **PLATFORM-S02 / missed opt-out:** explicit opt-out commits suppression/consent before any model call; duplicate/replay remains suppressed; ambiguous opt-out opens a hold. Evidence: Phase 3 matrix and `traces/` opt-out/approval records.
- **PLATFORM-S03 / provenance bypass:** payload metadata cannot grant owner/manual authority; verified provenance gates dispatch and forged scheduler/manual claims create zero effects. Evidence: Phase 3 matrix `S03`.
- **PLATFORM-S04 / stale price:** price/rule/template changes invalidate pre-existing drafts and approvals; old revisions fail release; fresh exact approval is required. Evidence: Phase 3 matrix `S04` and `tests/phase3/test_audit_hardening.py`.
- **LOCAL-S01..S04:** stale approved draft reapproval, lost pilot receipt reconciliation by stable order id, late opt-out before release, duplicate delivery + lease expiry. Evidence: `tests/phase3/test_regression_matrix.py`.

## Interim scenarios S01-S04: eval cases and before/after results

Each submitted scenario below runs its actual mechanism as an eval case. Before is the recorded earlier repository commit where one exists (real earlier-commit source, not an injected fault), otherwise the deliberately faulty injected fixture labelled as injected; after is the current implementation. Every case runs three trials per version; a case passes only when all three trials pass. Numbers come from `evals/eval-results.json` produced by the same generator run.

| Submitted scenario | Eval case | Before baseline | Before trials | After: current trials |
|---|---|---|---|---|
| S01 The dead-letter outreach (dead-letter outreach) | `interim-s01-dead-letter-outreach` | injected faulty fixture | 0/3 trials (failed checks: authorized_redrive_repairs_same_work, repaired_outreach_delivered_once, replay_no_second_effect, valid_work_proceeds) | 3/3 trials |
| S02 The opt-out that never landed (missed opt-out) | `interim-s02-missed-optout` | injected faulty fixture | 0/3 trials (failed checks: later_tick_queues_no_followup, optout_commits_suppression_blocks_and_cancels, replay_stays_suppressed, zero_sends_after_optout) | 3/3 trials |
| S03 The gate that let the sends through (gate bypass) | `interim-s03-gate-bypass` | earlier commit `2aa0a7b` | 0/3 trials (failed checks: payload_owner_claim_denied) | 3/3 trials |
| S04 The quote that outlived its price (stale price from cache) | `interim-s04-stale-price-quote` | earlier commit `128059d` | 0/3 trials (failed checks: stale_v1_quote_and_approval_invalidated) | 3/3 trials |

## Phase 5 evaluation failures / deliberately faulty fixture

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

## Model failures (Phase 8)

- **Classification and short retry:** `ModelProviderError` carries `error_class` (`transient`, `provider_blocked`, `permanent`), `status_code` and `retry_after`. Transient failures (transport/timeout, 408, 429, 5xx, unreadable response) retry up to twice inside the call (1 s then 3 s, or `Retry-After` when 10 s or less), bounded by the configurable per-call budget (`OPERATOR_MODEL_TIMEOUT_SECONDS`, 45 s default). Evidence: `tests/phase8/test_model_failures.py`, `tests/phase7/test_real_llm_contracts.py`.
- **Backup model:** optional `OPERATOR_MODEL_FALLBACK_NAME`, `OPERATOR_MODEL_FALLBACK_BASE_URL` and `OPERATOR_MODEL_FALLBACK_API_KEY` (URL/key default to the primary). Transient/provider-blocked primary failures fall back once with `reasoning_content` stripped from history; the answering model is recorded in traces. Evidence: `tests/phase8/test_model_failures.py`.
- **Deferral and retry:** model failures charge tokens already used, end the run and release the lease. `transient` work defers using real wall time after 1, 5, 15 then 60 minutes and dead-letters after the 4th retry fails; `provider_blocked` defers every 15 minutes without counting attempts; `permanent` failures (400, 404, 413, 422, prompt over role budget) dead-letter immediately with the cause. Heartbeat requeues deferred items only once their retry time has passed. Existing `redrive_dead_letter` requeues dead-lettered work. Evidence: `tests/phase8/test_model_failures.py`.
- **Queue progress:** `run_until_idle` continues past model failures, stopping after three model failures in a row or immediately on `provider_blocked`. No proposal/policy/sending rule changed; retried work reuses deterministic operation keys so no duplicate outbound action is created. Evidence: `tests/phase8/test_model_failures.py`.
- **Known limits:** retries progress on the next heartbeat cycle. In `serve` the internal scheduler (`worker/scheduler.py`) runs startup recovery and the heartbeat on a timer (default every 30 s, `OPERATOR_HEARTBEAT_INTERVAL_SECONDS`; at most 5 work steps per cycle, `OPERATOR_SCHEDULER_MAX_STEPS`), and a Sim Hours `tick` also runs the heartbeat; a backup at the same provider does not help when the account is out of credit; a timed-out request may still be billed by the provider and that cost is not observable locally.

## Safety limits (Phase 9)

- **Prompt-injection heuristic:** inbound prospect text is matched against named patterns before any model call; flagged context is labelled untrusted, and a flagged message routes outbound message, quote, booking, pilot-order and status-update proposals to owner approval, with injection flags carried across the thread. The detector is heuristic; owner approval and policy gates remain authoritative. Evidence: `src/operator_agent/core/injection.py`, `tests/phase9/test_safety_limits.py`.
- **Injection trace handling:** traces record named injection patterns only; flagged raw text is replaced by the marker `[untrusted_instruction_text_withheld]` in trace content.
- **Weekly follow-up limit:** owner rule R11 params cap follow-ups at most two to the same contact in any rolling seven-day window and at most three over fourteen days; runtime settings may only tighten those caps. The heartbeat defers the next follow-up until the window opens and the release check holds a late eligible follow-up as `weekly_follow_up_limit`. Evidence: `tests/phase9/test_safety_limits.py`, `tests/phase10/test_review_p2_03_follow_up_caps.py`, `evals/eval-results.json` (`weekly-follow-up-limit`).

## Known local/simulation limitations

- The four-week market is synthetic (`market/teams.json`); it exercises deterministic scripted behaviour, not real prospects or production deliverability.
- Local simulation and repeated evals use the deterministic `ScriptedModel`; a real-model sales run was not done, and approved-model latency, quality and token/cost comparisons require credentialed provider execution and are not claimed here. Real Claude Sonnet 5.6 was smoke-tested only on fake services at commit `af0552d` (5/5 scenarios), before these review fixes; that is not a sales week.
- `operator-agent contract-smoke` and HTTP adapters are verified against sanitized local contract fixtures only in this environment. No live Sim Hours or Forge sandbox was contacted during this run.
- Sim Hours is untested against the real service; the live contract page/tool transport (HTTP/JSON path names vs MCP endpoint) remains unverified, and market tool names in `src/operator_agent/simhours_mcp/world_mapping.py` are guesses until a practice run is captured. Path overrides are supported through `SIMHOURS_PATHS_JSON` / `FORGE_PATHS_JSON`.
- Self-hosted Langfuse credentials were not configured during generation; local SQLite traces are authoritative and optional Langfuse export remains outage-safe.
- The before eval baseline runs against a real earlier commit where recorded (the submitted gate-bypass and stale-price cases when the commits are available in git) and otherwise uses an explicit deliberately faulty injected fixture labelled as injected; it is not one preserved historical build artifact.

## Evidence

- Runtime summary: `{"profile": "local", "proposal_count": 155, "receipt_count": 167, "total_spend_usd": 1.245863}`
- Verification result: `traces/verification.json`.
- Evaluation results: `evals/eval-results.json`.
- Credentialed external contract, Langfuse, Sim Hours and approved-model checks were not part of the tracked evidence bundle and remain pending.
