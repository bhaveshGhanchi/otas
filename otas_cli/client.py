"""Small dependency-free client for the OTAS integration APIs."""

from __future__ import annotations

import json
import uuid
from typing import Any
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class OTASError(RuntimeError):
    """Raised when an OTAS API call fails."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def request_json(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    request = Request(
        url,
        data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        try:
            error_body = json.loads(exc.read().decode("utf-8"))
            detail = (
                error_body.get("status_description")
                if isinstance(error_body, dict)
                else None
            )
        except Exception:
            detail = None
        suffix = f": {detail}" if detail else ""
        raise OTASError(
            f"OTAS returned HTTP {exc.code} for {url}{suffix}",
            status_code=exc.code,
        ) from exc
    except URLError as exc:
        raise OTASError(f"OTAS is unavailable at {url}") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise OTASError(f"OTAS returned an invalid response from {url}") from exc
    if not isinstance(data, dict):
        raise OTASError(f"OTAS returned an invalid response from {url}")
    return data


def get_json(
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    query = urlencode(
        {key: str(value) for key, value in params.items() if value is not None}
    )
    request = Request(
        f"{url}?{query}" if query else url,
        headers=headers,
        method="GET",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raise OTASError(
            f"OTAS returned HTTP {exc.code} for {url}",
            status_code=exc.code,
        ) from exc
    except URLError as exc:
        raise OTASError(f"OTAS is unavailable at {url}") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise OTASError(f"OTAS returned an invalid response from {url}") from exc
    if not isinstance(data, dict):
        raise OTASError(f"OTAS returned an invalid response from {url}")
    return data


def _agent_headers(
    config: dict[str, Any],
    *,
    session_token: str | None = None,
    traceparent: str | None = None,
) -> dict[str, str]:
    headers = {
        "X-OTAS-AGENT-KEY": config["agent_key"],
        "Content-Type": "application/json",
    }
    if session_token:
        headers["X-OTAS-AGENT-SESSION-TOKEN"] = session_token
    if traceparent:
        headers["traceparent"] = traceparent
    return headers


def _response(
    result: dict[str, Any],
    operation: str,
    *,
    require_jwt: bool = False,
) -> dict[str, Any]:
    if result.get("status", 1) != 1:
        raise OTASError(
            f"OTAS {operation} failed: "
            f"{result.get('status_description', 'unknown error')}"
        )
    response = result.get("response")
    value = response if isinstance(response, dict) else {}
    if require_jwt and not value.get("jwt_token"):
        raise OTASError("OTAS session response did not include a JWT")
    return value


def verify_agent(config: dict[str, Any]) -> dict[str, Any]:
    result = request_json(
        f"{config['uasam_url']}/api/agent/v1/auth/verify/",
        headers={
            "X-OTAS-AGENT-KEY": config["agent_key"],
            "Content-Type": "application/json",
        },
        payload={},
        timeout=config["timeout"],
    )
    if result.get("status") != 1:
        raise OTASError(
            f"OTAS authentication failed: {result.get('status_description', 'unknown error')}"
        )
    response = result.get("response")
    return response if isinstance(response, dict) else {}


def create_session(
    config: dict[str, Any],
    metadata: dict[str, Any],
    *,
    agent_run_id: str | None = None,
    parent_session_id: str | None = None,
    handoff_id: str | None = None,
    attempt: int | None = None,
    role: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"meta": metadata}
    for key, value in (
        ("agent_run_id", agent_run_id),
        ("parent_session_id", parent_session_id),
        ("handoff_id", handoff_id),
        ("attempt", attempt),
        ("role", role),
        ("idempotency_key", idempotency_key),
    ):
        if value is not None and value != "":
            payload[key] = value
    result = request_json(
        f"{config['uasam_url']}/api/agent/v1/session/create/",
        headers=_agent_headers(config),
        payload=payload,
        timeout=config["timeout"],
    )
    return _response(result, "session creation", require_jwt=True)


def complete_session(
    config: dict[str, Any],
    session_id: str,
    *,
    session_token: str | None = None,
    outcome: str = "success",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    status = {
        "success": "completed",
        "succeeded": "completed",
        "failure": "failed",
        "failed": "failed",
        "cancelled": "cancelled",
    }.get(outcome, outcome)
    result = request_json(
        f"{config['uasam_url']}/api/agent/v1/session/{session_id}/complete/",
        headers=_agent_headers(config, session_token=session_token),
        payload={"status": status, "meta": metadata or {}},
        timeout=config["timeout"],
    )
    return _response(result, "session completion")


def create_run(
    config: dict[str, Any],
    metadata: dict[str, Any] | None = None,
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"meta": metadata or {}}
    if idempotency_key:
        payload["idempotency_key"] = idempotency_key
    result = request_json(
        f"{config['uasam_url']}/api/agent/v1/run/create/",
        headers=_agent_headers(config),
        payload=payload,
        timeout=config["timeout"],
    )
    return _response(result, "run creation")


def complete_run(
    config: dict[str, Any],
    run_id: str,
    *,
    outcome: str = "success",
    summary: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    status = {
        "success": "succeeded",
        "completed": "succeeded",
        "failure": "failed",
        "cancelled": "cancelled",
    }.get(outcome, outcome)
    result = request_json(
        f"{config['uasam_url']}/api/agent/v1/run/{run_id}/complete/",
        headers=_agent_headers(config),
        payload={
            "status": status,
            "summary": summary or {},
            "meta": metadata or {},
        },
        timeout=config["timeout"],
    )
    return _response(result, "run completion")


def create_handoff(
    config: dict[str, Any],
    *,
    run_id: str,
    from_session_id: str,
    to_agent_id: str,
    reason: str = "",
    payload: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    traceparent: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "agent_run_id": run_id,
        "from_session_id": from_session_id,
        "to_agent_id": to_agent_id,
        "reason": reason,
        "payload": payload or {},
    }
    for key, value in (
        ("idempotency_key", idempotency_key),
        ("traceparent", traceparent),
    ):
        if value:
            body[key] = value
    result = request_json(
        f"{config['uasam_url']}/api/agent/v1/handoff/create/",
        headers=_agent_headers(config, traceparent=traceparent),
        payload=body,
        timeout=config["timeout"],
    )
    return _response(result, "handoff creation")


def accept_handoff(
    config: dict[str, Any],
    handoff_id: str,
    *,
    to_session_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if to_session_id:
        payload["to_session_id"] = to_session_id
    result = request_json(
        f"{config['uasam_url']}/api/agent/v1/handoff/{handoff_id}/accept/",
        headers=_agent_headers(config),
        payload=payload,
        timeout=config["timeout"],
    )
    return _response(result, "handoff acceptance")


def log_event(
    config: dict[str, Any],
    session_token: str,
    body: dict[str, Any],
    *,
    traceparent: str | None = None,
) -> dict[str, Any]:
    result = request_json(
        f"{config['brain_url']}/api/v1/backend/log/agent/",
        headers=_agent_headers(
            config,
            session_token=session_token,
            traceparent=traceparent,
        ),
        payload=body,
        timeout=config["timeout"],
    )
    if result.get("status") != 1:
        raise OTASError(
            f"OTAS event logging failed: {result.get('status_description', 'unknown error')}"
        )
    return result


def log_event_v2(
    config: dict[str, Any],
    session_token: str,
    event: dict[str, Any],
    *,
    traceparent: str | None = None,
) -> dict[str, Any]:
    """Submit one canonical otas.event/v2 event."""

    result = request_json(
        f"{config['brain_url']}/api/v2/events/",
        headers=_agent_headers(
            config,
            session_token=session_token,
            traceparent=traceparent,
        ),
        payload=event,
        timeout=config["timeout"],
    )
    _response(result, "v2 event logging")
    return result


def _run_query(
    config: dict[str, Any],
    endpoint: str,
    *,
    user_token: str,
    project_id: str,
    agent_id: str,
    run_id: str,
    limit: int | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"run_id": run_id}
    if limit is not None:
        params["limit"] = limit
    result = get_json(
        f"{config['brain_url']}{endpoint}",
        headers={
            "X-OTAS-USER-TOKEN": user_token,
            "X-OTAS-PROJECT-ID": project_id,
            "X-OTAS-AGENT-ID": agent_id,
        },
        params=params,
        timeout=config["timeout"],
    )
    if result.get("status", 1) != 1:
        raise OTASError(
            "OTAS run query failed: "
            f"{result.get('status_description', 'unknown error')}"
        )
    return result


def get_run_events(
    config: dict[str, Any],
    *,
    user_token: str,
    project_id: str,
    agent_id: str,
    run_id: str,
    limit: int = 1_000,
) -> dict[str, Any]:
    return _run_query(
        config,
        "/api/v1/agent/run/events/",
        user_token=user_token,
        project_id=project_id,
        agent_id=agent_id,
        run_id=run_id,
        limit=limit,
    )


def get_run_summary(
    config: dict[str, Any],
    *,
    user_token: str,
    project_id: str,
    agent_id: str,
    run_id: str,
) -> dict[str, Any]:
    return _run_query(
        config,
        "/api/v1/agent/run/summary/",
        user_token=user_token,
        project_id=project_id,
        agent_id=agent_id,
        run_id=run_id,
    )


def get_run_critical_path(
    config: dict[str, Any],
    *,
    user_token: str,
    project_id: str,
    agent_id: str,
    run_id: str,
) -> dict[str, Any]:
    return _run_query(
        config,
        "/api/v1/agent/run/critical-path/",
        user_token=user_token,
        project_id=project_id,
        agent_id=agent_id,
        run_id=run_id,
    )


def send_test_event(
    config: dict[str, Any],
    *,
    source: str = "otas-cli",
) -> dict[str, Any]:
    identity = verify_agent(config)
    session = create_session(
        config,
        {
            "source": f"{source}-setup",
            "task": f"Verify {source} integration",
        },
    )
    body = {
        "event_id": str(uuid.uuid4()),
        "path": f"{source}/setup",
        "method": "TEST",
        "status_code": 200,
        "latency_ms": 0,
        "metadata": {"source": source, "test": True},
    }
    # Old OTAS deployments required this body field even though it was derived
    # from the same key. Keep wire compatibility without asking users for it.
    if identity.get("project_id"):
        body["project_id"] = identity["project_id"]
    return log_event(
        config,
        session["jwt_token"],
        body,
        traceparent=session.get("traceparent"),
    )

