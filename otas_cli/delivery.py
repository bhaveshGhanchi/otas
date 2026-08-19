"""Shared secure spool, retry, session, and HTTP delivery pipeline."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .client import (
    OTASError,
    complete_session,
    create_session,
    log_event,
    log_event_v2,
    verify_agent,
)
from .config import load_connection, resolve_project_root
from .events import CanonicalEvent, build_event_envelope, redact

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None


def _write_json_secure(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, separators=(",", ":")), encoding="utf-8")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    os.replace(temporary, path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def enqueue_envelope(envelope: dict[str, Any], config: dict[str, Any]) -> Path:
    spool_dir = config["spool_dir"]
    filename = f"{time.time_ns():020d}-{uuid.uuid4().hex}.json"
    path = spool_dir / filename
    _write_json_secure(path, envelope)
    return path


def enqueue_event(event: CanonicalEvent, config: dict[str, Any]) -> Path:
    return enqueue_envelope(build_event_envelope(event, config), config)


def _session_paths(
    config: dict[str, Any],
    conversation_id: str,
) -> tuple[Path, Path]:
    digest = hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()
    directory = config["state_dir"] / "sessions"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory / f"{digest}.json", directory / f"{digest}.lock"


@contextmanager
def _locked_session(config: dict[str, Any], conversation_id: str):
    state_path, lock_path = _session_paths(config, conversation_id)
    with lock_path.open("a+", encoding="utf-8") as lock:
        if fcntl:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield state_path
        finally:
            if fcntl:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _ensure_session(
    envelope: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    conversation_id = str(envelope["conversation_id"])
    with _locked_session(config, conversation_id) as state_path:
        metadata = envelope.get("session_metadata", {})
        if not isinstance(metadata, dict):
            metadata = {}
        run_id = str(metadata.get("agent_run_id") or "")
        handoff_id = str(metadata.get("handoff_id") or "")
        attempt = int(metadata.get("attempt") or 1)
        state = _read_json(state_path)
        context_matches = (
            str(state.get("agent_run_id") or "") == run_id
            and str(state.get("handoff_id") or "") == handoff_id
            and (not run_id or int(state.get("attempt") or 1) == attempt)
        )
        if state.get("session_token") and context_matches:
            if not state.get("project_id"):
                identity = verify_agent(config)
                state["project_id"] = identity.get("project_id")
                _write_json_secure(state_path, state)
            return state
        context = {
            "agent_run_id": run_id or None,
            "parent_session_id": metadata.get("parent_session_id"),
            "handoff_id": metadata.get("handoff_id"),
            "attempt": metadata.get("attempt") if run_id else None,
            "role": metadata.get("role"),
            "idempotency_key": metadata.get("idempotency_key")
            or (f"session:{run_id}:{conversation_id}" if run_id else None),
        }
        try:
            response = create_session(config, metadata, **context)
        except OTASError as exc:
            if run_id and exc.status_code in {404, 405, 501}:
                # A pre-run-context UASAM may reject additive session fields.
                response = create_session(config, metadata)
            else:
                raise
        identity = verify_agent(config)
        state = {
            "conversation_id": conversation_id,
            "session_token": response["jwt_token"],
            "session_id": response.get("agent_session_id")
            or response.get("session_id")
            or response.get("id")
            or (
                response.get("session", {}).get("id")
                if isinstance(response.get("session"), dict)
                else None
            ),
            "traceparent": response.get("traceparent"),
            "project_id": identity.get("project_id"),
            "agent_run_id": run_id,
            "handoff_id": handoff_id,
            "attempt": attempt,
        }
        _write_json_secure(state_path, state)
        return state


def _remove_session(config: dict[str, Any], conversation_id: str) -> None:
    with _locked_session(config, conversation_id) as state_path:
        state_path.unlink(missing_ok=True)


def deliver_envelope(envelope: dict[str, Any]) -> dict[str, Any]:
    """Deliver canonical or v1 legacy spooled envelopes."""

    config = load_connection(envelope.get("project_root"))
    state = _ensure_session(envelope, config)
    body = dict(envelope["body"])
    if state.get("project_id"):
        # Older OTAS backends require this otherwise-derived field.
        body.setdefault("project_id", state["project_id"])
    event = envelope.get("event")
    use_v2 = (
        isinstance(event, dict)
        and event.get("schema") == "otas.event/v2"
        and bool(event.get("run_id"))
    )
    if use_v2:
        canonical = dict(event)
        attributes = canonical.get("attributes", {})
        attributes = dict(attributes) if isinstance(attributes, dict) else {}
        if canonical.get("session_id"):
            attributes.setdefault("client_session_id", canonical["session_id"])
        canonical["attributes"] = attributes
        if state.get("session_id"):
            canonical["session_id"] = str(state["session_id"])
        try:
            result = log_event_v2(
                config,
                state["session_token"],
                canonical,
                traceparent=state.get("traceparent"),
            )
        except OTASError as exc:
            if exc.status_code not in {404, 405, 415, 501}:
                raise
            # Unsupported canonical endpoint means nothing was accepted there.
            result = log_event(
                config,
                state["session_token"],
                body,
                traceparent=state.get("traceparent"),
            )
    else:
        result = log_event(
            config,
            state["session_token"],
            body,
            traceparent=state.get("traceparent"),
        )
    if envelope.get("end_session"):
        session_id = state.get("session_id")
        if session_id:
            try:
                complete_session(
                    config,
                    str(session_id),
                    session_token=state["session_token"],
                    outcome=str(
                        event.get("outcome", "success")
                        if isinstance(event, dict)
                        else "success"
                    ),
                )
            except OTASError as exc:
                if exc.status_code not in {404, 405, 501}:
                    raise
        _remove_session(config, str(envelope["conversation_id"]))
    return result


@contextmanager
def _drain_lock(spool_dir: Path):
    spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = spool_dir / ".drain.lock"
    with lock_path.open("a+", encoding="utf-8") as lock:
        if fcntl:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        try:
            yield True
        finally:
            if fcntl:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def drain_spool(
    project_root: str | Path | None = None,
    *,
    max_seconds: float = 60,
) -> dict[str, int]:
    config = load_connection(project_root)
    spool_dir = config["spool_dir"]
    delivered = 0
    failed = 0
    deadline = time.monotonic() + max(max_seconds, 0)
    with _drain_lock(spool_dir) as acquired:
        if not acquired:
            return {"delivered": 0, "failed": 0, "pending": pending_events(config)}
        while True:
            files = sorted(spool_dir.glob("*.json"))
            if not files:
                break
            now = time.time()
            ready: list[Path] = []
            next_attempts: list[float] = []
            for path in files:
                envelope = _read_json(path)
                next_attempt = float(envelope.get("next_attempt_at", 0) or 0)
                if next_attempt <= now:
                    ready.append(path)
                else:
                    next_attempts.append(next_attempt)

            if not ready:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                wait = max(min(next_attempts) - now, 0.05) if next_attempts else 0.05
                time.sleep(min(wait, remaining, 1.0))
                continue

            for path in ready:
                envelope = _read_json(path)
                if not envelope:
                    path.unlink(missing_ok=True)
                    continue
                try:
                    deliver_envelope(envelope)
                except Exception as exc:
                    failed += 1
                    attempts = int(envelope.get("attempts", 0)) + 1
                    envelope["attempts"] = attempts
                    envelope["next_attempt_at"] = time.time() + min(2**attempts, 30)
                    envelope["last_error"] = redact(str(exc), config["agent_key"])
                    _write_json_secure(path, envelope)
                else:
                    delivered += 1
                    path.unlink(missing_ok=True)
            if time.monotonic() >= deadline:
                break
    return {
        "delivered": delivered,
        "failed": failed,
        "pending": pending_events(config),
    }


def pending_events(config: dict[str, Any]) -> int:
    spool_dir = config["spool_dir"]
    return len(list(spool_dir.glob("*.json"))) if spool_dir.exists() else 0


def start_background_drain(project_root: str | Path | None = None) -> None:
    if os.getenv("OTAS_DISABLE_BACKGROUND_DELIVERY", "").lower() in {
        "1",
        "true",
        "yes",
    }:
        return
    root = resolve_project_root(project_root)
    subprocess.Popen(
        [
            sys.executable,
            "-m",
            "otas_cli",
            "drain",
            "--project",
            str(root),
            "--max-seconds",
            os.getenv("OTAS_DRAIN_MAX_SECONDS", "60"),
            "--quiet",
        ],
        cwd=str(root),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
