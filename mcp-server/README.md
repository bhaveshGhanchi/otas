# OTAS MCP server

Optional JSON Schema tools over UASAM sessions, Brain event ingest, and session
queries. Cursor hooks handle automatic telemetry; MCP is primarily useful for
queries or clients that cannot install hooks.

```bash
pip install -r requirements.txt
export OTAS_URL=http://localhost:8080
export OTAS_AGENT_KEY=agent_...
python otas_mcp.py
```

For development without the unified gateway, set `OTAS_UASAM_URL` and
`OTAS_BRAIN_URL` separately. The authenticated agent key determines the agent
and project; `OTAS_PROJECT_ID` is not required for ingestion.

Tools: `create_agent_session`, `create_run_session`, `log_agent_event`,
`list_agent_sessions`, `get_session_events`, `get_run_events`,
`get_run_summary`, `get_run_critical_path`.
