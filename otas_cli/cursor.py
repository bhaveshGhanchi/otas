"""Cursor hook adapter and merge-safe project installer."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any, TextIO

from .config import ConfigError, load_connection, resolve_project_root
from .delivery import (
    deliver_envelope,
    drain_spool,
    enqueue_envelope,
    pending_events,
    start_background_drain,
)
from .events import CanonicalEvent, build_event_envelope, duration_ms, run_context, utc_now


HOOK_EVENTS = (
    "sessionStart",
    "beforeSubmitPrompt",
    "afterAgentThought",
    "afterAgentResponse",
    "postToolUse",
    "postToolUseFailure",
    "sessionEnd",
)
SUPPORTED_EVENTS = {
    *HOOK_EVENTS,
    # Continue accepting payloads from older installations, but do not install
    # this alongside generic postToolUse because file edits would be duplicated.
    "afterFileEdit",
}


def _event_name(payload: dict[str, Any]) -> str:
    raw = str(payload.get("hook_event_name") or "")
    return next(
        (
            event
            for event in SUPPORTED_EVENTS
            if event.replace("_", "").lower() == raw.replace("_", "").lower()
        ),
        "",
    )


def _session_id(payload: dict[str, Any]) -> str:
    value = (
        payload.get("conversation_id")
        or payload.get("session_id")
        or payload.get("transcript_path")
    )
    if not value:
        raise ConfigError("Cursor hook payload has no conversation_id or session_id")
    return str(value)


def _tool_content(payload: dict[str, Any]) -> tuple[Any, Any]:
    tool_input = payload.get("tool_input")
    tool_output = payload.get("tool_output")
    if str(payload.get("tool_name", "")).lower() == "shell":
        request = (
            tool_input.get("command", tool_input)
            if isinstance(tool_input, dict)
            else tool_input
        )
        if isinstance(tool_output, dict):
            response = tool_output.get("output", tool_output.get("stdout", tool_output))
        else:
            response = tool_output
        return request, response
    return tool_input, tool_output


def normalize_event(payload: dict[str, Any]) -> CanonicalEvent:
    """Translate a documented Cursor hook payload to the canonical schema."""

    name = _event_name(payload)
    if not name:
        raise ConfigError(
            f"Unsupported Cursor hook event: {payload.get('hook_event_name') or 'missing'}"
        )
    event_type = {
        "sessionStart": "session.start",
        "beforeSubmitPrompt": "turn.prompt",
        "afterAgentThought": "reasoning.completed",
        "afterAgentResponse": "turn.response",
        "postToolUse": "tool.completed",
        "postToolUseFailure": "tool.failed",
        "afterFileEdit": "file.edited",
        "sessionEnd": "session.end",
    }[name]
    request: Any = None
    response: Any = None
    error = ""
    outcome = "success"
    tool_name = str(payload.get("tool_name") or "")
    if name == "beforeSubmitPrompt":
        request = payload.get("prompt")
    elif name in {"afterAgentThought", "afterAgentResponse"}:
        response = payload.get("text")
    elif name in {"postToolUse", "postToolUseFailure"}:
        request, response = _tool_content(payload)
    elif name == "afterFileEdit":
        request = {
            "file_path": payload.get("file_path"),
            "edits": payload.get("edits"),
        }
        tool_name = "file-edit"
    if name == "postToolUseFailure":
        outcome = (
            "cancelled" if bool(payload.get("is_interrupt")) else "failure"
        )
        error = str(payload.get("error_message") or "")
    elif name == "sessionEnd":
        failed = str(payload.get("reason") or payload.get("final_status")).lower() in {
            "error",
            "failed",
            "aborted",
        }
        outcome = "failure" if failed else "success"
        error = str(payload.get("error_message") or "")

    attributes = {
        key: payload[key]
        for key in (
            "hook_event_name",
            "generation_id",
            "tool_use_id",
            "workspace_roots",
            "cursor_version",
            "model",
            "model_id",
            "model_params",
            "failure_type",
            "is_interrupt",
            "reason",
            "final_status",
        )
        if key in payload
    }
    if isinstance(payload.get("token_usage"), dict):
        attributes["token_usage"] = payload["token_usage"]
    if name == "beforeSubmitPrompt":
        attributes["request_content_type"] = "text/plain"
    elif name in {"afterAgentThought", "afterAgentResponse"}:
        attributes["response_content_type"] = "text/markdown"
    elif tool_name.lower() == "shell":
        attributes.update(
            {
                "request_content_type": "text/x-shellscript",
                "response_content_type": "text/plain",
            }
        )
    if name == "postToolUseFailure":
        attributes["status_code"] = {
            "permission_denied": 403,
            "timeout": 408,
        }.get(str(payload.get("failure_type") or "error"), 500)
    return CanonicalEvent(
        type=event_type,
        source="cursor",
        session_id=_session_id(payload),
        timestamp=str(
            payload.get("occurred_at") or payload.get("timestamp") or utc_now()
        ),
        **run_context(payload),
        turn_id=str(payload.get("generation_id") or ""),
        tool_name=tool_name,
        outcome=outcome,
        duration_ms=duration_ms(
            payload.get("duration_ms", payload.get("duration"))
        ),
        request=request,
        response=response,
        error=error,
        attributes=attributes,
        session={
            key: payload[key]
            for key in (
                "cursor_version",
                "model",
                "model_id",
                "model_params",
                "composer_mode",
                "is_background_agent",
            )
            if key in payload
        },
    ).validate()


def build_envelope(
    payload: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    """Compatibility wrapper retained for existing OTAS integrations."""

    return build_event_envelope(normalize_event(payload), config)


def enqueue_event(
    payload: dict[str, Any],
    config: dict[str, Any],
) -> Path:
    return enqueue_envelope(build_envelope(payload, config), config)


def default_hook_command() -> str:
    executable = shutil.which("otas")
    if executable:
        return f"{shlex.quote(executable)} hook --client cursor"
    return f"{shlex.quote(sys.executable)} -m otas_cli hook --client cursor"


def _is_otas_hook(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    command = str(entry.get("command", ""))
    return (
        "otas_bridge.py" in command
        or "otas cursor hook" in command
        or "-m otas_cli cursor hook" in command
        or "otas agent hook --platform cursor" in command
        or "-m otas_cli agent hook --platform cursor" in command
        or "otas hook --client cursor" in command
        or "-m otas_cli hook --client cursor" in command
    )


def install_hooks(
    project_root: str | Path | None = None,
    *,
    command: str | None = None,
) -> Path:
    root = resolve_project_root(project_root)
    path = root / ".cursor" / "hooks.json"
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"Invalid Cursor hook config at {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"Cursor hook config at {path} must be a JSON object")
    else:
        data = {}
    data["version"] = 1
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ConfigError(f"The hooks property in {path} must be a JSON object")
    hook_entry = {
        "command": command or default_hook_command(),
        "timeout": 2,
        "failClosed": False,
    }
    for event in SUPPORTED_EVENTS:
        current = hooks.get(event, [])
        if not isinstance(current, list):
            current = []
        cleaned = [entry for entry in current if not _is_otas_hook(entry)]
        if event in HOOK_EVENTS:
            cleaned.append(dict(hook_entry))
        if cleaned or event in hooks:
            hooks[event] = cleaned

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    return path


def hooks_installed(project_root: str | Path | None = None) -> bool:
    path = resolve_project_root(project_root) / ".cursor" / "hooks.json"
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    hooks = data.get("hooks", {}) if isinstance(data, dict) else {}
    return all(
        isinstance(hooks.get(event), list)
        and any(_is_otas_hook(entry) for entry in hooks[event])
        for event in HOOK_EVENTS
    )


def handle_hook(
    stream: TextIO = sys.stdin,
    *,
    project_root: str | Path | None = None,
) -> int:
    try:
        payload = json.load(stream)
        if not isinstance(payload, dict):
            raise ConfigError("Cursor hook input must be a JSON object")
        if not _event_name(payload):
            print("{}")
            return 0
        root = resolve_project_root(project_root or payload.get("cwd"))
        config = load_connection(root)
        enqueue_event(payload, config)
        start_background_drain(root)
    except Exception as exc:
        # Observability must never block the coding agent.
        print(f"OTAS Cursor hook: {exc}", file=sys.stderr)
    print("{}")
    return 0
