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
