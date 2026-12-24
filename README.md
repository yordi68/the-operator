# Operator Agent

Python service for a persistent lead agent and specialist agents in a simulated sales market. The implementation and phase gates are tracked in [the project plan](plan/implementation-plan.md).

## Run locally

Install Python 3.12 and uv, then run:

```bash
uv sync --locked
uv run pytest -q
uv run operator-agent serve --profile local --database artifacts/operator.sqlite --artifact-dir artifacts
```

`serve` accepts `--profile local` (or an opt-in `simhours-*` profile with the required environment variables), `--host`, `--port`, `--database`, `--artifact-dir`, and `--no-auto-process`. On startup it creates the artifact directories, applies the SQLite migrations, and serves the FastAPI app at `http://127.0.0.1:8000` (interactive docs at `/docs`).

The local profile uses the deterministic scripted model and synthetic service adapters. `OperatorService` uses the SQLite `Database` as the single transactional writer; async HTTP read and readiness endpoints use the `AsyncDatabase` (aiosqlite) facade.

## Agent runtime and tracing (Phase 2)

Every model step runs through the normal service path:

`FastAPI/CLI intake → SQLite inbox → worker lease → scoped context → LangChain chat model adapter (ScriptedChatModel) → Deep Agents graph (create_deep_agent on LangGraph with durable checkpointer) → typed proposal → policy/approval → outbox → adapter → receipt`.

- LangChain, Deep Agents, LangGraph and the LangGraph SQLite checkpointer are wired in `src/operator_agent/runtime/`.
- Graph checkpoints are stored durably beside the operator database at `<database>.langgraph.sqlite` with stable work-item thread ids (`work:<work_item_id>`, plus delegated specialist threads `work:<work_item_id>:<agent_id>`). The worker lease, checkpoints table, policy gate and outbox remain authoritative for approvals and side effects.
- Each role receives scoped read/proposal tools bound to its registry entry plus a virtual work scratch area (`/work/`). Shell execution, unrestricted task delegation, host filesystem access and the default `general-purpose` subagent are disabled; tool calls are checked against scope and recorded in `tool_invocations` and traces.
- Local audit traces include `agent_run`, `model_call`, `context_assembled`, `tool_call`, `policy_decision`, `dispatch` and `receipt` events sharing a `flow_trace_id`. When `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and optionally `LANGFUSE_BASE_URL`/`LANGFUSE_HOST` are set (or passed via `Settings`), the Langfuse LangChain callback handler and explicit policy/receipt observations are attached to the same trace id; Langfuse failures never block local work.

## Scheduling, forgetting and retention (Phase 3)

- Heartbeat ticks are model-free: they expire approvals, recover expired leases, release stale held spend reservations, and enqueue due work at most once per durable `(job_key, due_slot)` in `scheduler_slots`.
- Due jobs include follow-ups (`next_follow_up_at`, blocked/deferred while the prospect has a pending owner decision), stale opportunities with open commitments, periodic delivery status checks (updates order status and queues a receipt-backed status update when changed), weekly owner reports, and expired leases.
- When stopped, the heartbeat/scheduler enqueues nothing and returns `stopped: true`; the worker, agent runtime, and dispatcher fence in-flight work by control version. Stop writes directly to SQLite independent of the simulated market clock.
- Verified `forget_subject` commands tombstone scoped memory, scrub local audit/messages/work payloads/traces/exports and the LangGraph checkpoint database (`<database>.langgraph.sqlite` threads for affected work items), truncate WAL and compact storage, preserve opt-out suppression/contact consent shells, and best-effort delete managed Langfuse traces.
- Deferred spend work can be requeued by the heartbeat after limits change; settlement uses recorded tokens/cost in the spend ledger.

Langfuse configuration is optional for the offline local profile; unset credentials keep the local audit active without network telemetry.

## Smoke check

```bash
curl -s http://127.0.0.1:8000/health
# {"status":"ok","profile":"local"}
curl -s http://127.0.0.1:8000/ready
# {"status":"ready","schema_version":2}
```

Post a synthetic new-prospect event:

```bash
curl -s -X POST http://127.0.0.1:8000/local/events \
  -H 'Content-Type: application/json' \
  -d '{
    "external_event_id": "synthetic-1",
    "type": "new_prospect",
    "received_at": "2026-01-05T08:00:00Z",
    "prospect_id": "synthetic-prospect",
    "contact_id": "synthetic-contact",
    "text": "We have one backlog item with clear acceptance criteria.",
    "metadata": {
      "company": "Synthetic Team",
      "contact_name": "Sam Rivera",
      "contact_email": "sam@synthetic.example"
    },
    "schema_version": "1"
  }'
```

With `auto_process` enabled (the `local` default), the response includes `status`, `event_id`, `work_item_id`, `result` and `processing`; the synthetic runtime researches the prospect and sends one first-contact email through the synthetic mail adapter. Inspect the recorded action:

```bash
curl -s 'http://127.0.0.1:8000/local/actions?status=sent'
```

Other local routes: `POST /local/owner/commands` (validated owner command plus `Authorization: Bearer owner-token-ada`), `GET /local/approvals?status=`, and `GET /local/actions?status=&prospect_id=`. Invalid events or commands are rejected with `422` before any model call or write; unauthorized owner commands return `401`; rejected commands return `409`.
