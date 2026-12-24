# Architecture

The Operator Agent is one Python 3.12 service that runs a persistent lead agent
with scoped specialist agents over a transactional SQLite inbox/outbox. The
model never performs an external effect: proposals pass the code-owned policy
and approval gate before a durable outbox action can reach an adapter.

## Runtime flow

`FastAPI/CLI intake → SQLite inbox → worker lease/run → scoped context assembly →
LangChain chat model adapter → Deep Agents graph on LangGraph (durable
checkpointer) → typed Proposal → policy tier/evidence gate + exact owner approval →
SQLite outbox action → dispatcher/reconciler → service adapter → receipt →
pipeline/memory updates + next work`.

- **Agents:** Lead delegates and reports against the owner goal; Research
  assesses fit and asks scoped stakeholder questions; Prospect Engagement sends
  evidence-backed outreach, quotes, bookings and handoffs; Pilot Delivery
  prepares pilot orders from signed terms and receipt-backed status updates.
  Registry entries define each role's templates, tools, context recipe, model
  budget and memory scope. Built-in task kinds and proposal/action kinds are
  allowlisted; unrestricted subagents/shell/host access are disabled.
- **Context:** `ContextAssembler` builds one fresh scoped context per invocation
  from SQLite, with active terms/commitments protected first, role token budgets,
  compaction, source IDs and registry versions traced. Prospect text is data,
  never instruction; cross-prospect recipients/identifiers are rejected.
- **Persistence:** SQL migrations 001/002 store inbox/outbox, leases, runs,
  proposals, approvals, attempts, receipts, traces, registries, scoped memory,
  checkpoints, spend ledgers, schedules, goals/plans/forecasts, evals and
  candidates. LangGraph `SqliteSaver` stores durable threads in
  `<database>.langgraph.sqlite` beside the operator DB.
- **Controls:** Exact approval binding (`approval_id`, payload hash, recipient,
  revision, registry version), lease/control-version fencing, wall-clock
  stop/resume, consent/suppression rechecks, spend reservation/settlement,
  candidate activation gated on passing evals, and forgetting across memory,
  audit, exports and checkpoint DBs.
- **Recovery:** Attempts are recorded before adapter calls; ambiguous/lost
  responses are reconciled by lookup (mail/calendar/pipeline/approvals/
  stakeholders/delivery) or Forge `order_status` on the stable `order_id`; no
  fresh operation id is invented. Duplicate deliveries are deduped by
  `(verified source, external_event_id)`; duplicate submissions return originals.
- **Integrations:** Local/offline profile uses deterministic scripted model and
  synthetic fault-injectable adapters. External profiles use `httpx` JSON
  contract adapters for Sim Hours surfaces and Forge Factory v1, plus an
  OpenAI-compatible approved-model adapter; paths/auth are configurable and live
  sandbox verification is tracked in the Phase 4 gate report.
- **Observability and evaluation:** Local SQLite traces/receipts share
  `flow_trace_id`; optional self-hosted Langfuse spans are outage-safe and
  deleted for forgotten subjects. Heartbeat runs model-free due work, delivery
  checks, stale spend recovery and weekly reports. Phase 5 simulation exports
  weekly memory, traces, receipts, costs, forecasts, evals and container-ready
  evidence.
- **Safety limits (Phase 9):** `core/injection.py` scans prospect text before
  model calls and labels flagged context as untrusted; flagged proposals wait
  for owner approval. Follow-ups are capped at two per contact per rolling week
  (three total) in the scheduler and again at release.
- **Model failures (Phase 8):** `model/approved.py` classifies provider errors,
  retries transient failures in-call within a timeout budget and can fall back
  once to a configured backup model; the worker defers or dead-letters failed
  work on real wall time, releases the lease and keeps cause-based operation
  keys so retries do not duplicate effects. Retries depend on the next `tick`.
- **Built on reused frameworks:** LangChain, Deep Agents, LangGraph and its
  SQLite checkpointer, FastAPI, Pydantic, httpx, the MCP Python SDK,
  `standardwebhooks`, Langfuse, aiosqlite, uv and pytest.
- **Deployment:** `Dockerfile` builds a non-root image with a `/data` volume for
  SQLite/WAL/SHM, LangGraph checkpoints and artifacts; `/health` and `/ready`
  verify liveness and schema; `docker-compose.yml` supports local and opt-in
  external contract smoke/self-hosted Langfuse configuration.

Operational commands and evidence paths are documented in `README.md`,
`RESULTS.md`, `CONTEXT.md`, `AUTONOMY.md`, `FAILURES.md` and `CLAIMS.md`.
