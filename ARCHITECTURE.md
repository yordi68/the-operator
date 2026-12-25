# Architecture

The Operator Agent is one Python 3.12 service running a persistent lead agent with scoped specialists over a transactional SQLite inbox/outbox. Model output never creates an external effect: proposals pass the code-owned policy/approval gate before a durable outbox action reaches an adapter.

## Runtime flow

`FastAPI/CLI intake → SQLite inbox → worker lease/run → scoped context assembly → LangChain chat model adapter → Deep Agents graph on LangGraph (durable checkpointer) → typed Proposal → policy tier/evidence gate + exact owner approval → SQLite outbox action → dispatcher/reconciler → service adapter → receipt → pipeline/memory updates + next work`.

## Agents and one-versus-several choices

- **Lead + three specialists vs one direct agent.** Lead plans, delegates and reports; Research assesses fit; Prospect Engagement writes outreach, quotes, bookings and handoffs; Pilot Delivery prepares orders and status updates. Reason: each role has its own context recipe, tools, memory scopes and authority bounds (`registry/agents.json` / `AGENTS_DEFAULT`, `worker/execution.py:_allowed_proposal_kinds`, `worker/execution.py:_delegation_target`). Measured effect: `evals/eval-results.json` routing comparison (scripted-operator-v1, cases scope_question, price_quote): direct = 2 calls, 7739/264 tokens, $0.013192, 225 ms, quality 1.0; lead = 4 calls, 12427/413 tokens, $0.021118, 371 ms, quality 1.0; delta lead-direct = cost $0.007926, input 4688, latency 146 ms, quality 0.0. Scripted measurement; kept for per-role context scoping and authority bounds, not cheaper routing. Single-agent baseline (scripted model only): split quality 1.0, cost $0.054591 vs single quality 1.0, cost $0.066978; split_cheaper, equal_quality.
- **Research separate from Prospect Engagement.** Reason: Research sees one prospect's profile, contacts, offer, rules and memory facts, not threads; Engagement sees one contact's thread, commitments, terms, claims, fit finding and slots, not others. Measured effect: 35 runs, max 4108 / avg 4016.4 measured tokens, 0 compacted; `research-fit` 3/3 trials and `context-isolation` 3/3 trials on `v1.2.0`. No single-agent A/B baseline was run for this split.
- **Pilot Delivery separate from Prospect Engagement.** Reason: Pilot Delivery sees signed terms, order state, product terms and owner rules, not prospect replies; Engagement never proposes delivery orders. Measured effect: 30 runs, max 4613 / avg 4194.1 measured tokens, 0 compacted; `pilot-order-terms` 3/3 trials and `interim-s03-gate-bypass` 3/3 trials on `v1.2.0`. No single-agent A/B baseline was run for this split.
- **One shared executor vs per-agent code.** All four agents are registry entries run by one `DeepAgentsRuntime`. Measured effect: the second product `acceptance-review` needed only a product entry and ran through the same agents: 18 outbound messages and 3 pilots (`traces/claims.json`, `traces/end-states.json`).
- **One fresh scoped context per invocation vs shared history.** `ContextAssembler` rebuilds context from SQLite per run and excludes every other prospect ID (`ContextAssembler.assemble`, `excluded_scopes`); `context-isolation` 3/3 trials on `v1.2.0`. No A/B shared-history baseline was run.

## Context, persistence and controls

- **Context:** `ContextAssembler` builds one fresh scoped context per invocation from SQLite, protecting active terms, owner rules, offer/claims, templates, goal, open commitments, thread promises and task-required sections before recent history; role token budgets are registry entries (`registry/agents.json`): lead 4000; pilot_delivery 5000; prospect_engagement 5200 (first_contact 5200, follow_up 5200, reply 6000); research 8000. Prospect text is data. Model free text outside verified claims or approved templates routes to owner approval (`core/render.py:approved_free_text_sentences`, `core/policy.py:evaluate_gate`).
- **Persistence:** SQL migrations 001–004 store inbox/outbox, leases, runs, proposals, approvals, attempts, receipts, traces, registries, memory, checkpoints, spend, schedules, goals/plans/forecasts, evals, candidates and Sim Hours tables; LangGraph `SqliteSaver` stores threads in `<database>.langgraph.sqlite`.
- **Controls:** Exact approval binding (approval id, payload hash, recipient, revision, registry version), lease/control-version fencing, wall-clock stop/resume, consent rechecks, spend reserve/settle, eval-gated candidate activation, and forgetting across memory, audit, exports and checkpoints. `/local/*` routes require a source/owner/stakeholder token and return 404 outside `local`; non-local profiles refuse default tokens (`api.py:_guard_local_routes`, `config.py:Settings.__post_init__`).
- **Dispatch and recovery:** Each dispatch attempt has an owner id and a 120 s lease (`worker/dispatch.py:DISPATCH_ATTEMPT_LEASE_SECONDS`, `_dispatch_owner_id`); temporary dispatch/lookup failures retry with exponential backoff from 5 s to 3600 s (`DISPATCH_RETRY_BASE_SECONDS`, `DISPATCH_RETRY_MAX_SECONDS`, `_dispatch_retry_delay`), and held retryable actions re-drive when backoff elapses. Attempts are recorded before adapter calls; ambiguous responses reconcile by lookup or Forge `order_status` on stable `order_id`; duplicate deliveries are deduped by `(verified source, external_event_id)`.
- **Integrations:** Local/offline uses the scripted model and synthetic fault-injectable adapters. External profiles use `httpx` JSON contract adapters for Sim Hours and Forge Factory v1 plus an OpenAI-compatible approved-model adapter; live sandbox verification remains disclosed in `FAILURES.md` and `CLAIMS.md`.
- **Observability and evaluation:** Local SQLite traces/receipts share `flow_trace_id`; optional Langfuse spans are outage-safe and deleted for forgotten subjects. In `serve` the internal scheduler (`worker/scheduler.py`) runs startup recovery and the heartbeat timer; a Sim Hours `tick` also runs the heartbeat, which does model-free due work, delivery checks, stale spend recovery and weekly reports. Simulation exports weekly memory, traces, receipts, costs, forecasts, evals and evidence.
- **Safety limits (Phase 9):** injection is flagged and held for owner approval, and follow-ups are capped (`core/injection.py`, `FAILURES.md`).
- **Model failures (Phase 8):** retry, one optional backup, then defer or dead-letter without duplicate actions (`model/approved.py`, `FAILURES.md`).

## Sim Hours market agent (`MarketAgent`)

The market run bypasses the pipeline above: `simhours_mcp/frontdoor.py` hands events to `MarketAgent`, a lead with three specialists. It does not use the registries, context recipes, policy tiers or outbox, and writes free text with no approved templates. Roles and tools are in `CONTEXT.md`, its gates in `AUTONOMY.md`.

## How a product, rule or agent is added

- **Product:** add an entry to `registry/products.json` (`PRODUCTS_DEFAULT`; validated by `load_registry_files`/`validate_entry` in `registries/store.py`); `seed_defaults()` activates it. Agents read it through `worker/execution.py:_business_context`; delivery comes from `product.delivery_channel`. `UpdatePriceCommand` (`worker/commands.py:_cmd_update_price`) creates a new version and invalidates stale drafts.
- **Rule:** add to `owner.rules` in `registry/owner.json` (`OWNER_DEFAULT`) or send `UpdateRuleCommand` (`worker/commands.py:_cmd_update_rule`), which creates a new owner version and invalidates affected actions. Rules reach agents whose recipe includes `owner_rules`/`terms`/`product_terms` (Research, Engagement, Pilot Delivery; not Lead).
- **Agent:** add an entry to `registry/agents.json` (`AGENTS_DEFAULT`; schema `contracts/registry.py:AgentEntry`) and seed it. Routing, allowlists and the lead output contract come from active registry entries (`worker/execution.py:_work_route`, `_delegation_target`, `_allowed_proposal_kinds`; `contracts/output_contracts.py:_lead_plan`), so a new specialist works from an entry file with no code change (P2-03).
- **Template:** `ApproveTemplateCommand` handled by `worker/commands.py:_cmd_approve_template` validates and activates a new instruction version and invalidates old drafts bound to the previous version.

## Built on reused frameworks and deployment

- **Reused frameworks:** LangChain, Deep Agents, LangGraph and its SQLite checkpointer, FastAPI, Pydantic, httpx, the MCP Python SDK, `standardwebhooks`, Langfuse, aiosqlite, uv, pytest.
- **Deployment:** `Dockerfile` builds a non-root image with a `/data` volume for SQLite/WAL/SHM, checkpoints and artifacts; `/health` and `/ready` verify liveness and schema; `docker-compose.yml` supports local and opt-in smoke/Langfuse config.

Operational commands and evidence paths are in `README.md` and the release documents.
