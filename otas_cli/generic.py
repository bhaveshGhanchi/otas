"""Generic canonical JSON adapter for unsupported agent clients."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from .config import ConfigError, load_connection, resolve_project_root
from .delivery import enqueue_event, start_background_drain
from .events import CanonicalEvent, canonical_event_from_dict


def normalize_event(
    payload: dict[str, Any],
    *,
    default_source: str = "generic",
) -> CanonicalEvent:
    return canonical_event_from_dict(payload, default_source=default_source)


def emit_event(
    payload: dict[str, Any],
    *,
    project_root: str | Path | None = None,
    default_source: str = "generic",
    background: bool = True,
) -> Path:
    event = normalize_event(payload, default_source=default_source)
    root = resolve_project_root(project_root)
    path = enqueue_event(event, load_connection(root))
    if background:
        start_background_drain(root)
    return path


def handle_hook(
    stream: TextIO = sys.stdin,
    *,
    project_root: str | Path | None = None,
    default_source: str = "generic",
) -> int:
    try:
        payload = json.load(stream)
        if not isinstance(payload, dict):
            raise ConfigError("Generic event input must be a JSON object")
        emit_event(
            payload,
            project_root=project_root,
            default_source=default_source,
        )
    except Exception as exc:
        # Generic hooks are observational and fail open by default.
        print(f"OTAS generic hook: {exc}", file=sys.stderr)
    print("{}")
    return 0
