# OTAS (personal fork)

Observability for agentic HTTP/tool calls: sessions, event ingest, latency percentiles, token usage, and multi-agent execution lineage.

This is a **personal fork** of the USC team project at [Anirudh-RV/otas](https://github.com/Anirudh-RV/otas). The class project is Django + PostgreSQL + Redis + React. This fork adds:

- **OpenTelemetry** — W3C `traceparent` on session create and event ingest; `trace_id` / `span_id` stored on each `backend_event`; optional export to Jaeger
- **Canonical events** — versioned `otas.event/v2` envelopes with stable client event IDs, parent/handoff lineage, and privacy-aware capture
- **MCP adapter** — JSON Schema tools over session create, ingest, session query, and run query
- **CLI adapters** — Cursor, Claude Code, Codex, and generic stdin/JSON hooks, with local spooling and retries
- **Multi-agent lineage** — `AgentRun`, parent sessions, handoffs, attempts, run summaries, and swimlane timelines
- **Token analytics** — per-agent input/output/reasoning totals with an explicit reported-versus-estimated split

Do not list Kafka, FastAPI, or TimescaleDB. They are not in this repo. The ingest path is Django APIs, Redis/Celery buffering, and PostgreSQL.

![OTAS architecture](docs/assets/architecture.svg)

## Resume-safe bullets

These match the current code and the isolated load test in [benchmark/results/latest.json](benchmark/results/latest.json):

- Built a Django/PostgreSQL agent-observability platform that ingests prompts, tool calls, latency, and outcomes, then correlates them into multi-agent execution lineage (runs, parent sessions, handoffs, and attempts). Load-tested with 10 agents completing 800 task sessions (1,620 unique events persisted through Redis/Celery) on an isolated Docker stack.
- Designed tool integrations around versioned canonical JSON envelopes and Pydantic-generated MCP schemas, preserving input validation, stable event IDs, and per-call W3C trace context.
- Designed a scale-out telemetry path where Redis/Celery buffers agent events, PostgreSQL stores durable events and latency/failure/token-trend analytics, and OpenTelemetry links model and tool calls with trace IDs.

That load test is **not** production daily traffic. Do not write “800+ daily tasks” or “FastAPI/Kafka/TimescaleDB.”

## Architecture

- **UASAM** (`localhost:8000`) — users, projects, agents, hashed keys, session JWTs, runs, and handoffs
- **Brain** (`localhost:8002`) — validates event ingest and serves analytics, run events, summaries, and critical path
- **Redis + Celery** — queue accepted events, retry transient database failures, and persist them asynchronously to Postgres
- **Frontend** (`otas-frontend`) — dashboard, session logs, run swimlanes, analytics
- **Jaeger** (`localhost:16686`) — trace UI when Brain compose is running
- **CLI hooks** (`otas_cli`) — automatically capture Cursor, Claude Code, Codex, and generic agent activity
- **MCP** (`mcp-server/otas_mcp.py`) — optional session/run queries and ingestion for clients without hooks

## Run locally

Copy env files (gitignores `env/`):

```bash
mkdir -p backend/uasam/env backend/brain/env
cp backend/uasam/env-local.env.example backend/uasam/env/env-local.env
cp backend/brain/env-local.env.example backend/brain/env/env-local.env
```

```bash
docker compose -f backend/uasam/docker-compose/docker-compose-local.yml up --build
docker compose -f backend/brain/docker-compose/docker-compose-local.yml up --build
cd frontend/otas-frontend && npm install && npm run dev
```

The Brain compose also exposes a unified integration gateway at
`http://localhost:8080`: `/api/agent/*` routes to UASAM and `/api/v1/*` routes
to Brain. The public/demo compose exposes the same routes on its single origin.

The Brain API normally returns `202 event_queued`; its Celery worker persists
the event. If Redis is unavailable, Brain falls back to a synchronous Postgres
write and returns `201 event_captured`.

Create a user in Django admin at `http://localhost:8000/admin/` (do not commit credentials).

Jaeger UI: [http://localhost:16686](http://localhost:16686)

## Create and connect an agent

1. Open the frontend URL printed by Vite (normally
   `http://localhost:5173`), then sign in.
2. Create or select a project.
3. In the project dashboard, choose **Create Agent**.
4. Enter an agent name, optional description, and provider, then create it.
5. Copy the generated `agent_...` key or download the generated manifest.
   OTAS stores only a hash of the key, so save it when it is shown.

Connect the current repository to that agent:

```bash
python3 -m pip install -e .
otas connect --platform auto --url http://localhost:8080
```

Paste the generated agent key at the hidden prompt. OTAS detects installed
supported CLIs and installs project hooks for Cursor Agent CLI, Claude Code,
and OpenAI Codex CLI. Restart or reload those CLIs, then confirm the connection
and send a test event:

```bash
otas doctor --platform auto --send-test
```

When using the demo compose stack, replace `http://localhost:8080` with
`http://localhost` or the public OTAS domain. Agent keys expire after 30 days.
If a key is lost or expired, generate a replacement from **Agent Details**;
issuing a replacement revokes the previous active key.

## Live demo (multiple hosts)

The same stack can run on Oracle Always Free, a Hetzner VPS, and optionally a Cloudflare Pages/Vercel frontend. Step-by-step: [deploy/README.md](deploy/README.md).

```bash
cd deploy
cp demo.env.example demo.env
docker compose --env-file demo.env -f docker-compose.demo.yml up --build -d
```

Then expose port 80 with a Cloudflare Tunnel (or a domain) so recruiters get an `https://` URL.

## MCP

MCP is optional. Lifecycle hooks are the automatic telemetry path; MCP is
useful when an agent needs to query OTAS or a client cannot install hooks.

```bash
pip install -r mcp-server/requirements.txt
export OTAS_AGENT_KEY=agent_...   # from the OTAS dashboard
```

Project config is in `.cursor/mcp.json`. Tools validate inputs with Pydantic
(JSON Schema) and attach `traceparent` when you pass it through from
`create_agent_session`. Available tools: `create_agent_session`,
`create_run_session`, `log_agent_event`, `list_agent_sessions`,
`get_session_events`, `get_run_events`, `get_run_summary`,
`get_run_critical_path`. MCP observes and queries; it does not schedule agents.

## Agent CLI hooks

Install the local CLI, then connect this repository using an agent key created
in the OTAS dashboard:

```bash
python3 -m pip install -e .
otas connect --platform auto --url http://localhost:8080
```

The key is entered through a hidden prompt so it does not land in shell
history. The command validates the key, stores the connection in
`~/.config/otas/config.json` with private permissions, and sends a test event.
It merges OTAS entries without replacing unrelated hooks:

- Cursor Agent CLI: `.cursor/hooks.json`
- Claude Code: `.claude/settings.json`
- OpenAI Codex CLI: `.codex/hooks.json`

The agent key already maps to its agent and project, so `OTAS_PROJECT_ID` is no
longer required. Run diagnostics at any time:

```bash
otas doctor --platform auto
otas doctor --platform all --send-test
```

Hooks enqueue sanitized events under `~/.cache/otas/hooks/spool` and return
immediately. A detached worker uploads events in order with bounded
exponential retries. Client-generated event IDs make retransmission
idempotent. All three adapters normalize session, prompt, response, tool, and
session-end events into the same OTAS schema while retaining the source
platform in event metadata.

New connections default to metadata-only capture. Choose another policy when
connecting:

```bash
otas connect --platform all --url http://localhost:8080 --capture tools
otas connect --platform all --url http://localhost:8080 --capture full
```

- `metadata` records timing, outcomes, event types, and model/tool metadata.
- `tools` additionally records redacted tool calls, outputs, and file diffs.
- `full` additionally records redacted prompts, visible reasoning, and responses.

Captured content is truncated to 20,000 characters per request or response by
default. Set `OTAS_MAX_CONTENT_CHARS` to adjust the limit.

Lifecycle hooks do not expose consistent billing-grade token totals across
platforms. OTAS therefore displays clearly marked estimates based on redacted
character counts; these estimates must not be treated as billing data.
Cursor's `afterAgentThought` contains only reasoning text emitted by Cursor,
not undocumented private model reasoning.

Use an explicit platform when needed:

```bash
otas connect --platform cursor
otas connect --platform claude
otas connect --platform codex
```

Claude Code and Codex require the project to be trusted before project hooks
run. Use `/hooks` in either CLI to inspect and approve the installed hooks.
For another CLI that can invoke a command with lifecycle JSON on stdin, use
`otas connect --platform generic`, then pipe canonical events to:

```bash
otas hook --client generic
```

For scripts and CI, `otas emit` accepts canonical JSON on stdin or explicit
flags such as `--type`, `--source`, and `--session-id`.

ChatGPT on the web cannot execute local project hooks; use the OTAS API or a
remotely hosted MCP endpoint for that environment.

For legacy/manual setup, copy `.cursor/hooks/otas.env.example` to
`.cursor/hooks/otas.env`, add the key, and run `chmod 600` on it. Split local
URLs (`http://localhost:8000` and `http://localhost:8002`) remain supported,
but the unified gateway is preferred.

The legacy `otas cursor connect` and `otas cursor doctor` commands remain
available for Cursor-only installations.

## Multi-agent lineage

OTAS observes collaborating agents; it does not orchestrate them.

- A **run** is one user task across every participating agent.
- A **session** is one role invocation. Retries create a new session with an
  incremented `attempt`.
- **Handoffs** pair work sent by one agent with work accepted by another.
- Events carry `run_id`, optional `parent_event_id` / `handoff_id`, and a
  shared W3C trace.

The dashboard **Runs** page lists project runs and opens a time-aligned
swimlane with handoff markers, attempt badges, failed/rejected events, and
critical-path emphasis.

The [Patch Crew demo](examples/multiagent_demo/USAGE.md) is a deterministic
coordinator → researcher → coder → reviewer workflow. The first review rejects
a missing test; the second attempt succeeds.

```bash
python -m examples.multiagent_demo.run_demo --output /tmp/patch-crew-events.json
```

## Token analytics

Analytics includes per-agent input, output, reasoning, and total tokens, plus
coverage of events that actually carried usage. Provider-reported totals are
shown separately from CLI estimates. Estimates are derived from redacted
character counts and must not be treated as billing data.

## Load test

A reproducible API-backed benchmark provisions 10 agents, completes 80 task
sessions each (800 total), emits canonical events through Django ingest, and
waits for Redis/Celery to persist them in PostgreSQL:

```bash
python -m benchmark.run --mode mock   # contract test only
python -m benchmark.run --mode live   # isolated stack; see benchmark/USAGE.md
```

Measured isolated-stack result ([benchmark/results/latest.json](benchmark/results/latest.json)):

- Mode: live API load test, not production traffic
- Host: Darwin arm64, 10 logical CPUs
- 10 participating agents, 800 completed task sessions
- 1,620 unique events persisted; 40 duplicate submissions were idempotent
- 343s end-to-end; 4.7 unique events/s
- Event acceptance p50/p95/p99: 92ms / 149ms / 267ms
- Ingestion lag p50/p95/p99: 95ms / 156ms / 273ms
- Lineage acyclic; metadata-only capture; no payload content in the artifact

## Original team

MIT License, Copyright (c) 2026 Anirudh RV and collaborators. This fork keeps that notice.
