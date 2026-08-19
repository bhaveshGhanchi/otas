"""OTAS MCP server for observational event creation and read-only queries."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Literal, Optional
from uuid import UUID, uuid4

import httpx
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

OTAS_URL = os.getenv(
    "OTAS_URL",
    os.getenv("OTAS_BASE_URL", "http://localhost"),
).rstrip("/")
UASAM_URL = os.getenv("OTAS_UASAM_URL", OTAS_URL).rstrip("/")
BRAIN_URL = os.getenv("OTAS_BRAIN_URL", OTAS_URL).rstrip("/")
AGENT_KEY = os.getenv("OTAS_AGENT_KEY", "")

mcp = FastMCP(
    "otas",
    instructions=(
        "Observe and query OTAS data. This server never schedules agents, creates "
        "runs, or accepts handoffs. Hooks should handle automatic event ingestion; "
        "session and event tools are only for clients that cannot install hooks."
    ),
)


class SessionMeta(BaseModel):
    task: Optional[str] = Field(default=None, description="Human-readable task name")
    extra: dict[str, Any] = Field(default_factory=dict)


class TokenUsage(BaseModel):
    source: Literal["reported", "estimated"]
    input_tokens: Optional[float] = Field(default=None, ge=0)
    output_tokens: Optional[float] = Field(default=None, ge=0)
    reasoning_tokens: Optional[float] = Field(default=None, ge=0)
    total_tokens: Optional[float] = Field(default=None, ge=0)


class AgentEvent(BaseModel):
    event_id: Optional[UUID] = Field(
        default=None,
        description="Stable client UUID used to deduplicate retries",
    )
    event_type: str = Field(default="agent.event", description="Canonical event type")
    source: str = Field(default="mcp", description="Observed client or integration")
    session_id: Optional[str] = Field(
        default=None,
        description="OTAS agent_session_id; omit to use the session token claim",
    )
    run_id: Optional[str] = None
    parent_event_id: Optional[UUID] = None
    handoff_id: Optional[str] = None
    attempt: int = Field(default=1, ge=1)
    sequence: Optional[int] = Field(default=None, ge=1)
    occurred_at: Optional[str] = None
    outcome: str = Field(default="success")
    path: str = Field(description="URL path or tool name the agent called")
    method: str = Field(default="POST", description="HTTP method")
    status_code: int = Field(description="HTTP status from the upstream call")
    latency_ms: float = Field(description="Round-trip latency in milliseconds")
    request_body: Optional[str] = None
    response_body: Optional[str] = None
    error: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    token_usage: Optional[TokenUsage] = None


def _require_agent_key() -> str:
    if not AGENT_KEY:
        raise ValueError("Set OTAS_AGENT_KEY to a hashed-agent key from the OTAS dashboard")
    return AGENT_KEY


def _agent_project_id() -> Optional[str]:
    """Resolve project scope from the key for compatibility with older Brain APIs."""
    with httpx.Client(timeout=10.0) as client:
        response = client.post(
            f"{UASAM_URL}/api/agent/v1/auth/verify/",
            headers={"X-OTAS-AGENT-KEY": _require_agent_key()},
            json={},
        )
        response.raise_for_status()
        data = response.json().get("response", {})
        return data.get("project_id")


@mcp.tool()
def create_agent_session(meta: Optional[SessionMeta] = None) -> dict[str, Any]:
    """Open an unlinked OTAS observation session and return its JWT."""

    return create_run_session(meta=meta)


@mcp.tool()
def create_run_session(
    meta: Optional[SessionMeta] = None,
    agent_run_id: Optional[str] = None,
    parent_session_id: Optional[str] = None,
    handoff_id: Optional[str] = None,
    attempt: int = 1,
    role: Optional[Literal["root", "delegate", "worker"]] = None,
    idempotency_key: Optional[str] = None,
) -> dict[str, Any]:
    """Open an observation session, optionally linked to an existing run or handoff."""

    payload = {"meta": (meta.model_dump(exclude_none=True) if meta else {})}
    for key, value in (
        ("agent_run_id", agent_run_id),
        ("parent_session_id", parent_session_id),
        ("handoff_id", handoff_id),
        ("attempt", attempt if agent_run_id else None),
        ("role", role),
        ("idempotency_key", idempotency_key),
    ):
        if value is not None:
            payload[key] = value
    with httpx.Client(timeout=10.0) as client:
        response = client.post(
            f"{UASAM_URL}/api/agent/v1/session/create/",
            headers={
                "X-OTAS-AGENT-KEY": _require_agent_key(),
                "Content-Type": "application/json",
            },
            json=payload,
        )
        response.raise_for_status()
        return response.json()


@mcp.tool()
def log_agent_event(
    session_token: str,
    event: AgentEvent,
    traceparent: Optional[str] = None,
) -> dict[str, Any]:
    """Record one observed model/tool/HTTP event; never orchestrates agent work."""

    body = event.model_dump(exclude_none=True, mode="json")
    token_usage = body.pop("token_usage", None)
    metadata = dict(event.metadata)
    metadata.pop("token_usage", None)
    if event.run_id:
        event_id = str(event.event_id or uuid4())
        occurred_at = event.occurred_at or datetime.now(timezone.utc).isoformat()
        body = {
            "schema": "otas.event/v2",
            "id": event_id,
            "event_id": event_id,
            "run_id": event.run_id,
            "parent_event_id": (
                str(event.parent_event_id) if event.parent_event_id else ""
            ),
            "handoff_id": event.handoff_id or "",
            "attempt": event.attempt,
            "occurred_at": occurred_at,
            "timestamp": occurred_at,
            "type": event.event_type,
            "source": event.source,
            "session_id": event.session_id or "",
            "outcome": event.outcome,
            "duration_ms": event.latency_ms,
            "content": {
                "request": event.request_body or "",
                "response": event.response_body or "",
            },
            "error": event.error or "",
            "attributes": {
                "path": event.path,
                "method": event.method,
                "status_code": event.status_code,
                **metadata,
            },
        }
        if event.sequence is not None:
            body["sequence"] = event.sequence
        if token_usage is not None:
            body["attributes"]["token_usage"] = token_usage
        endpoint = "/api/v2/events/"
    else:
        endpoint = "/api/v1/backend/log/agent/"
        body["metadata"] = metadata
        body["custom_properties"] = dict(metadata)
        if token_usage is not None:
            body["custom_properties"]["token_usage"] = token_usage
        project_id = _agent_project_id()
        if project_id:
            body["project_id"] = project_id
    headers = {
        "X-OTAS-AGENT-KEY": _require_agent_key(),
        "X-OTAS-AGENT-SESSION-TOKEN": session_token,
        "Content-Type": "application/json",
    }
    if traceparent:
        headers["traceparent"] = traceparent
    with httpx.Client(timeout=10.0) as client:
        response = client.post(
            f"{BRAIN_URL}{endpoint}",
            headers=headers,
            json=body,
        )
        response.raise_for_status()
        return response.json()


@mcp.tool()
def list_agent_sessions(user_token: str, project_id: str, agent_id: str) -> dict[str, Any]:
    """List sessions for an agent (dashboard user JWT)."""
    with httpx.Client(timeout=10.0) as client:
        response = client.get(
            f"{UASAM_URL}/api/agent/v1/sessions/list/",
            params={"agent_id": agent_id},
            headers={
                "X-OTAS-USER-TOKEN": user_token,
                "X-OTAS-PROJECT-ID": project_id,
            },
        )
        response.raise_for_status()
        return response.json()


@mcp.tool()
def get_session_events(
    user_token: str,
    project_id: str,
    agent_id: str,
    session_id: str,
    limit: int = 200,
) -> dict[str, Any]:
    """Fetch ordered HTTP/tool events for one session, including trace_id and span_id."""
    with httpx.Client(timeout=10.0) as client:
        response = client.get(
            f"{BRAIN_URL}/api/v1/agent/session/events/",
            params={"session_id": session_id, "limit": str(limit)},
            headers={
                "X-OTAS-USER-TOKEN": user_token,
                "X-OTAS-PROJECT-ID": project_id,
                "X-OTAS-AGENT-ID": agent_id,
            },
        )
        response.raise_for_status()
        return response.json()


def _get_run_view(
    endpoint: str,
    *,
    user_token: str,
    project_id: str,
    agent_id: str,
    run_id: str,
    limit: Optional[int] = None,
) -> dict[str, Any]:
    params: dict[str, str] = {"run_id": run_id}
    if limit is not None:
        params["limit"] = str(limit)
    with httpx.Client(timeout=10.0) as client:
        response = client.get(
            f"{BRAIN_URL}{endpoint}",
            params=params,
            headers={
                "X-OTAS-USER-TOKEN": user_token,
                "X-OTAS-PROJECT-ID": project_id,
                "X-OTAS-AGENT-ID": agent_id,
            },
        )
        response.raise_for_status()
        return response.json()


@mcp.tool()
def get_run_events(
    user_token: str,
    project_id: str,
    agent_id: str,
    run_id: str,
    limit: int = 1000,
) -> dict[str, Any]:
    """Fetch ordered canonical events for an existing run."""

    return _get_run_view(
        "/api/v1/agent/run/events/",
        user_token=user_token,
        project_id=project_id,
        agent_id=agent_id,
        run_id=run_id,
        limit=limit,
    )


@mcp.tool()
def get_run_summary(
    user_token: str,
    project_id: str,
    agent_id: str,
    run_id: str,
) -> dict[str, Any]:
    """Fetch the aggregate outcome and retry summary for an existing run."""

    return _get_run_view(
        "/api/v1/agent/run/summary/",
        user_token=user_token,
        project_id=project_id,
        agent_id=agent_id,
        run_id=run_id,
    )


@mcp.tool()
def get_run_critical_path(
    user_token: str,
    project_id: str,
    agent_id: str,
    run_id: str,
) -> dict[str, Any]:
    """Fetch the computed critical path for an existing run."""

    return _get_run_view(
        "/api/v1/agent/run/critical-path/",
        user_token=user_token,
        project_id=project_id,
        agent_id=agent_id,
        run_id=run_id,
    )


if __name__ == "__main__":
    mcp.run()
