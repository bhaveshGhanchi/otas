"""Claude Code hook adapter and merge-safe project installer."""

from __future__ import annotations

import json
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any, TextIO

from .config import ConfigError, load_connection, resolve_project_root
from .delivery import enqueue_event, start_background_drain
from .events import CanonicalEvent, duration_ms, run_context, utc_now
from .nested_hooks import install_nested_hooks, nested_hooks_installed


HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PostToolUse",
    "PostToolUseFailure",
    "Stop",
    "StopFailure",
    "SessionEnd",
)


def _session_id(payload: dict[str, Any]) -> str:
    value = payload.get("session_id") or payload.get("transcript_path")
    if not value:
        raise ConfigError("Claude hook payload has no session_id")
    return str(value)


def _tool_content(payload: dict[str, Any]) -> tuple[Any, Any]:
    tool_input = payload.get("tool_input")
    tool_response = payload.get("tool_response")
    if str(payload.get("tool_name") or "").lower() in {"bash", "shell"}:
        request = (
            tool_input.get("command", tool_input)
            if isinstance(tool_input, dict)
            else tool_input
        )
        if isinstance(tool_response, dict):
            stdout = tool_response.get("stdout")
            stderr = tool_response.get("stderr")
            if stdout is not None or stderr is not None:
                response = "\n".join(
                    part for part in (str(stdout or ""), str(stderr or "")) if part
                )
            else:
                response = tool_response
        else:
            response = tool_response
        return request, response
    return tool_input, tool_response


def normalize_event(payload: dict[str, Any]) -> CanonicalEvent:
    """Translate a documented Claude Code hook payload."""

    name = str(payload.get("hook_event_name") or "")
    if name not in HOOK_EVENTS:
        raise ConfigError(f"Unsupported Claude hook event: {name or 'missing'}")
    event_type = {
        "SessionStart": "session.start",
        "UserPromptSubmit": "turn.prompt",
        "PostToolUse": "tool.completed",
        "PostToolUseFailure": "tool.failed",
        "Stop": "turn.response",
        "StopFailure": "turn.failed",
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
        request, response = _tool_content(payload)
    elif name == "PostToolUseFailure":
        request, _ = _tool_content(payload)
        outcome = "cancelled" if payload.get("is_interrupt") else "failure"
        error = str(payload.get("error") or "")
        response = error
    elif name == "Stop":
        response = payload.get("last_assistant_message")
    elif name == "StopFailure":
        outcome = "failure"
        error = str(payload.get("error_details") or payload.get("error") or "")
        response = payload.get("last_assistant_message")
    elif name == "SessionEnd":
        outcome = "unknown"

    attributes = {
        key: payload[key]
        for key in (
            "hook_event_name",
            "prompt_id",
            "permission_mode",
            "effort",
            "tool_use_id",
            "is_interrupt",
            "source",
            "reason",
            "error",
            "agent_id",
            "agent_type",
        )
        if key in payload
    }
    if isinstance(payload.get("token_usage"), dict):
        attributes["token_usage"] = payload["token_usage"]
    if name == "UserPromptSubmit":
        attributes["request_content_type"] = "text/plain"
    elif name in {"Stop", "StopFailure"}:
        attributes["response_content_type"] = "text/markdown"
    elif tool_name.lower() in {"bash", "shell"}:
        attributes.update(
            {
                "request_content_type": "text/x-shellscript",
                "response_content_type": "text/plain",
            }
        )
    return CanonicalEvent(
        type=event_type,
        source="claude",
        session_id=_session_id(payload),
        timestamp=str(
            payload.get("occurred_at") or payload.get("timestamp") or utc_now()
        ),
        **run_context(payload),
        turn_id=str(payload.get("prompt_id") or ""),
        tool_name=tool_name,
        outcome=outcome,
        duration_ms=duration_ms(payload.get("duration_ms")),
        request=request,
        response=response,
        error=error,
        attributes=attributes,
        session={
            key: payload[key]
            for key in ("model", "source", "agent_type", "session_title")
            if key in payload
        },
    ).validate()


def default_hook_command() -> str:
    executable = shutil.which("otas")
    if executable:
        return f"{shlex.quote(executable)} hook --client claude"
    return f"{shlex.quote(sys.executable)} -m otas_cli hook --client claude"


def install_hooks(
    project_root: str | Path | None = None,
    *,
    command: str | None = None,
) -> Path:
    root = resolve_project_root(project_root)
    return install_nested_hooks(
        root / ".claude" / "settings.json",
        client="claude",
        events=HOOK_EVENTS,
        command=command or default_hook_command(),
    )


def hooks_installed(project_root: str | Path | None = None) -> bool:
    root = resolve_project_root(project_root)
    return nested_hooks_installed(
        root / ".claude" / "settings.json",
        client="claude",
        events=HOOK_EVENTS,
    )


def handle_hook(
    stream: TextIO = sys.stdin,
    *,
    project_root: str | Path | None = None,
) -> int:
    try:
        payload = json.load(stream)
        if not isinstance(payload, dict):
            raise ConfigError("Claude hook input must be a JSON object")
        if str(payload.get("hook_event_name") or "") not in HOOK_EVENTS:
            print("{}")
            return 0
        root = resolve_project_root(project_root or payload.get("cwd"))
        enqueue_event(normalize_event(payload), load_connection(root))
        start_background_drain(root)
    except Exception as exc:
        print(f"OTAS Claude hook: {exc}", file=sys.stderr)
    print("{}")
    return 0
