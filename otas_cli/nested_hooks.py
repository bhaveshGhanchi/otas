"""Merge-safe helpers for Claude/Codex nested hook configuration."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .config import ConfigError


def _is_otas_handler(handler: Any, client: str) -> bool:
    if not isinstance(handler, dict):
        return False
    command = str(handler.get("command") or "")
    return (
        f"otas hook --client {client}" in command
        or f"-m otas_cli hook --client {client}" in command
        or f"otas {client} hook" in command
        or f"otas agent hook --platform {client}" in command
        or f"-m otas_cli agent hook --platform {client}" in command
    )


def install_nested_hooks(
    path: Path,
    *,
    client: str,
    events: tuple[str, ...],
    command: str,
) -> Path:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"Invalid {client} hook config at {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"{client} hook config at {path} must be a JSON object")
    else:
        data = {}
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ConfigError(f"The hooks property in {path} must be a JSON object")

    for event in events:
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            groups = []
        cleaned: list[Any] = []
        for group in groups:
            if not isinstance(group, dict):
                cleaned.append(group)
                continue
            handlers = group.get("hooks", [])
            if not isinstance(handlers, list):
                cleaned.append(group)
                continue
            remaining = [
                handler
                for handler in handlers
                if not _is_otas_handler(handler, client)
            ]
            if remaining:
                updated = dict(group)
                updated["hooks"] = remaining
                cleaned.append(updated)
        cleaned.append(
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": command,
                        "timeout": 2,
                    }
                ]
            }
        )
        hooks[event] = cleaned

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    return path


def nested_hooks_installed(
    path: Path,
    *,
    client: str,
    events: tuple[str, ...],
) -> bool:
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    hooks = data.get("hooks", {}) if isinstance(data, dict) else {}
    if not isinstance(hooks, dict):
        return False
    for event in events:
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            return False
        found = False
        for group in groups:
            handlers = group.get("hooks", []) if isinstance(group, dict) else []
            if isinstance(handlers, list) and any(
                _is_otas_handler(handler, client) for handler in handlers
            ):
                found = True
                break
        if not found:
            return False
    return True
