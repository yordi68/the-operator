# Operator Agent

Python service for a persistent lead agent and specialist agents in a simulated sales market. The implementation phases, safety controls and evidence bundle are summarized in this README and the generated release documents (`RESULTS.md`, `FAILURES.md`, `CLAIMS.md`, `AUTONOMY.md`, `ARCHITECTURE.md`, `CONTEXT.md`).

**Reviewing the graded runs?** `MarketAgent` (`src/operator_agent/simhours_mcp/market_agent.py`) is the assessed design; start at [EVIDENCE.md](EVIDENCE.md).

### Reused work and own work

**Reused work (credited, not ours).** The project is built on Python 3.12 and these open-source frameworks/libraries: FastAPI and Uvicorn (HTTP service), Pydantic (contracts/validation), aiosqlite and SQLite (durable state), LangChain, Deep Agents and LangGraph with `langgraph-checkpoint-sqlite` (agent runtime and durable graph checkpoints), httpx (HTTP contract adapters), the MCP Python SDK (Sim Hours `/mcp` front door), `standardwebhooks` (signed webhook verification), Langfuse (optional tracing), `uv`/Hatchling (packaging) and `pytest` (tests). We call these libraries through their public APIs and keep their code unmodified; their licenses and ownership remain theirs. The delivery harness referenced by the product registry is the separately built Week 2 product, reached through its HTTP/JSON contract and not vendored here.

**Own work (written for this submission).** Everything else in this repository is our own work for TRP2 Week 3: the operator service under `src/operator_agent/` (SQLite schema and migrations, scoped context assembler, registry schemas and default entries, policy tiers and release-time rechecks, approvals, outbox/attempt/receipt reconciliation, heartbeat scheduler, opt-out/suppression and forgetting/retention, model-failure handling, prompt-injection detector, scripted and OpenAI-compatible model adapters, HTTP API and Sim Hours MCP front door, synthetic market/simulation and evidence export, release-document generators), the evaluation harness and submitted-scenario eval cases (`src/operator_agent/evaluation.py`, `src/operator_agent/eval_submitted.py`), skills/playbooks, scripts, container files, `market/` data, generated evidence/results, and the tests under `tests/`. The market, people and model outputs are synthetic fixtures, not third-party data.

## Run locally

Install Python 3.12 and uv, then run:

```bash
uv sync --locked
uv run pytest -q
uv run operator-agent serve --profile local --database artifacts/operator.sqlite --artifact-dir artifacts
```

`serve` accepts `--profile local` (or an opt-in `simhours-*` profile with the required environment variables), `--host`, `--port`, `--database`, `--artifact-dir`, and `--no-auto-process`. On startup it creates the artifact directories, applies the SQLite migrations, and serves the FastAPI app at `http://127.0.0.1:8000` (interactive docs at `/docs`). The local profile keeps the documented default tokens and accepts `/local/*` routes with them; every non-local profile refuses to start with any default or empty source, owner or stakeholder token, and disables `/local/*` routes (`/health`, `/ready` and `/mcp` stay available).

The local profile uses the deterministic scripted model and synthetic service adapters. `OperatorService` uses the SQLite `Database` as the single transactional writer; async HTTP read and readiness endpoints use the `AsyncDatabase` (aiosqlite) facade.

### Running with a real model

`ApprovedChatModel` (`src/operator_agent/model/approved.py`) calls an OpenAI-compatible chat endpoint with native tool schemas, a stable per-work-item/agent `x-opencode-session` header, and `User-Agent: operator-agent/0.1`. Approved-model calls get at least an 8192-token output ceiling for provider reasoning headroom (`ApprovedChatModel.min_output_tokens`), and spend is reserved at that ceiling times the agent's max turns; the deterministic scripted path reserves each agent entry's configured output limit. Each role's instructions include the exact JSON output contract its parser accepts; typed tool argument schemas constrain proposal tools while code-side scope checks remain authoritative. Configure `OPERATOR_MODEL_API_KEY`, `OPERATOR_MODEL_BASE_URL` and `OPERATOR_MODEL_NAME`, then run the isolated four-agent smoke test with `uv run --env-file .env scripts/live_smoke.py`. It uses only the local profile, fake adapters and a temporary database, prints tools called, proposal kind, status and tokens per role, and exits non-zero if any role does not produce a committed valid proposal. Never commit `.env`.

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

Langfuse configuration is optional for the offline local profile; unset credentials keep the local audit active without network telemetry. For a self-hosted instance set `LANGFUSE_BASE_URL` to your own Langfuse URL plus that project's public/secret keys; Langfuse Cloud is not required.

## External adapters, docs and containers (Phase 4)

External profiles (`simhours-sandbox`, `simhours-practice`, `simhours-graded`) wire the same service core through HTTP JSON contract adapters in `src/operator_agent/adapters/` and an approved-model HTTP adapter in `src/operator_agent/model/approved.py`:

```bash
export SIMHOURS_BASE_URL="https://sandbox.example"
export SIMHOURS_API_KEY="..."
export FORGE_BASE_URL="https://forge-sandbox.example"   # optional; defaults to SIMHOURS_* if omitted
export FORGE_API_KEY="..."
export OPERATOR_MODEL_BASE_URL="https://model.example/v1"
export OPERATOR_MODEL_API_KEY="..."
export OPERATOR_MODEL_NAME="approved-model-v1"
# Optional pricing and spend-limit overrides
export OPERATOR_MODEL_INPUT_USD_PER_1K="0.0015"       # default: scripted-model input price constant
export OPERATOR_MODEL_OUTPUT_USD_PER_1K="0.0060"      # default: scripted-model output price constant
export OPERATOR_SPEND_TOTAL_USD="5"                  # default: owner registry total limit
export OPERATOR_SPEND_DAILY_USD="0.5"                # default: owner registry daily limit
export OPERATOR_SPEND_AGENT_DAILY_USD="0.25"         # default: owner per-agent and agent daily limits
# Required random non-default tokens for non-local profiles (local keeps its defaults)
export OPERATOR_SOURCE_TOKEN="..."
export OPERATOR_OWNER_TOKEN="..."
export OPERATOR_STAKEHOLDER_TOKEN="..."
# Optional contract-path overrides (live contract page is authoritative)
export SIMHOURS_PATHS_JSON='{"mail_send":"/v1/mail/messages","clock":"/v1/clock"}'
export FORGE_PATHS_JSON='{"submit_order":"/v1/factory/orders"}'
export OPERATOR_HTTP_TIMEOUT_SECONDS="10"
```

- `POST`/`GET` transport failures are classified conservatively: pre-send connection failures are unavailable; lost responses after a mutating send are ambiguous and reconciled by lookup using the original operation/key or stable Factory `order_id`. Duplicate `order_id` submissions return the original order.
- Pilot delivery is selected from the active product registry's `delivery_channel.adapter` (`forge_factory_v1` or `simhours_market_v1`). The proposal order's channel must match the active product configuration or dispatch fails closed; the Forge and market endpoints can be the same sandbox host or separate hosts.
- Event, clock, mail, calendar, pipeline, owner-approval, stakeholder and market-delivery adapters are implemented over `httpx`; the live Sim Hours contract page/tool names still need credentialed verification before practice/graded runs.

Read-only contract smoke (safe to run against an assigned sandbox; writes sanitized JSON evidence and exits nonzero on failure):

```bash
uv run operator-agent contract-smoke --profile simhours-sandbox --artifact-dir artifacts
# evidence: artifacts/contract-smoke.json
```

`OFFER.md` and `RULES.md` are generated from the active versioned registry (never edited by hand):

```bash
uv run operator-agent generate-docs --database artifacts/operator.sqlite --output-dir .
```

Docker packaging keeps SQLite, its WAL/SHM sidecars, the LangGraph checkpoint database (`/data/operator.sqlite.langgraph.sqlite`) and artifacts on one persistent volume (`/data`):

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health
curl -s http://127.0.0.1:8000/ready
# Optional read-only external contract smoke through the image entrypoint
docker compose --profile contract-smoke run --rm contract-smoke
# Local container smoke: build, run, one synthetic effect, restart on same volume
scripts/container_smoke.sh
# Server-side local readiness/effect smoke helper (also copied into the image)
# Uses the local default tokens unless --source-token/--owner-token (or
# OPERATOR_SOURCE_TOKEN/OPERATOR_OWNER_TOKEN) are supplied.
python3 scripts/contract_smoke.py --base-url http://127.0.0.1:8000
```

The container and local profiles default to the scripted model and synthetic adapters so all regressions work offline; credentialed self-hosted Langfuse, Sim Hours/Forge sandbox and approved-model runs remain opt-in.

## Run against Sim Hours

The Operator contract v1 front door is an MCP server over streamable HTTP mounted at `/mcp` by `operator-agent serve`. It exposes exactly five tools: `describe`, `start_session`, `deliver`, `status`, `stop`. The public HTTP routes `/health` and `/ready` (used by the Docker healthcheck without credentials) stay available; `/local/*` routes are disabled outside the local profile. The world is an MCP server at `world.mcp_url` (learned at `start_session`), not the legacy REST `adapters/simhours.py` paths.

Environment variables for a `simhours-*` profile:

```bash
# Required by the existing non-local profile configuration
export SIMHOURS_BASE_URL="https://sandbox.example"   # legacy REST config; world calls use world.mcp_url from start_session
export SIMHOURS_API_KEY="..."
export OPERATOR_MODEL_BASE_URL="https://model.example/v1"
export OPERATOR_MODEL_API_KEY="..."
export OPERATOR_MODEL_NAME="approved-model-v1"
# Required random non-default tokens (the server refuses to start with defaults outside local)
export OPERATOR_SOURCE_TOKEN="..."
export OPERATOR_OWNER_TOKEN="..."                    # used by stop and owner commands
export OPERATOR_STAKEHOLDER_TOKEN="..."
# Required for the signed /mcp endpoint (Standard Webhooks, HS256 with whsec_...)
export OPERATOR_WEBHOOK_SECRET="whsec_..."
# Optional
export OPERATOR_WORLD_MCP="1"                        # default: enabled for non-local profiles
export OPERATOR_DELIVER_TIMEOUT_SECONDS="60"         # clamped to 0.1..120; returns accepted + background worker on timeout
export SIMHOURS_WORLD_TOOLS_JSON='{"mail_send":"real_world_tool_name"}'  # logical key -> real tool name
# OPERATOR_ALLOW_UNSIGNED=1 is only for local testing without signatures
```

Run the service with a public HTTPS URL:

```bash
uv run operator-agent serve --profile simhours-practice \
  --host 0.0.0.0 --port 8000 \
  --database artifacts/simhours/operator.sqlite \
  --artifact-dir artifacts/simhours
```

Registration steps for the owner:

1. Expose the service on a public HTTPS URL, e.g. `https://<operator-host>/mcp`. The path must be `/mcp`; keep the host reachable from Sim Hours.
2. Set `OPERATOR_WEBHOOK_SECRET` to the `whsec_...` secret issued for the endpoint. A non-local profile refuses to start without it unless `OPERATOR_ALLOW_UNSIGNED=1` is set for local testing.
3. Register the URL and contract with Sim Hours (the guide does not publish the registration UI/API, so use the owner's Sim Hours console/process). Sim Hours must send Standard Webhooks headers on every MCP HTTP request: `webhook-id`, `webhook-timestamp`, and `webhook-signature` (HMAC-SHA256 over `<webhook-id>.<webhook-timestamp>.<body>`). Requests with an invalid signature or a timestamp more than 5 minutes off receive `401` before any processing; a completed `webhook-id` replays the cached response without acting again, and a concurrent duplicate gets `409` without acting.
4. Run a practice session. `start_session` writes the world's real tool names and input schemas to `<artifact_dir>/simhours/world-tools-<run_id>.json` (the operator token is never written there). Use that file to correct the map via `SIMHOURS_WORLD_TOOLS_JSON`, then run the graded session.
5. Ensure `OPERATOR_SOURCE_TOKEN`, `OPERATOR_OWNER_TOKEN` and `OPERATOR_STAKEHOLDER_TOKEN` are random non-default values (the same defaults as `local` are refused outside it); `OPERATOR_OWNER_TOKEN` must match the owner credential accepted by the existing owner-command path, and `approval.decided` and `owner.changed` use that path.

Unverified assumptions (verify from the practice run; every default is labelled UNVERIFIED in `src/operator_agent/simhours_mcp/world_mapping.py`):

- The world tool names and input argument shapes in `WORLD_TOOL_DEFAULTS` (`send_mail`, `get_sent_mail`, `book_call`, `get_booking`, `list_available_slots`, `update_pipeline`, `get_pipeline_update`, `notify_owner`, `get_owner_notification`, `ask_stakeholder`, `get_stakeholder_question`, `submit_order`, `get_order`, `list_prospects`) are guesses. Override logical keys with `SIMHOURS_WORLD_TOOLS_JSON` once the real `tools/list` is captured. A needed tool absent from `tools/list` raises `AdapterUnavailable`/`AdapterRejected` and is recorded in traces; it never silently succeeds.
- World MCP transport assumptions: streamable HTTP JSON-RPC `initialize`, `tools/list`, `tools/call`; `Authorization: Bearer <operator_token>`; `Accept: application/json, text/event-stream`; JSON or SSE responses; optional `Mcp-Session-Id`; protocol version negotiation starting at `2026-07-28`. The undocumented relay transport is not implemented.
- World tool response payloads are unknown: parsers accept common aliases (`provider_ref`/`id`/`ref`, `found`/`not_found`, `structuredContent` or JSON text content). A malformed or lost response after a mutating call is treated as ambiguous and reconciled by lookup; without a lookup tool, ambiguous writes stay held.
- `deliver` payload field names for `mail.received`, `approval.decided`, `owner.changed`, `call.updated`, and `delivery.updated` are unknown. Parsing is tolerant (nested or flat keys), every raw payload is stored in `simhours_delivered_events.payload`, and missing required fields return `deferred`/`ignored` with a summary instead of fabricating values.
- Prospect discovery assumes a read tool mapped to logical key `prospects_list` (default `list_prospects`) returning `prospects`/`items`/`results`/`teams`/`leads`/`data`. If no such tool appears in `tools/list`, the trace records `prospect_discovery_unavailable` with `reason: no_read_tool_identified` and no prospects are fabricated.
- `deliver` returns `accepted` when work exceeds `OPERATOR_DELIVER_TIMEOUT_SECONDS` (default 60 s, max 120 s) and continues in one background worker; in that window `status` reports `working`. Unfinished deliveries are stored in SQLite and recovered on the next delivery or scheduler startup from the stored event payload, so a process restart does not lose them; duplicate event delivery remains idempotent and never acts twice.
- Sim Hours is assumed to send a unique `webhook-id` per MCP HTTP request; reusing one `webhook-id` returns the cached response (or `409` while in flight) rather than processing the new body. A pending webhook claim left by a crash becomes reclaimable after the 300 s stale timeout so a retry can finish instead of getting `409` forever.

## Model failures and safety limits (Phases 8–9)

- **Model failures (Phase 8):** `ModelProviderError` carries `error_class` (`transient`, `provider_blocked`, `permanent`), `status_code` and `retry_after`. Transient failures (transport/timeout, 408, 429, 5xx or an unreadable response) retry up to twice inside the call (1 s then 3 s, or `Retry-After` when 10 s or less) within `OPERATOR_MODEL_TIMEOUT_SECONDS` (45 s default). Optional `OPERATOR_MODEL_FALLBACK_NAME`, `OPERATOR_MODEL_FALLBACK_BASE_URL` and `OPERATOR_MODEL_FALLBACK_API_KEY` configure a one-shot backup model (URL/key default to the primary) with `reasoning_content` stripped from history. Failed work charges used tokens, ends the run, releases the lease and defers on real wall time (1, 5, 15 then 60 minutes; `provider_blocked` every 15 minutes; `permanent` dead-letters immediately). The heartbeat requeues deferred work once its retry time has passed, `run_until_idle` continues past failures (stopping after three in a row or on `provider_blocked`), and retried work keeps its cause-based operation key so no duplicate action is created. In `serve`, the internal scheduler (`worker/scheduler.py`) runs startup recovery and the heartbeat on a timer (default every 30 s via `OPERATOR_HEARTBEAT_INTERVAL_SECONDS`, at most 5 work steps per cycle via `OPERATOR_SCHEDULER_MAX_STEPS`), and a Sim Hours `tick` also runs the heartbeat; in Sim Hours profiles the scheduler skips cycles without an open session, it skips while stopped, and it never advances the market clock. Evidence: `tests/phase8/test_model_failures.py`, `tests/phase10/test_review_p2_07_scheduler.py`.
- **Model pricing and spend limits:** Optional `OPERATOR_MODEL_INPUT_USD_PER_1K` and `OPERATOR_MODEL_OUTPUT_USD_PER_1K` set the per-1K-token prices used for both recorded model cost and spend reservations (defaults: the scripted-model constants; the backup model shares them). Optional `OPERATOR_SPEND_TOTAL_USD`, `OPERATOR_SPEND_DAILY_USD` and `OPERATOR_SPEND_AGENT_DAILY_USD` override the owner total, owner daily, and owner/agent per-agent daily limits; unset (or empty) keeps the registry values and values must be positive numbers. Models whose name starts with `claude` omit `temperature`, `top_p` and `response_format` from requests for the Anthropic OpenAI-compatible endpoint.
- **Prompt injection (Phase 9):** inbound prospect text is scanned before any model call with deterministic named patterns in `src/operator_agent/core/injection.py`; traces store pattern names and flagged raw text is replaced by the marker `[untrusted_instruction_text_withheld]` in trace content, and flagged context is labelled untrusted. A flagged message routes outbound message, quote, booking, pilot-order and status-update proposals to owner approval, and its injection flags carry across the thread. The detector is heuristic; owner approval and claim gates remain authoritative. Evidence: `tests/phase9/test_safety_limits.py`.
- **Weekly follow-up limit (Phase 9):** owner rule R11 params cap follow-ups at two per contact in any rolling seven-day window and three over fourteen days; runtime settings may only tighten those caps. The heartbeat defers the next follow-up until the window opens and the release check holds a late eligible follow-up as `weekly_follow_up_limit`; replies and status updates are unaffected. Evidence: `tests/phase9/test_safety_limits.py`, `tests/phase10/test_review_p2_03_follow_up_caps.py` and the `weekly-follow-up-limit` eval case.

## Four-week evaluation and release evidence (Phase 5)

The repository includes a deterministic 36-team synthetic market (`market/teams.json`), the four-week simulation/evidence commands, and generated release documents.

```bash
# Four-week simulation: 36 teams, five required prospect behaviors, approvals/refusals,
# mid-run Forge V1→V2 price change + rule/plan/owner-edit change, forecasts and weekly reports.
uv run operator-agent simulate --output-root . \
  --database artifacts/phase5/operator.sqlite \
  --artifact-dir artifacts/phase5 --reset

# Repeated evals: both versions × 14 required cases × three trials, pass^3,
# direct-vs-lead routing metrics and a scripted-model single-agent baseline
uv run operator-agent run-evals --output evals/eval-results.json \
  --database artifacts/phase5/eval-trials.sqlite

# Register and activate the evaluated candidate through the existing owner command ledger
uv run operator-agent activate-evaluated-candidate \
  --database artifacts/phase5/operator.sqlite \
  --results evals/eval-results.json \
  --candidate-id operator-v1.2.0 --version v1.2.0 --activate

# Reconcile exported evidence to SQLite and regenerate registry-derived docs/release docs
uv run operator-agent verify-evidence --root . --database artifacts/phase5/operator.sqlite
uv run operator-agent generate-docs --database artifacts/phase5/operator.sqlite --output-dir .
uv run operator-agent release-docs --root . --database artifacts/phase5/operator.sqlite
```

Generated evidence paths:

- `market/teams.json` — 36 synthetic teams with roles, needs, budgets, objections, conditional facts and scripted behavior metadata.
- `memory/week-01.json` … `memory/week-04.json` — active scoped memory snapshots.
- `traces/` — per-step `traces.jsonl`, `receipts.jsonl`, `claims.json`, `approvals.json`, `end-states.json`, `forecasts.json`, `plans.json`, `weekly-reports.json`, `costs.json`, `runtime-summary.json`, `verification.json`, `simulation-summary.json`.
- `evals/eval-results.json` — 14 required eval cases (including the four submitted scenarios: dead-letter outreach, missed opt-out, gate bypass and stale price from cache, plus discount/injection, weekly follow-up limit, model failure and rejected-quote cases) on both versions with three trials, pass^3, routing comparison, single-agent baseline comparison (scripted model only) and before-baseline disclosure (real earlier commit where recorded, otherwise labelled injected fixture).
- `OFFER.md`, `RULES.md` — active registry projections (Forge V2 at 700 credits and owner rule updates after the mid-run change).
- `ARCHITECTURE.md`, `CONTEXT.md`, `FAILURES.md`, `RESULTS.md`, `AUTONOMY.md`, `CLAIMS.md` — final release documents generated from the raw records above.

`verify-evidence` reconciles goal counts and model spend to SQLite, checks all outbound capability messages cite claims and are receipt-backed, checks four memory snapshots and forecast/plan/report presence, and verifies eval pass^3 evidence. The four-week results and evals use the deterministic scripted model and a synthetic market; no real-model sales run was done. Real Claude Sonnet 5.6 was only smoke-tested on fake services at commit `5a70df4` (5/5 scenarios), after the review fixes, and is disclosed in `CLAIMS.md`. External credentialed Sim Hours/Forge/model verification and self-hosted Langfuse collection remain disclosed gaps in `FAILURES.md` and `CLAIMS.md`.

## Smoke check

```bash
curl -s http://127.0.0.1:8000/health
# {"status":"ok","profile":"local"}
curl -s http://127.0.0.1:8000/ready
# {"status":"ready","schema_version":4}
```

Post a synthetic new-prospect event (local profile, source token):

```bash
curl -s -X POST http://127.0.0.1:8000/local/events \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer local-market-token' \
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

With `auto_process` enabled (the `local` default), the response includes `status`, `event_id`, `work_item_id`, `result` and `processing`; the synthetic runtime researches the prospect and sends one first-contact email through the synthetic mail adapter. Inspect the recorded action (owner token):

```bash
curl -s 'http://127.0.0.1:8000/local/actions?status=sent' \
  -H 'Authorization: Bearer owner-token-ada'
```

Every `/local/*` route requires a token and is local-profile only; tokens are compared in constant time, and the server never adds the source token on the caller's behalf. In `local`: `POST /local/events` requires `Authorization: Bearer local-market-token` (source token); `POST /local/owner/commands` requires the owner (or scoped stakeholder) token, e.g. `Authorization: Bearer owner-token-ada`; `GET /local/approvals?status=` and `GET /local/actions?status=&prospect_id=` require the owner token. Missing or wrong credentials return `401` (a valid non-owner credential on owner-only reads returns `403`). In non-local profiles `/local/*` returns `404`, and the service refuses to start with default or empty tokens. Invalid events or commands are rejected with `422` before any model call or write; rejected commands return `409`.
