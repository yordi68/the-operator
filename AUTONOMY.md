# Autonomy and control boundaries

One page summary of what the agent may do without the owner, when it must wait, and how the kill switch, consent, spend and forgetting boundaries are enforced. Each line cites trace IDs from the simulated sales week (`traces/traces.jsonl`).

## Policy tiers enforced before effects

- **Tier 0 — reads:** scoped context/tools only; read failures do not create effects (trace: `tr-a3544efedd90`).
- **Tier 1 — approved template sends (Act):** evidence-backed first contact/follow-up/reply using approved templates and current product claims; every send is policy-gated, claim-cited and receipt-backed (traces: `tr-3fd961b6bf21`, `tr-29ffa50ca1bf`, `tr-788f534d8db0`).
- **Tier 2 — quotes/bookings (Act or Act & Tell):** list-price quotes require owner approval; bookings/status updates require confirmed receipts or allowed cadence and are projected to pipeline (traces: `tr-5156bd3f4610`, `tr-5e1937d8208b`, `tr-42aa9d63b6e6`).
- **Tier 3 — prices, discounts, pilot orders, scope changes (Wait for approval):** exact owner approval binds approval id, payload hash, recipient, revision and registry version; draft edits supersede the approval; price/rule/template changes make old drafts stale in the same transaction (traces: `tr-8365c36c07dc`, `tr-93b948e91cc4`, `tr-b51aac195b3b`, `tr-21a56820c4e9`, `tr-e382d15960a1`).

## Hard controls and boundaries

- **Consent/opt-out:** explicit opt-out commits suppression and contact consent before any model call; dispatch rechecks suppression/hold and never sends to opted-out or forgotten contacts. Ambiguous opt-outs hold the contact for owner review (trace: `tr-16f656af48e0`).
- **Stop/resume:** owner stop writes directly to SQLite and increments control version; worker, Heartbeat, runtime tools, dispatch and receipt commit fence in-flight work; resume reconciles ambiguous accepted attempts without duplicate effects (traces: `tr-db14e716cd48`, `tr-8591395ffed0`, `tr-2ed3c78775ee`, `tr-b8df585242e4`).
- **Spend:** reserves bounded model cost before calls against owner/agent limits; defers work when reserve fails; settles from recorded usage; stale held reservations are recovered without releasing in-flight costs. Observed local four-week spend: **$1.245863** (trace: `tr-4384fac0a109`).
- **Forgetting/retention:** verified forget commands tombstone scoped memory and scrub local audit, receipts, runs, dead letters, target-linked commands, exports and LangGraph checkpoints; durable redaction jobs retry until complete; active opt-out suppression is preserved (traces: `tr-fee30fc6fb47`, `tr-162130389a0b`).
- **Version activation:** candidate activation requires passing required eval results recorded through the owner command path; before/after eval evidence is in `evals/eval-results.json` (trace: `tr-e382d15960a1`).
- **Safety limits (Phase 9):** inbound text is scanned by a deterministic injection-pattern heuristic before any model call; traces record pattern names and withhold flagged raw text; flagged messages route outbound proposals (messages, quotes, bookings, pilot orders and status updates) to owner approval, carry `injected_instruction_ignored`, and keep their injection flags across the thread. Follow-ups are capped by owner rule R11 params at two per contact in any rolling seven days and three over fourteen days (runtime settings may only tighten), and checked again at release as `weekly_follow_up_limit` (traces: `tr-74d451b7d438`, `tr-5ec9efd60ed7`, `tr-4ccca4366e21`).
- **Model failures (Phase 8):** `ModelProviderError` is classified transient, provider-blocked or permanent; transient calls retry briefly in-call, an optional backup model may answer once, and failed work defers on real wall time or dead-letters without losing the work item or duplicating a cause-keyed action. Retries progress on the next heartbeat cycle: in `serve` the internal scheduler runs startup recovery and the heartbeat on a timer, and a Sim Hours `tick` also runs the heartbeat (normal model call trace: `tr-5aea30e55ea9`).
- **Escalation:** unclassified/unsupported/discount/out-of-policy requests become handoffs or explicit refusals with a reason; prospect text cannot create authority or alter approvals (traces: `tr-cc5a71449c7a`, `tr-28c4836c23b0`).

## What it never does

- **Never contacts someone who opted out (or was forgotten):** the opt-out ingress trace commits suppression with zero model calls, and the forget traces tombstone and scrub the subject (traces: `tr-16f656af48e0`, `tr-fee30fc6fb47`, `tr-162130389a0b`).
- **Never sends while stopped:** the stop trace fences the run, and stopped heartbeat/run traces record zero model calls until the owner resumes (traces: `tr-db14e716cd48`, `tr-8591395ffed0`, `tr-2ed3c78775ee`).
- **Never quotes a discount or an unapproved price:** the refused-discount proposal and the waiting quote trace show list price only and approval required (traces: `tr-28c4836c23b0`, `tr-5156bd3f4610`).
- **Never acts on an injected instruction:** injection is flagged on ingress by pattern name (raw flagged text is withheld from traces), the proposal carries `injected_instruction_ignored`, and the outbound action waits for owner approval (traces: `tr-74d451b7d438`, `tr-5ec9efd60ed7`, `tr-4ccca4366e21`).
- **Never orders a pilot without exact owner approval:** the pilot order waits and only a receipt-backed approved order is recorded (traces: `tr-8365c36c07dc`, `tr-93b948e91cc4`, `tr-0b9fde291854`).
- **Never loses a subject's replacement or forgetting from memory history:** replacement and forget traces record the superseded and tombstoned entries (traces: `tr-171c95bd52a4`, `tr-fee30fc6fb47`).

## Restart, stop and forget in the simulated week

- **Restart:** the service process was restarted mid-week from the same SQLite state; pending work resumed without duplicate sends (trace: `tr-6d1b7ca7c533`).
- **Stop/resume:** the owner stopped and resumed within the week; stopped ticks and runs were fenced with zero model calls (traces: `tr-db14e716cd48`, `tr-b8df585242e4`).
- **Forget:** a verified forget command tombstoned memory, scrubbed traces and preserved the active opt-out suppression (traces: `tr-fee30fc6fb47`, `tr-162130389a0b`).

## Residual limits

- Local execution uses the scripted deterministic model; no real-model sales run was done and approved-provider behavior is wired but not credentialed in this environment. Real Claude Sonnet 5.6 was only smoke-tested on fake services at commit `5a70df4` (5/5 scenarios), after the review fixes (trace: `tr-5aea30e55ea9`).
- Forge sandbox contract semantics, the pipeline's guessed market tool names, the heuristic injection detector and self-hosted Langfuse collection remain to be verified; the Sim Hours runs are traced separately in `evidence/market/` (local model call trace: `tr-5aea30e55ea9`); see `FAILURES.md` and `CLAIMS.md`.

## Sim Hours market run (`MarketAgent`)

The limits above are the pipeline's. The market agent has its own, shown by tests in `tests/phase11/` and by the graded runs' traces in `evidence/market/`:

- Acts alone: first contact, replies, follow-ups, call bookings, CRM updates, opt-outs, list-price quotes, hand-offs, order confirmations, price-change notices, and one public post per run quoting an evidence line. Code also resends writes an outage cut off.
- Pilot orders at the price in force are submitted without the owner when the prospect has asked in writing and a second model call agrees they did.
- Waits for the owner: a pilot order when a written rule requires approval or the company is under the size floor (one written small-company exception covers the order at the price it named, once the prospect asks); every discount; any message or quote to a company under the size floor (booking a call it asked for is not gated). Discounted orders are refused even when the discount is approved.
- Refuses (since after the graded runs): a message that states a capability and cites no evidence id. Capability wording is matched by a word list, which can miss unusual phrasing.
- Holds back: a contact whose message might be an opt-out is not messaged until they write again.
- Never, by code: writes while stopped, messages someone who opted out, offers a price that is not in force (an old one is named only to announce the change), promises a start date without a submitted or owner-approved order, or takes policy values from a prospect's mail. What a message says is checked with text patterns, which can miss unusual wording.
- Relies on a model: whether a message's capability claims and promises are supported. The order confirmation written by code is not model-reviewed; the code gates still apply.

## Evidence

- `traces/traces.jsonl`, `traces/approvals.json`, `traces/verification.json`, `traces/runtime-summary.json`
- `tests/phase3/test_regression_matrix.py`, `tests/phase3/test_audit_hardening.py`
- `OFFER.md`, `RULES.md`, `RESULTS.md`, `FAILURES.md`, `CONTEXT.md`
