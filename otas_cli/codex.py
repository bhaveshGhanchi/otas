"""OpenAI Codex CLI hook and legacy notification adapter."""

from __future__ import annotations

import json
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any, TextIO

from .config import ConfigError, load_connection, resolve_project_root
from .delivery import enqueue_event, start_background_drain
from .events import CanonicalEvent, run_context, utc_now
from .nested_hooks import install_nested_hooks, nested_hooks_installed


# Codex currently has no separate PostToolUseFailure lifecycle event. Its
# PostToolUse event includes Bash commands that exit non-zero.
HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PostToolUse",
    "Stop",
    "SessionEnd",
)


def _shell_content(payload: dict[str, Any]) -> tuple[Any, Any]:
    tool_input = payload.get("tool_input")
    tool_response = payload.get("tool_response")
    request = (
        tool_input.get("command", tool_input)
        if isinstance(tool_input, dict)
        else tool_input
    )
    if isinstance(tool_response, dict):
        response = tool_response.get(
            "output",
            tool_response.get("stdout", tool_response),
        )
    else:
        response = tool_response
    return request, response


def _failed_tool_response(response: Any) -> bool:
    if not isinstance(response, dict):
        return False
    value = response.get("exit_code", response.get("exitCode"))
    try:
        return value is not None and int(value) != 0
    except (TypeError, ValueError):
        return False


def _normalize_legacy_notification(payload: dict[str, Any]) -> CanonicalEvent:
    if payload.get("type") != "agent-turn-complete":
        raise ConfigError(
            f"Unsupported Codex notification: {payload.get('type') or 'missing'}"
        )
    session_id = payload.get("thread-id")
    if not session_id:
        raise ConfigError("Codex notification has no thread-id")
    attributes = {
        "hook_event_name": "agent-turn-complete",
        "client": payload.get("client"),
        "request_content_type": "application/json",
        "response_content_type": "text/markdown",
        "telemetry_scope": "turn_completion_only",
    }
    if isinstance(payload.get("token_usage"), dict):
        attributes["token_usage"] = payload["token_usage"]
    return CanonicalEvent(
        type="turn.completed",
        source="codex",
        session_id=str(session_id),
        timestamp=str(
            payload.get("occurred_at") or payload.get("timestamp") or utc_now()
        ),
        **run_context(payload),
        turn_id=str(payload.get("turn-id") or ""),
        request=payload.get("input-messages"),
        response=payload.get("last-assistant-message"),
        attributes=attributes,
    ).validate()


def normalize_event(payload: dict[str, Any]) -> CanonicalEvent:
    """Translate documented Codex lifecycle or legacy notify payloads."""

    if payload.get("type") == "agent-turn-complete":
        return _normalize_legacy_notification(payload)
    name = str(payload.get("hook_event_name") or "")
    if name not in HOOK_EVENTS:
        raise ConfigError(f"Unsupported Codex hook event: {name or 'missing'}")
    session_id = payload.get("session_id") or payload.get("transcript_path")
    if not session_id:
        raise ConfigError("Codex hook payload has no session_id")
    event_type = {
        "SessionStart": "session.start",
        "UserPromptSubmit": "turn.prompt",
        "PostToolUse": "tool.completed",
        "Stop": "turn.response",
        "SessionEnd": "session.end",
    }[name]
    request: Any = None
    response: Any = None
    error = ""
    outcome = "success"
    tool_name = str(payload.get("tool_name") or "")
    if name == "UserPromptSubmit":
        request = payload.get("prompt")
    elif name == "PostToolUse":
        if tool_name.lower() == "bash":
            request, response = _shell_content(payload)
        else:
            request = payload.get("tool_input")
            response = payload.get("tool_response")
        if _failed_tool_response(payload.get("tool_response")):
            event_type = "tool.failed"
            outcome = "failure"
            error = str(response or "Codex tool returned a non-zero exit code")
    elif name == "Stop":
        response = payload.get("last_assistant_message")
    elif name == "SessionEnd":
        outcome = "unknown"

    attributes = {
        key: payload[key]
        for key in (
            "hook_event_name",
            "turn_id",
            "permission_mode",
            "tool_use_id",
            "source",
            "reason",
            "model",
        )
        if key in payload
    }
    if isinstance(payload.get("token_usage"), dict):
        attributes["token_usage"] = payload["token_usage"]
    if name == "UserPromptSubmit":
        attributes["request_content_type"] = "text/plain"
    elif name == "Stop":
        attributes["response_content_type"] = "text/markdown"
    elif tool_name.lower() == "bash":
        attributes.update(
            {
                "request_content_type": "text/x-shellscript",
                "response_content_type": "text/plain",
            }
        )
    return CanonicalEvent(
        type=event_type,
        source="codex",
        session_id=str(session_id),
        timestamp=str(
            payload.get("occurred_at") or payload.get("timestamp") or utc_now()
        ),
        **run_context(payload),
        turn_id=str(payload.get("turn_id") or ""),
        tool_name=tool_name,
        outcome=outcome,
        request=request,
        response=response,
        error=error,
        attributes=attributes,
        session={
            key: payload[key]
            for key in ("model", "source", "client")
            if key in payload
        },
    ).validate()


def default_hook_command() -> str:
    executable = shutil.which("otas")
    if executable:
        return f"{shlex.quote(executable)} hook --client codex"
    return f"{shlex.quote(sys.executable)} -m otas_cli hook --client codex"


def install_hooks(
    project_root: str | Path | None = None,
    *,
    command: str | None = None,
) -> Path:
    root = resolve_project_root(project_root)
    return install_nested_hooks(
        root / ".codex" / "hooks.json",
        client="codex",
        events=HOOK_EVENTS,
        command=command or default_hook_command(),
    )


def hooks_installed(project_root: str | Path | None = None) -> bool:
    root = resolve_project_root(project_root)
    return nested_hooks_installed(
        root / ".codex" / "hooks.json",
        client="codex",
        events=HOOK_EVENTS,
    )


def _capture(payload: dict[str, Any], project_root: str | Path | None) -> None:
    root = resolve_project_root(project_root or payload.get("cwd"))
    enqueue_event(normalize_event(payload), load_connection(root))
    start_background_drain(root)


def handle_hook(
    stream: TextIO = sys.stdin,
    *,
    project_root: str | Path | None = None,
) -> int:
    try:
        payload = json.load(stream)
        if not isinstance(payload, dict):
            raise ConfigError("Codex hook input must be a JSON object")
        if str(payload.get("hook_event_name") or "") not in HOOK_EVENTS:
            print("{}")
            return 0
        _capture(payload, project_root)
    except Exception as exc:
        print(f"OTAS Codex hook: {exc}", file=sys.stderr)
    print("{}")
    return 0


def handle_notification(
    payload_text: str,
    *,
    project_root: str | Path | None = None,
) -> int:
    """Accept the legacy `notify` JSON argument from older Codex releases."""

    try:
        payload = json.loads(payload_text)
        if not isinstance(payload, dict):
            raise ConfigError("Codex notification must be a JSON object")
        if payload.get("type") != "agent-turn-complete":
            return 0
        _capture(payload, project_root)
    except Exception as exc:
        print(f"OTAS Codex notification: {exc}", file=sys.stderr)
    return 0
