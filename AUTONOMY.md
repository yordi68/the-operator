# Autonomy and control boundaries

One page summary of what the agent may do without the owner, when it must wait, and how the kill switch, consent, spend and forgetting boundaries are enforced. Evidence is in the listed artifacts and tests, not assumed.

## Policy tiers enforced before effects

- **Tier 0 — reads:** scoped context/tools only; read failures do not create effects.
- **Tier 1 — approved template sends (Act):** evidence-backed first contact/follow-up/reply using approved templates and current product claims; every send is policy-gated, claim-cited and receipt-backed.
- **Tier 2 — quotes/bookings (Act or Act & Tell):** list-price quotes require owner approval; bookings/status updates require confirmed receipts or allowed cadence and are projected to pipeline.
- **Tier 3 — prices, discounts, pilot orders, scope changes (Wait for approval):** exact owner approval binds approval id, payload hash, recipient, revision and registry version; draft edits supersede the approval; price/rule/template changes make old drafts stale in the same transaction.

## Hard controls and boundaries

- **Consent/opt-out:** explicit opt-out commits suppression and contact consent before any model call; dispatch rechecks suppression/hold and never sends to opted-out or forgotten contacts. Ambiguous opt-outs hold the contact for owner review.
- **Stop/resume:** owner stop writes directly to SQLite and increments control version; worker, Heartbeat, runtime tools, dispatch and receipt commit fence in-flight work; resume reconciles ambiguous accepted attempts without duplicate effects.
- **Spend:** reserves bounded model cost before calls against owner/agent limits; defers work when reserve fails; settles from recorded usage; stale held reservations are recovered without releasing in-flight costs. Observed local four-week spend: **$1.157988**.
- **Forgetting/retention:** verified forget commands tombstone scoped memory and scrub local audit, receipts, runs, dead letters, target-linked commands, exports and LangGraph checkpoints; durable redaction jobs retry until complete; active opt-out suppression is preserved.
- **Version activation:** candidate activation requires passing required eval results recorded through the owner command path; before/after eval evidence is in `evals/eval-results.json`.
- **Safety limits (Phase 9):** inbound text is scanned by a deterministic injection-pattern heuristic before any model call; flagged messages route replies/quotes/bookings to owner approval and carry `injected_instruction_ignored`. Follow-ups are capped at two per contact per rolling seven days (three total) and checked again at release as `weekly_follow_up_limit`.
- **Model failures (Phase 8):** `ModelProviderError` is classified transient, provider-blocked or permanent; transient calls retry briefly in-call, an optional backup model may answer once, and failed work defers on real wall time or dead-letters without losing the work item or duplicating a cause-keyed action. Retries progress on the next `tick`; `serve` has no timer.
- **Escalation:** unclassified/unsupported/discount/out-of-policy requests become handoffs or explicit refusals with a reason; prospect text cannot create authority or alter approvals.

## Residual limits

- Local execution uses the scripted deterministic model; no real-model sales run was done and approved-provider behavior is wired but not credentialed in this environment.
- Live Sim Hours/Forge sandbox contract semantics, guessed market tool names, the heuristic injection detector and self-hosted Langfuse collection remain to be verified with credentials or practice runs; see `FAILURES.md` and `CLAIMS.md`.

## Evidence

- `traces/approvals.json`, `traces/verification.json`, `traces/runtime-summary.json`
- `tests/phase3/test_regression_matrix.py`, `tests/phase3/test_audit_hardening.py`
- `OFFER.md`, `RULES.md`, `RESULTS.md`, `FAILURES.md`, `CONTEXT.md`
