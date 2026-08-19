# OTAS deterministic API benchmark

The default mock mode is a fast contract test. It exercises the public HTTP
shapes in memory and needs no credentials:

```bash
python -m benchmark.run --mode mock
```

It provisions 10 agents, creates and completes 80 task sessions for each agent,
and asserts exactly 800 completed task sessions. It also checks canonical-event
deduplication, positive per-run sequence numbers, eventual visibility, acyclic
parent lineage, metadata-only privacy, run summaries, and critical-path queries.
Mock results are not performance evidence.

Live mode uses public APIs only:

```bash
export OTAS_URL=https://otas.example
export OTAS_USER_TOKEN=...
export OTAS_PROJECT_ID=...
OTAS_BENCHMARK_ENVIRONMENT="isolated Docker stack on <hardware>" \
  python -m benchmark.run --mode live
```

The user must have project-admin privileges so the runner can provision 10
benchmark agents. To reuse credentials instead, set
`OTAS_BENCHMARK_AGENT_KEYS` to a JSON array (or comma-separated list) containing
at least 10 agent keys. The user token and project ID are still required for
run queries. Set `OTAS_BENCHMARK_EXECUTION_ID` to a unique stable label when a
live run must be replayable through the same idempotency keys; otherwise a
timestamped label is generated.

For an isolated stack with separate service ports, use:

```bash
export OTAS_UASAM_URL=http://127.0.0.1:18100
export OTAS_BRAIN_URL=http://127.0.0.1:18102
export OTAS_USER_TOKEN=...
export OTAS_PROJECT_ID=...
export OTAS_BENCHMARK_POLL_TIMEOUT=120
python -m benchmark.run --mode live
```

`OTAS_URL` is preferred for the normal single-origin Caddy deployment.
`OTAS_UASAM_URL` and `OTAS_BRAIN_URL` exist so a benchmark can target isolated
service ports without touching another running demo.

Both modes write `benchmark/results/latest.json` by default. The artifact
contains git, hardware, runtime, counts, throughput, p50/p95/p99 acceptance and
ingestion lag, retry/duplicate/failure totals, lineage, privacy, and
critical-path aggregates. Credentials and event payload content are never
written. The result is explicitly labeled as a load test, not production daily
traffic.
