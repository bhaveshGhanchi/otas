# Patch Crew deterministic demo

Run the dependency-free mock from the repository root:

```bash
python -m examples.multiagent_demo.run_demo \
  --output /tmp/patch-crew-events.json
```

The external orchestrator schedules coordinator, researcher, coder, and
reviewer roles. The first review deterministically rejects a patch without a
regression test; coder attempt two adds the test and review attempt two accepts.
All IDs, timestamps, lineage, attempts, and sequences are stable across runs.

The default is a mock and does not pretend to invoke a model provider. An
optional mixed-provider mode is available only for real provider CLIs whose
OTAS hooks are already installed:

```bash
python -m examples.multiagent_demo.run_demo \
  --provider-command 'researcher=claude -p Inspect the calculator regression' \
  --provider-command 'coder=codex exec Fix the calculator regression' \
  --provider-command 'reviewer=cursor-agent -p Review the patch'
```

Commands are launched without a shell and inherit `OTAS_RUN_ID`,
`OTAS_PARENT_EVENT_ID`, `OTAS_HANDOFF_ID`, `OTAS_ATTEMPT`, and
`OTAS_SEQUENCE`. Their genuine Cursor, Claude, or Codex hooks emit provider
telemetry; the deterministic scheduler remains the only component that assigns
work. Provider mode is intentionally excluded from deterministic tests.
