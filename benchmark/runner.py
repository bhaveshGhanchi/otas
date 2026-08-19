"""API-only deterministic benchmark for run-aware OTAS ingestion."""

from __future__ import annotations

import json
import math
import os
import platform
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID, uuid5


AGENT_COUNT = 10
TASKS_PER_AGENT = 80
TOTAL_TASKS = AGENT_COUNT * TASKS_PER_AGENT
EVENTS_PER_RUN = 2 + (TASKS_PER_AGENT * 2)
NAMESPACE = UUID("a587db46-7c03-4a64-a58e-d3a4182ac5bf")
BASE_TIME = datetime(2026, 1, 1, tzinfo=timezone.utc)
SECRET_PATTERN = re.compile(r"agent_[A-Za-z0-9_-]{16,}")
SENSITIVE_ARTIFACT_KEY = re.compile(
    r"(?i)(authorization|cookie|credential|password|secret|token|"
    r"(?:api|agent)[_-]?key|content|request|response|prompt)"
)


class APIError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class LiveAPITransport:
    """Small stdlib HTTP transport; all benchmark operations use public APIs."""

    is_mock = False

    def __init__(
        self,
        uasam_url: str,
        brain_url: str | None = None,
        timeout: float = 20.0,
    ):
        self.uasam_url = uasam_url.rstrip("/")
        self.brain_url = (brain_url or uasam_url).rstrip("/")
        self.timeout = timeout

    def _base_url(self, path: str) -> str:
        if path.startswith(("/api/v1/", "/api/v2/")):
            return self.brain_url
        return self.uasam_url

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        query = urlencode(
            {
                key: str(value)
                for key, value in (params or {}).items()
                if value is not None
            }
        )
        url = f"{self._base_url(path)}{path}{f'?{query}' if query else ''}"
        payload = (
            json.dumps(body, separators=(",", ":")).encode("utf-8")
            if body is not None
            else None
        )
        request = Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json", **(headers or {})},
            method=method,
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                value = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            raise APIError(
                f"OTAS API returned HTTP {exc.code} for {path}",
                status_code=exc.code,
            ) from exc
        except URLError as exc:
            raise APIError(f"OTAS API unavailable for {path}") from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise APIError(f"OTAS API returned invalid JSON for {path}") from exc
        if not isinstance(value, dict):
            raise APIError(f"OTAS API returned a non-object for {path}")
        if value.get("status", 1) != 1:
            raise APIError(
                f"OTAS API rejected {path}: "
                f"{value.get('status_description', 'unknown error')}"
            )
        return value


class MockAPITransport:
    """In-memory HTTP-contract mock with dedupe and eventual visibility."""

    is_mock = True

    def __init__(self) -> None:
        self.agents: dict[str, dict[str, str]] = {}
        self.runs: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.events: dict[str, dict[str, Any]] = {}
        self.run_events: dict[str, list[str]] = {}
        self.query_counts: dict[str, int] = {}

    def _identifier(self, value: str) -> str:
        return str(uuid5(NAMESPACE, value))

    def _agent_for_key(self, headers: dict[str, str] | None) -> dict[str, str]:
        key = (headers or {}).get("X-OTAS-AGENT-KEY", "")
        agent = self.agents.get(key)
        if not agent:
            raise APIError("Mock agent authentication failed", status_code=401)
        return agent

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = body or {}
        if method == "POST" and path == "/api/agent/v1/create/":
            index = len(self.agents)
            agent_id = self._identifier(f"benchmark/agent/{index}")
            key = f"agent_benchmark_{index:02d}_private_value_123456789"
            self.agents[key] = {
                "id": agent_id,
                "name": str(payload.get("agent_name") or f"benchmark-{index:02d}"),
                "key": key,
            }
            return {
                "status": 1,
                "response": {
                    "agent": {"id": agent_id},
                    "agent_key": {"api_key": key},
                },
            }
        if method == "POST" and path == "/api/agent/v1/auth/verify/":
            agent = self._agent_for_key(headers)
            return {
                "status": 1,
                "response": {
                    "project_id": "mock-project",
                    "agent": {"id": agent["id"], "name": agent["name"]},
                },
            }
        if method == "POST" and path == "/api/agent/v1/run/create/":
            agent = self._agent_for_key(headers)
            idempotency = str(
                payload.get("idempotency_key") or f"run/{len(self.runs)}"
            )
            run_id = self._identifier(f"{agent['id']}/{idempotency}")
            self.runs.setdefault(
                run_id,
                {"agent_id": agent["id"], "completed": False},
            )
            self.run_events.setdefault(run_id, [])
            return {"status": 1, "response": {"agent_run_id": run_id}}
        if method == "POST" and path == "/api/agent/v1/session/create/":
            agent = self._agent_for_key(headers)
            run_id = str(payload.get("agent_run_id") or "")
            idempotency = str(
                payload.get("idempotency_key") or f"session/{len(self.sessions)}"
            )
            session_id = self._identifier(f"{run_id}/{agent['id']}/{idempotency}")
            run_session_count = sum(
                session["run_id"] == run_id for session in self.sessions.values()
            )
            self.sessions.setdefault(
                session_id,
                {
                    "id": session_id,
                    "agent_id": agent["id"],
                    "agent_run_id": run_id,
                    "run_id": run_id,
                    "parent_session_id": payload.get("parent_session_id"),
                    "role": str(payload.get("role") or "worker"),
                    "status": "active",
                    "sequence": run_session_count,
                },
            )
            return {
                "status": 1,
                "response": {
                    "agent_session_id": session_id,
                    "jwt_token": f"mock-session-{session_id}",
                    "traceparent": (
                        "00-" + self._identifier(run_id).replace("-", "")[:32]
                        + "-" + self._identifier(session_id).replace("-", "")[:16]
                        + "-01"
                    ),
                },
            }
        if method == "POST" and path == "/api/v2/events/":
            agent = self._agent_for_key(headers)
            event_id = str(payload.get("event_id") or payload.get("id") or "")
            if event_id in self.events:
                return {
                    "status": 1,
                    "response": {"event_id": event_id, "duplicate": True},
                    "_acceptance_ms": 0.2,
                }
            run_id = str(payload.get("run_id") or "")
            if run_id not in self.runs:
                raise APIError("Mock run not found", status_code=404)
            sequence = int(payload.get("sequence") or 0)
            stored = dict(payload)
            stored["agent_id"] = agent["id"]
            stored["agent_session_id"] = payload.get("session_id")
            stored["ingestion_lag_ms"] = float(1 + (sequence % 11))
            stored["_visible_after"] = 1 + (sequence % 3)
            self.events[event_id] = stored
            self.run_events[run_id].append(event_id)
            return {
                "status": 1,
                "response": {"event_id": event_id, "duplicate": False},
                "_acceptance_ms": float(1 + (sequence % 17)) / 10,
            }
        session_match = re.fullmatch(
            r"/api/agent/v1/session/([^/]+)/complete/", path
        )
        if method == "POST" and session_match:
            self._agent_for_key(headers)
            session = self.sessions.get(session_match.group(1))
            if not session:
                raise APIError("Mock session not found", status_code=404)
            session["status"] = "completed"
            return {"status": 1, "response": {"completed": True}}
        run_match = re.fullmatch(r"/api/agent/v1/run/([^/]+)/complete/", path)
        if method == "POST" and run_match:
            self._agent_for_key(headers)
            run = self.runs.get(run_match.group(1))
            if not run:
                raise APIError("Mock run not found", status_code=404)
            run["completed"] = True
            return {"status": 1, "response": {"completed": True}}
        detail_match = re.fullmatch(
            r"/api/agent/v1/run/([^/]+)/detail/",
            path,
        )
        if method == "GET" and detail_match:
            run_id = detail_match.group(1)
            run = self.runs.get(run_id)
            if not run:
                raise APIError("Mock run not found", status_code=404)
            sessions = [
                dict(session)
                for session in self.sessions.values()
                if session["run_id"] == run_id
            ]
            return {
                "status": 1,
                "response": {
                    "run": {"id": run_id, "status": "succeeded"},
                    "sessions": sessions,
                    "handoffs": [],
                },
            }
        if method == "GET" and path == "/api/v1/agent/run/events/":
            run_id = str((params or {}).get("run_id") or "")
            query_count = self.query_counts.get(run_id, 0) + 1
            self.query_counts[run_id] = query_count
            events = [
                {
                    key: value
                    for key, value in self.events[event_id].items()
                    if not key.startswith("_")
                }
                for event_id in self.run_events.get(run_id, [])
                if self.events[event_id]["_visible_after"] <= query_count
            ]
            return {"status": 1, "response": {"events": events}}
        if method == "GET" and path == "/api/v1/agent/run/summary/":
            run_id = str((params or {}).get("run_id") or "")
            events = self.run_events.get(run_id, [])
            completed = sum(
                self.events[event_id].get("type") == "task.completed"
                for event_id in events
            )
            return {
                "status": 1,
                "response": {
                    "event_count": len(events),
                    "completed_tasks": completed,
                },
            }
        if method == "GET" and path == "/api/v1/agent/run/critical-path/":
            run_id = str((params or {}).get("run_id") or "")
            return {
                "status": 1,
                "response": {
                    "event_count": len(self.run_events.get(run_id, [])),
                    "edge_count": 2,
                    "duration_ms": 3.0,
                },
            }
        raise APIError(f"Unsupported mock API route: {method} {path}", status_code=404)


@dataclass(frozen=True)
class AgentCredential:
    agent_id: str
    agent_key: str


def _unwrap(value: dict[str, Any]) -> dict[str, Any]:
    response = value.get("response")
    return response if isinstance(response, dict) else value


def _extract_id(value: dict[str, Any], *keys: str) -> str:
    response = _unwrap(value)
    for key in keys:
        candidate = response.get(key)
        if candidate:
            return str(candidate)
    for container in ("run", "session", "agent"):
        nested = response.get(container)
        if isinstance(nested, dict):
            for key in ("id", *keys):
                if nested.get(key):
                    return str(nested[key])
    raise AssertionError(f"OTAS response omitted expected identifier: {keys}")


def _events_from_response(value: dict[str, Any]) -> list[dict[str, Any]]:
    response = _unwrap(value)
    events = response.get("events", [])
    return [item for item in events if isinstance(item, dict)]


def _percentiles(values: list[float]) -> dict[str, float]:
    if not values:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0}
    ordered = sorted(values)

    def nearest(percent: float) -> float:
        index = max(math.ceil((percent / 100) * len(ordered)) - 1, 0)
        return round(float(ordered[index]), 3)

    return {f"p{percent}": nearest(percent) for percent in (50, 95, 99)}


def _acyclic(events: list[dict[str, Any]]) -> bool:
    parents = {
        str(event.get("event_id") or event.get("id")): str(
            event.get("parent_event_id") or ""
        )
        for event in events
    }
    for event_id in parents:
        seen: set[str] = set()
        current = event_id
        while current:
            if current in seen:
                return False
            seen.add(current)
            current = parents.get(current, "")
    return True


def sanitize_artifact(value: Any, secrets: list[str]) -> Any:
    """Remove credential-shaped keys and redact any accidental secret values."""

    if isinstance(value, dict):
        return {
            str(key): sanitize_artifact(item, secrets)
            for key, item in value.items()
            if not SENSITIVE_ARTIFACT_KEY.search(str(key))
        }
    if isinstance(value, list):
        return [sanitize_artifact(item, secrets) for item in value]
    if isinstance(value, str):
        text = value
        for secret in secrets:
            if secret:
                text = text.replace(secret, "[REDACTED]")
        return SECRET_PATTERN.sub("[REDACTED]", text)
    return value


class BenchmarkRunner:
    """Run 10 agents x 80 completed task sessions through OTAS HTTP APIs."""

    def __init__(
        self,
        transport: LiveAPITransport | MockAPITransport,
        *,
        mode: str,
        user_token: str,
        project_id: str,
        supplied_agent_keys: list[str] | None = None,
        poll_timeout: float = 60.0,
        execution_id: str | None = None,
    ):
        if mode not in {"mock", "live"}:
            raise ValueError("Benchmark mode must be mock or live")
        self.transport = transport
        self.mode = mode
        self.user_token = user_token
        self.project_id = project_id
        self.supplied_agent_keys = supplied_agent_keys or []
        self.poll_timeout = poll_timeout
        self.execution_id = execution_id or (
            "deterministic-mock"
            if mode == "mock"
            else datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        )
        self.retries = 0
        self.duplicates = 0
        self.failures = 0
        self.acceptance_ms: list[float] = []
        self.ingestion_ms: list[float] = []
        self.sent_at: dict[str, float] = {}
        self.base_time = (
            BASE_TIME if transport.is_mock else datetime.now(timezone.utc)
        )

    @classmethod
    def from_environment(cls, mode: str) -> "BenchmarkRunner":
        if mode == "mock":
            return cls(
                MockAPITransport(),
                mode="mock",
                user_token="mock-user-token-private",
                project_id="mock-project",
                poll_timeout=1.0,
            )
        common_url = (
            os.getenv("OTAS_URL") or os.getenv("OTAS_BASE_URL") or ""
        ).rstrip("/")
        uasam_url = (os.getenv("OTAS_UASAM_URL") or common_url).rstrip("/")
        brain_url = (os.getenv("OTAS_BRAIN_URL") or common_url).rstrip("/")
        user_token = os.getenv("OTAS_USER_TOKEN", "")
        project_id = os.getenv("OTAS_PROJECT_ID", "")
        if not uasam_url or not brain_url or not user_token or not project_id:
            raise ValueError(
                "Live mode requires OTAS_URL (or both OTAS_UASAM_URL and "
                "OTAS_BRAIN_URL), "
                "OTAS_USER_TOKEN, and OTAS_PROJECT_ID"
            )
        raw_keys = os.getenv("OTAS_BENCHMARK_AGENT_KEYS", "").strip()
        keys: list[str] = []
        if raw_keys:
            try:
                parsed = json.loads(raw_keys)
                if isinstance(parsed, list):
                    keys = [str(item) for item in parsed]
            except json.JSONDecodeError:
                keys = [item.strip() for item in raw_keys.split(",") if item.strip()]
            if len(keys) < AGENT_COUNT:
                raise ValueError(
                    f"OTAS_BENCHMARK_AGENT_KEYS must contain at least {AGENT_COUNT} keys"
                )
        return cls(
            LiveAPITransport(uasam_url, brain_url),
            mode="live",
            user_token=user_token,
            project_id=project_id,
            supplied_agent_keys=keys,
            poll_timeout=float(os.getenv("OTAS_BENCHMARK_POLL_TIMEOUT", "120")),
            execution_id=os.getenv("OTAS_BENCHMARK_EXECUTION_ID") or None,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        for retry in range(3):
            try:
                return self.transport.request(
                    method,
                    path,
                    headers=headers,
                    body=body,
                    params=params,
                )
            except APIError as exc:
                transient = exc.status_code is None or exc.status_code >= 500
                if not transient or retry == 2:
                    self.failures += 1
                    raise
                self.retries += 1
                if not self.transport.is_mock:
                    time.sleep(0.1 * (2**retry))
        raise AssertionError("unreachable")

    def _user_headers(self, agent_id: str | None = None) -> dict[str, str]:
        headers = {
            "X-OTAS-USER-TOKEN": self.user_token,
            "X-OTAS-PROJECT-ID": self.project_id,
        }
        if agent_id:
            headers["X-OTAS-AGENT-ID"] = agent_id
        return headers

    @staticmethod
    def _agent_headers(
        credential: AgentCredential,
        session_token: str | None = None,
    ) -> dict[str, str]:
        headers = {"X-OTAS-AGENT-KEY": credential.agent_key}
        if session_token:
            headers["X-OTAS-AGENT-SESSION-TOKEN"] = session_token
        return headers

    def _credentials(self) -> list[AgentCredential]:
        credentials: list[AgentCredential] = []
        if self.supplied_agent_keys:
            for key in self.supplied_agent_keys[:AGENT_COUNT]:
                verified = self._request(
                    "POST",
                    "/api/agent/v1/auth/verify/",
                    headers={"X-OTAS-AGENT-KEY": key},
                    body={},
                )
                credentials.append(
                    AgentCredential(
                        _extract_id(verified, "agent_id"),
                        key,
                    )
                )
            return credentials

        for index in range(AGENT_COUNT):
            created = self._request(
                "POST",
                "/api/agent/v1/create/",
                headers=self._user_headers(),
                body={
                    "agent_name": f"otas-benchmark-{index:02d}",
                    "agent_description": "Deterministic OTAS benchmark worker",
                    "agent_provider": "benchmark",
                },
            )
            response = _unwrap(created)
            agent = response.get("agent", {})
            key_data = response.get("agent_key", {})
            if not isinstance(agent, dict) or not isinstance(key_data, dict):
                raise AssertionError("Agent provisioning response is incomplete")
            credentials.append(
                AgentCredential(
                    str(agent.get("id") or ""),
                    str(key_data.get("api_key") or ""),
                )
            )
        if any(not item.agent_id or not item.agent_key for item in credentials):
            raise AssertionError("Provisioning did not return all agent credentials")
        return credentials

    def _event(
        self,
        *,
        run_id: str,
        session_id: str,
        agent_index: int,
        sequence: int,
        event_type: str,
        parent_event_id: str = "",
        task_index: int | None = None,
    ) -> dict[str, Any]:
        event_id = str(
            uuid5(
                NAMESPACE,
                f"benchmark/{run_id}/{agent_index}/{sequence}/{event_type}",
            )
        )
        occurred_at = (
            self.base_time
            + timedelta(milliseconds=(agent_index * EVENTS_PER_RUN) + sequence)
            if self.transport.is_mock
            else datetime.now(timezone.utc)
        ).isoformat()
        attributes: dict[str, Any] = {
            "benchmark": True,
            "privacy_mode": "metadata",
        }
        if task_index is not None:
            attributes["task_ordinal"] = task_index
        return {
            "schema": "otas.event/v2",
            "id": event_id,
            "event_id": event_id,
            "run_id": run_id,
            "parent_event_id": parent_event_id,
            "handoff_id": "",
            "attempt": 1,
            "sequence": sequence,
            "occurred_at": occurred_at,
            "timestamp": occurred_at,
            "type": event_type,
            "source": "otas-benchmark",
            "session_id": session_id,
            "outcome": "success",
            "duration_ms": 1.0,
            "content": {"request": "", "response": ""},
            "error": "",
            "attributes": attributes,
        }

    def _send_event(
        self,
        credential: AgentCredential,
        session_token: str,
        event: dict[str, Any],
    ) -> dict[str, Any]:
        started = time.perf_counter()
        result = self._request(
            "POST",
            "/api/v2/events/",
            headers=self._agent_headers(credential, session_token),
            body=event,
        )
        measured = (time.perf_counter() - started) * 1000
        acceptance = result.get("_acceptance_ms", measured)
        self.acceptance_ms.append(float(acceptance))
        event_id = str(event["event_id"])
        self.sent_at.setdefault(event_id, time.perf_counter())
        return result

    def _poll_run(
        self,
        *,
        credential: AgentCredential,
        run_id: str,
    ) -> list[dict[str, Any]]:
        deadline = time.monotonic() + self.poll_timeout
        seen: dict[str, dict[str, Any]] = {}
        while time.monotonic() <= deadline:
            result = self._request(
                "GET",
                "/api/v1/agent/run/events/",
                headers=self._user_headers(credential.agent_id),
                params={"run_id": run_id, "limit": EVENTS_PER_RUN + 10},
            )
            now = time.perf_counter()
            for event in _events_from_response(result):
                event_id = str(event.get("event_id") or event.get("id") or "")
                if not event_id or event_id in seen:
                    continue
                seen[event_id] = event
                supplied_lag = event.get("ingestion_lag_ms")
                if isinstance(supplied_lag, (int, float)):
                    self.ingestion_ms.append(float(supplied_lag))
                elif event.get("created_at") and (
                    event.get("occurred_at") or event.get("event_time")
                ):
                    created_at = datetime.fromisoformat(str(event["created_at"]))
                    occurred_at = datetime.fromisoformat(
                        str(event.get("occurred_at") or event["event_time"])
                    )
                    self.ingestion_ms.append(
                        (created_at - occurred_at).total_seconds() * 1000
                    )
                elif event_id in self.sent_at:
                    self.ingestion_ms.append((now - self.sent_at[event_id]) * 1000)
            if len(seen) == EVENTS_PER_RUN:
                return list(seen.values())
            if not self.transport.is_mock:
                time.sleep(0.2)
        raise AssertionError(
            f"Run {run_id} exposed {len(seen)}/{EVENTS_PER_RUN} events "
            "before the eventual-consistency timeout"
        )

    def run(self) -> dict[str, Any]:
        started = time.perf_counter()
        credentials = self._credentials()
        if len(credentials) != AGENT_COUNT:
            raise AssertionError(f"Expected exactly {AGENT_COUNT} benchmark agents")

        run_records: list[tuple[AgentCredential, str]] = []
        session_ids: set[str] = set()
        accepted_events = 0
        completed_tasks = 0
        completed_task_sessions = 0
        for agent_index, credential in enumerate(credentials):
            run_response = self._request(
                "POST",
                "/api/agent/v1/run/create/",
                headers=self._agent_headers(credential),
                body={
                    "idempotency_key": (
                        f"benchmark-{self.execution_id}-run-{agent_index:02d}"
                    ),
                    "meta": {"benchmark": True, "agent_ordinal": agent_index},
                },
            )
            run_id = _extract_id(run_response, "run_id", "agent_run_id")
            sequence = 1
            root_id = ""
            root_session_id = ""

            for task_index in range(TASKS_PER_AGENT):
                session_response = self._request(
                    "POST",
                    "/api/agent/v1/session/create/",
                    headers=self._agent_headers(credential),
                    body={
                        "agent_run_id": run_id,
                        "parent_session_id": (
                            root_session_id if task_index > 0 else None
                        ),
                        "attempt": 1,
                        "role": "root" if task_index == 0 else "worker",
                        "idempotency_key": (
                            f"benchmark-{self.execution_id}-session-"
                            f"{agent_index:02d}-{task_index:03d}"
                        ),
                        "meta": {
                            "benchmark": True,
                            "privacy_mode": "metadata",
                            "task_ordinal": task_index,
                        },
                    },
                )
                session_id = _extract_id(
                    session_response,
                    "session_id",
                    "agent_session_id",
                )
                if session_id in session_ids:
                    raise AssertionError("Task session IDs were not unique")
                session_ids.add(session_id)
                if task_index == 0:
                    root_session_id = session_id
                session_data = _unwrap(session_response)
                session_token = str(session_data.get("jwt_token") or "")
                if not session_token:
                    raise AssertionError("Session response omitted jwt_token")

                if task_index == 0:
                    root = self._event(
                        run_id=run_id,
                        session_id=session_id,
                        agent_index=agent_index,
                        sequence=sequence,
                        event_type="run.started",
                    )
                    self._send_event(credential, session_token, root)
                    accepted_events += 1
                    root_id = str(root["event_id"])
                    sequence += 1

                task_started = self._event(
                    run_id=run_id,
                    session_id=session_id,
                    agent_index=agent_index,
                    sequence=sequence,
                    event_type="task.started",
                    parent_event_id=root_id,
                    task_index=task_index,
                )
                self._send_event(credential, session_token, task_started)
                accepted_events += 1

                sequence += 1
                task_completed = self._event(
                    run_id=run_id,
                    session_id=session_id,
                    agent_index=agent_index,
                    sequence=sequence,
                    event_type="task.completed",
                    parent_event_id=str(task_started["event_id"]),
                    task_index=task_index,
                )
                self._send_event(credential, session_token, task_completed)
                accepted_events += 1
                completed_tasks += 1
                sequence += 1
                if (task_index + 1) % 20 == 0:
                    duplicate = self._send_event(
                        credential,
                        session_token,
                        task_completed,
                    )
                    _unwrap(duplicate)
                    self.duplicates += 1

                if task_index == TASKS_PER_AGENT - 1:
                    completed = self._event(
                        run_id=run_id,
                        session_id=session_id,
                        agent_index=agent_index,
                        sequence=sequence,
                        event_type="run.completed",
                        parent_event_id=root_id,
                    )
                    self._send_event(credential, session_token, completed)
                    accepted_events += 1

                self._request(
                    "POST",
                    f"/api/agent/v1/session/{session_id}/complete/",
                    headers=self._agent_headers(credential, session_token),
                    body={"status": "completed", "meta": {"benchmark": True}},
                )
                completed_task_sessions += 1

            self._request(
                "POST",
                f"/api/agent/v1/run/{run_id}/complete/",
                headers=self._agent_headers(credential),
                body={"status": "succeeded", "meta": {"benchmark": True}},
            )
            run_records.append((credential, run_id))

        if completed_tasks != TOTAL_TASKS:
            raise AssertionError(
                f"Expected exactly {TOTAL_TASKS} completed tasks, got {completed_tasks}"
            )
        if completed_task_sessions != TOTAL_TASKS or len(session_ids) != TOTAL_TASKS:
            raise AssertionError(
                "Expected exactly "
                f"{TOTAL_TASKS} unique completed task sessions, got "
                f"{completed_task_sessions} completions and {len(session_ids)} IDs"
            )

        queried_events: list[dict[str, Any]] = []
        critical_durations: list[float] = []
        summary_event_count = 0
        verified_completed_sessions = 0
        stable_event_count = 0
        for credential, run_id in run_records:
            run_events = self._poll_run(
                credential=credential,
                run_id=run_id,
            )
            queried_events.extend(run_events)
            run_sequences = sorted(
                int(event["sequence"])
                for event in run_events
                if isinstance(event.get("sequence"), int)
            )
            if run_sequences != list(range(1, EVENTS_PER_RUN + 1)):
                raise AssertionError(
                    f"Run {run_id} did not expose exactly the positive sequence "
                    f"1..{EVENTS_PER_RUN}"
                )
            run_agent_ids = {
                str(event.get("agent_id") or "") for event in run_events
            }
            if run_agent_ids != {credential.agent_id}:
                raise AssertionError(
                    f"Run {run_id} contained an unexpected participating agent"
                )
            summary = self._request(
                "GET",
                "/api/v1/agent/run/summary/",
                headers=self._user_headers(credential.agent_id),
                params={"run_id": run_id},
            )
            summary_value = _unwrap(summary)
            if isinstance(summary_value.get("summary"), dict):
                summary_value = summary_value["summary"]
            run_summary_count = int(summary_value.get("event_count") or 0)
            if run_summary_count != EVENTS_PER_RUN:
                raise AssertionError(
                    f"Run summary reported {run_summary_count}/{EVENTS_PER_RUN} events"
                )
            summary_event_count += run_summary_count
            critical = self._request(
                "GET",
                "/api/v1/agent/run/critical-path/",
                headers=self._user_headers(credential.agent_id),
                params={"run_id": run_id},
            )
            critical_value = _unwrap(critical)
            duration = critical_value.get(
                "duration_ms",
                critical_value.get(
                    "critical_path_duration_ms",
                    critical_value.get("total_latency_ms", 0),
                ),
            )
            if isinstance(duration, (int, float)):
                critical_durations.append(float(duration))
            detail = self._request(
                "GET",
                f"/api/agent/v1/run/{run_id}/detail/",
                headers=self._user_headers(),
            )
            detail_sessions = _unwrap(detail).get("sessions", [])
            completed_sessions = [
                session
                for session in detail_sessions
                if isinstance(session, dict)
                and session.get("status") == "completed"
            ]
            if (
                len(detail_sessions) != TASKS_PER_AGENT
                or len(completed_sessions) != TASKS_PER_AGENT
            ):
                raise AssertionError(
                    f"Run {run_id} exposed {len(completed_sessions)}/"
                    f"{TASKS_PER_AGENT} completed task sessions"
                )
            verified_completed_sessions += len(completed_sessions)
            stable = self._request(
                "GET",
                "/api/v1/agent/run/events/",
                headers=self._user_headers(credential.agent_id),
                params={"run_id": run_id, "limit": EVENTS_PER_RUN + 10},
            )
            stable_events = _events_from_response(stable)
            if len(stable_events) != EVENTS_PER_RUN:
                raise AssertionError(
                    f"Run {run_id} event count changed after duplicate replay"
                )
            stable_event_count += len(stable_events)

        expected_events = AGENT_COUNT * EVENTS_PER_RUN
        event_ids = [
            str(event.get("event_id") or event.get("id") or "")
            for event in queried_events
        ]
        if len(queried_events) != expected_events:
            raise AssertionError(
                f"Expected {expected_events} ingested events, got {len(queried_events)}"
            )
        if len(set(event_ids)) != expected_events:
            raise AssertionError("Event idempotency failed: duplicate IDs were stored")
        if not _acyclic(queried_events):
            raise AssertionError("Event lineage contains a cycle")
        participating_agent_ids = {
            str(event.get("agent_id") or "")
            for event in queried_events
            if event.get("agent_id")
        }
        expected_agent_ids = {credential.agent_id for credential in credentials}
        if (
            participating_agent_ids != expected_agent_ids
            or len(participating_agent_ids) != AGENT_COUNT
        ):
            raise AssertionError(
                f"Expected exactly {AGENT_COUNT} participating agent identities"
            )
        queried_completed = sum(
            (event.get("type") or event.get("event_type")) == "task.completed"
            for event in queried_events
        )
        if queried_completed != TOTAL_TASKS:
            raise AssertionError(
                f"Expected {TOTAL_TASKS} queried task completions, got {queried_completed}"
            )
        if summary_event_count != expected_events:
            raise AssertionError(
                f"Run summaries reported {summary_event_count}/{expected_events} events"
            )
        if (
            verified_completed_sessions != TOTAL_TASKS
            or stable_event_count != expected_events
        ):
            raise AssertionError(
                "Completion or idempotent event-count verification did not stabilize"
            )
        if any(
            (
                (
                    (event.get("content") or {}).get("request")
                    or (event.get("content") or {}).get("response")
                )
                if isinstance(event.get("content"), dict)
                else False
            )
            or event.get("request_body")
            or event.get("response_body")
            or event.get("post_data")
            for event in queried_events
        ):
            raise AssertionError("Metadata privacy mode captured event content")

        runtime = time.perf_counter() - started
        git_sha = self._git_sha()
        result = {
            "schema": "otas.benchmark-result/v1",
            "mode": self.mode,
            "benchmark_kind": "isolated_api_backed_load_test",
            "production_traffic_claim": False,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "git_sha": git_sha,
            "configuration": {
                "agent_count": AGENT_COUNT,
                "tasks_per_agent": TASKS_PER_AGENT,
                "total_completed_tasks": TOTAL_TASKS,
                "task_sessions_per_agent": TASKS_PER_AGENT,
                "events_per_run": EVENTS_PER_RUN,
                "execution_id": self.execution_id,
                "measurement_scope": (
                    "agent provisioning through API ingestion and "
                    "eventual-consistency verification"
                ),
            },
            "environment": {
                "description": os.getenv(
                    "OTAS_BENCHMARK_ENVIRONMENT",
                    "isolated local benchmark stack",
                ),
                "api_backed": True,
                "persistence_path": (
                    "Django APIs -> Redis/Celery -> PostgreSQL"
                    if self.mode == "live"
                    else "in-memory contract mock"
                ),
                "load_test_not_daily_production_traffic": True,
            },
            "runtime": {
                "end_to_end_seconds": round(runtime, 6),
                "python": platform.python_version(),
                "implementation": platform.python_implementation(),
            },
            "hardware": {
                "system": platform.system(),
                "release": platform.release(),
                "machine": platform.machine(),
                "processor": platform.processor(),
                "cpu_count": os.cpu_count(),
            },
            "counts": {
                "provisioned_or_supplied_agents": len(credentials),
                "participating_agent_identities": len(participating_agent_ids),
                "runs": len(run_records),
                "task_sessions": len(session_ids),
                "completed_task_sessions": verified_completed_sessions,
                "accepted_unique_events": accepted_events,
                "event_submissions": len(self.acceptance_ms),
                "queried_events": len(queried_events),
                "stable_events_after_replay": stable_event_count,
                "completed_tasks": completed_tasks,
            },
            "throughput": {
                "completed_task_sessions_per_second": round(
                    completed_task_sessions / max(runtime, 1e-9),
                    3,
                ),
                "unique_events_per_second": round(
                    accepted_events / max(runtime, 1e-9),
                    3,
                ),
            },
            "latency_ms": {
                "api_event_acceptance": _percentiles(self.acceptance_ms),
                "event_ingestion_lag": _percentiles(self.ingestion_ms),
            },
            "reliability": {
                "retries": self.retries,
                "duplicate_event_submissions": self.duplicates,
                "failures": self.failures,
                "event_count_idempotent": stable_event_count == expected_events,
            },
            "lineage": {
                "acyclic": True,
                "unique_event_ids": len(set(event_ids)),
            },
            "privacy": {
                "mode": "metadata",
                "payloads_recorded": False,
                "artifact_sanitized": True,
            },
            "critical_path": {
                "runs_queried": len(critical_durations),
                "max_duration_ms": round(max(critical_durations, default=0.0), 3),
            },
        }
        secrets = [
            self.user_token,
            *(credential.agent_key for credential in credentials),
        ]
        return sanitize_artifact(result, secrets)

    @staticmethod
    def _git_sha() -> str:
        root = Path(__file__).resolve().parents[1]
        try:
            return subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return "unknown"


def write_result(
    result: dict[str, Any],
    path: str | Path,
    *,
    forbidden_values: list[str] | None = None,
) -> Path:
    safe = sanitize_artifact(result, forbidden_values or [])
    serialized = json.dumps(safe, indent=2, sort_keys=True) + "\n"
    for forbidden in forbidden_values or []:
        if forbidden and forbidden in serialized:
            raise AssertionError("Benchmark artifact contains a credential")
    if SECRET_PATTERN.search(serialized):
        raise AssertionError("Benchmark artifact contains an agent key")
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f"{destination.name}.{os.getpid()}.tmp")
    temporary.write_text(serialized, encoding="utf-8")
    os.replace(temporary, destination)
    return destination
