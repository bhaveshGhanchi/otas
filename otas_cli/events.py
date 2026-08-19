"""Canonical OTAS event schema and privacy-aware wire translation."""

from __future__ import annotations

import json
import math
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from .config import ConfigError


EVENT_SCHEMA_V1 = "otas.event/v1"
EVENT_SCHEMA = "otas.event/v2"
ENVELOPE_SCHEMA_V1 = "otas.event-envelope/v1"
ENVELOPE_SCHEMA = "otas.event-envelope/v2"
EVENT_TYPE = re.compile(r"^[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)+$")
SECRET_PATTERNS = (
    re.compile(r"agent_[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)(authorization\s*[:=]\s*)(\S+)"),
    re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)(\S+)"),
    re.compile(r"(?i)(token\s*[:=]\s*)(\S+)"),
    re.compile(r"(?i)(password\s*[:=]\s*)(\S+)"),
    re.compile(r"(?i)(secret\s*[:=]\s*)(\S+)"),
)
SENSITIVE_KEY = re.compile(
    r"(?i)(authorization|cookie|password|secret|token|api[_-]?key|agent[_-]?key)"
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def duration_ms(value: Any) -> float:
    try:
        return max(float(value or 0), 0)
    except (TypeError, ValueError):
        return 0


@dataclass
class CanonicalEvent:
    """A normalized event emitted by any supported agent client."""

    type: str
    source: str
    session_id: str
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    timestamp: str = field(default_factory=utc_now)
    occurred_at: str = ""
    run_id: str = ""
    parent_event_id: str = ""
    handoff_id: str = ""
    attempt: int = 1
    sequence: int | None = None
    turn_id: str = ""
    tool_name: str = ""
    outcome: str = "success"
    duration_ms: float = 0
    request: Any = None
    response: Any = None
    error: str = ""
    attributes: dict[str, Any] = field(default_factory=dict)
    session: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> "CanonicalEvent":
        if not EVENT_TYPE.fullmatch(self.type):
            raise ConfigError(
                "Canonical event type must contain dot-separated lowercase names"
            )
        if not self.source.strip():
            raise ConfigError("Canonical event source is required")
        if not self.session_id.strip():
            raise ConfigError("Canonical event session_id is required")
        try:
            self.event_id = str(uuid.UUID(str(self.event_id)))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ConfigError("Canonical event event_id must be a UUID") from exc
        for field_name in ("run_id", "parent_event_id", "handoff_id"):
            value = getattr(self, field_name)
            if not value:
                continue
            try:
                setattr(self, field_name, str(uuid.UUID(str(value))))
            except (ValueError, TypeError, AttributeError) as exc:
                raise ConfigError(
                    f"Canonical event {field_name} must be a UUID"
                ) from exc
        self.occurred_at = str(self.occurred_at or self.timestamp or utc_now())
        self.timestamp = self.occurred_at
        try:
            self.attempt = max(int(self.attempt), 1)
        except (TypeError, ValueError) as exc:
            raise ConfigError("Canonical event attempt must be an integer") from exc
        if self.sequence in (None, ""):
            self.sequence = None
        else:
            try:
                parsed_sequence = int(self.sequence)
            except (TypeError, ValueError) as exc:
                raise ConfigError("Canonical event sequence must be an integer") from exc
            self.sequence = parsed_sequence if parsed_sequence > 0 else None
        self.duration_ms = duration_ms(self.duration_ms)
        if self.outcome not in {"success", "failure", "cancelled", "unknown"}:
            raise ConfigError(
                "Canonical event outcome must be success, failure, cancelled, or unknown"
            )
        return self

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["schema"] = EVENT_SCHEMA
        value["id"] = self.event_id
        if self.sequence is None:
            value.pop("sequence", None)
        return value


def _integer_context(value: Any, default: int, minimum: int) -> int:
    try:
        return max(int(value), minimum)
    except (TypeError, ValueError):
        return default


def _optional_positive_integer(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def run_context(
    payload: dict[str, Any],
    environment: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Read explicit OTAS lineage from a hook payload, then the environment."""

    import os

    env = os.environ if environment is None else environment
    nested = payload.get("run_context")
    context = nested if isinstance(nested, dict) else {}

    def first(field: str, env_name: str, default: Any = "") -> Any:
        for value in (
            payload.get(field),
            context.get(field),
            env.get(env_name),
        ):
            if value is not None and value != "":
                return value
        return default

    return {
        "run_id": str(first("run_id", "OTAS_RUN_ID") or ""),
        "parent_event_id": str(
            first("parent_event_id", "OTAS_PARENT_EVENT_ID") or ""
        ),
        "handoff_id": str(first("handoff_id", "OTAS_HANDOFF_ID") or ""),
        "attempt": _integer_context(
            first("attempt", "OTAS_ATTEMPT", 1),
            1,
            1,
        ),
        "sequence": _optional_positive_integer(
            first("sequence", "OTAS_SEQUENCE", None)
        ),
    }


def redact(value: Any, agent_key: str, max_chars: int | None = 1_000) -> str:
    text = str(value or "")
    if agent_key:
        text = text.replace(agent_key, "[REDACTED]")
    for pattern in SECRET_PATTERNS:
        if pattern.groups >= 2:
            text = pattern.sub(r"\1[REDACTED]", text)
        else:
            text = pattern.sub("[REDACTED]", text)
    if max_chars is not None and len(text) > max_chars:
        omitted = len(text) - max_chars
        return f"{text[:max_chars]}\n… [truncated {omitted} characters]"
    return text


def sanitize(value: Any, agent_key: str) -> Any:
    if isinstance(value, dict):
        return {
            str(key): (
                "[REDACTED]"
                if SENSITIVE_KEY.search(str(key))
                else sanitize(item, agent_key)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize(item, agent_key) for item in value]
    if isinstance(value, str):
        return redact(value, agent_key, max_chars=None)
    return value


def _content_text(value: Any, config: dict[str, Any]) -> tuple[str, int, bool]:
    if value is None:
        return "", 0, False
    sanitized = sanitize(value, config["agent_key"])
    if isinstance(sanitized, str):
        text = sanitized
    else:
        try:
            text = json.dumps(sanitized, indent=2, default=str)
        except (TypeError, ValueError):
            text = str(sanitized)
    max_chars = config["max_content_chars"]
    return (
        redact(text, config["agent_key"], max_chars=max_chars),
        len(text),
        len(text) > max_chars,
    )


def _capture_content(event: CanonicalEvent, config: dict[str, Any]) -> bool:
    if config["capture"] == "full":
        return True
    if config["capture"] == "tools":
        return event.type.startswith(("tool.", "file."))
    return False


def _token_usage(event: CanonicalEvent) -> dict[str, Any] | None:
    """Normalize explicitly supplied usage without estimating or retaining secrets."""

    supplied = event.attributes.get("token_usage")
    if not isinstance(supplied, dict):
        return None

    aliases = {
        "input_tokens": "input_tokens",
        "prompt_tokens": "input_tokens",
        "input_tokens_estimated": "input_tokens",
        "output_tokens": "output_tokens",
        "completion_tokens": "output_tokens",
        "output_tokens_estimated": "output_tokens",
        "reasoning_tokens": "reasoning_tokens",
        "reasoning_tokens_estimated": "reasoning_tokens",
        "total_tokens": "total_tokens",
        "total_tokens_estimated": "total_tokens",
    }
    normalized: dict[str, Any] = {}
    estimated = str(supplied.get("source") or "").lower() == "estimated"
    for input_name, output_name in aliases.items():
        if input_name not in supplied:
            continue
        value = supplied[input_name]
        if isinstance(value, bool):
            continue
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(numeric) or numeric < 0:
            continue
        normalized[output_name] = int(numeric) if numeric.is_integer() else numeric
        estimated = estimated or input_name.endswith("_estimated")
    if not normalized:
        return None
    return {
        "source": "estimated" if estimated else "reported",
        **normalized,
    }


def _wire_details(event: CanonicalEvent) -> tuple[str, str, int]:
    method = {
        "session.start": "START",
        "session.end": "END",
        "turn.prompt": "PROMPT",
        "turn.response": "RESPONSE",
        "turn.failed": "RESPONSE",
        "turn.completed": "RESPONSE",
        "reasoning.completed": "REASONING",
        "tool.completed": "SHELL"
        if event.tool_name.lower() in {"bash", "shell"}
        else "TOOL",
        "tool.failed": "SHELL"
        if event.tool_name.lower() in {"bash", "shell"}
        else "TOOL",
    }.get(event.type, str(event.attributes.get("method") or "EVENT").upper())
    if event.outcome == "cancelled":
        status_code = 499
    elif event.outcome == "failure":
        status_code = int(event.attributes.get("status_code") or 500)
    else:
        status_code = int(event.attributes.get("status_code") or 200)
    if event.type == "session.start" and "status_code" not in event.attributes:
        status_code = 201
    path_part = event.tool_name if event.type.startswith("tool.") else event.type
    path_part = re.sub(r"[^A-Za-z0-9._-]+", "-", path_part or "event")
    return f"{event.source}/{path_part}", method, status_code


def build_event_envelope(
    event: CanonicalEvent,
    config: dict[str, Any],
) -> dict[str, Any]:
    """Build the canonical spooled envelope and legacy OTAS API body."""

    event.validate()
    content_allowed = _capture_content(event, config)
    request_body, request_chars, request_truncated = _content_text(
        event.request if content_allowed else None,
        config,
    )
    response_body, response_chars, response_truncated = _content_text(
        event.response if content_allowed else None,
        config,
    )
    safe_attributes = sanitize(event.attributes, config["agent_key"])
    safe_attributes.pop("token_usage", None)
    safe_session = sanitize(event.session, config["agent_key"])
    path, method, status_code = _wire_details(event)
    token_usage = _token_usage(event)
    if token_usage is not None:
        safe_attributes["token_usage"] = token_usage
    canonical = {
        "schema": EVENT_SCHEMA,
        "id": event.event_id,
        "event_id": event.event_id,
        "run_id": event.run_id,
        "parent_event_id": event.parent_event_id,
        "handoff_id": event.handoff_id,
        "attempt": event.attempt,
        "occurred_at": event.occurred_at,
        "timestamp": event.timestamp,
        "type": event.type,
        "source": event.source,
        "session_id": event.session_id,
        "turn_id": event.turn_id,
        "tool_name": event.tool_name,
        "outcome": event.outcome,
        "duration_ms": event.duration_ms,
        "content": {
            "request": request_body,
            "response": response_body,
        },
        "error": redact(event.error, config["agent_key"], config["max_content_chars"]),
        "attributes": safe_attributes,
    }
    if event.sequence is not None:
        canonical["sequence"] = event.sequence
    metadata = {
        **safe_attributes,
        "schema": EVENT_SCHEMA,
        "source": event.source,
        "session_id": event.session_id,
        "turn_id": event.turn_id,
        "tool_name": event.tool_name,
        "outcome": event.outcome,
        "timestamp": event.timestamp,
        "occurred_at": event.occurred_at,
        "run_id": event.run_id,
        "parent_event_id": event.parent_event_id,
        "handoff_id": event.handoff_id,
        "attempt": event.attempt,
    }
    if event.sequence is not None:
        metadata["sequence"] = event.sequence
    custom_properties = {
        "event_type": event.type,
        "content_capture": {
            "mode": config["capture"],
            "request_truncated": request_truncated,
            "response_truncated": response_truncated,
            "max_content_chars": config["max_content_chars"],
            "secrets_redacted": True,
        },
    }
    if token_usage is not None:
        custom_properties["token_usage"] = token_usage
    return {
        "schema": ENVELOPE_SCHEMA,
        "version": 2,
        "event": canonical,
        "project_root": str(config["project_root"]),
        "conversation_id": event.session_id,
        "session_metadata": {
            "source": event.source,
            "session_id": event.session_id,
            **safe_session,
            "agent_run_id": event.run_id,
            "handoff_id": event.handoff_id,
            "attempt": event.attempt,
        },
        "end_session": event.type == "session.end",
        "attempts": 0,
        "next_attempt_at": 0,
        "body": {
            "event_id": event.event_id,
            "path": path,
            "method": method,
            "status_code": status_code,
            "latency_ms": event.duration_ms,
            "request_size_bytes": len(request_body.encode("utf-8")),
            "response_size_bytes": len(response_body.encode("utf-8")),
            "request_body": request_body,
            "response_body": response_body,
            "request_content_type": str(
                event.attributes.get("request_content_type") or "application/json"
            ),
            "response_content_type": str(
                event.attributes.get("response_content_type") or "application/json"
            ),
            "custom_properties": custom_properties,
            "error": canonical["error"],
            "metadata": metadata,
        },
    }


def canonical_event_from_dict(
    payload: dict[str, Any],
    *,
    default_source: str = "generic",
) -> CanonicalEvent:
    """Validate a generic canonical event or event-envelope mapping."""

    value = payload.get("event", payload)
    if not isinstance(value, dict):
        raise ConfigError("Canonical event input must be a JSON object")
    if "event" not in payload and payload.get("body") and not value.get("type"):
        body = payload.get("body", {})
        metadata = body.get("metadata", {}) if isinstance(body, dict) else {}
        if not isinstance(metadata, dict):
            metadata = {}
        value = {
            "event_id": body.get("event_id"),
            "event_type": metadata.get("event_type", "legacy.event"),
            "source": metadata.get("source", "legacy"),
            "session_id": payload.get("conversation_id"),
            "timestamp": metadata.get("timestamp"),
            "duration_ms": body.get("latency_ms"),
            "outcome": metadata.get("outcome", "success"),
            "request": body.get("request_body"),
            "response": body.get("response_body"),
            "error": body.get("error"),
            "metadata": metadata,
        }
    content = value.get("content", {})
    if not isinstance(content, dict):
        content = {}
    event_type = value.get("type") or value.get("event_type")
    session_id = (
        value.get("session_id")
        or value.get("conversation_id")
        or value.get("thread_id")
    )
    if not event_type:
        raise ConfigError("Canonical event type is required")
    if not session_id:
        raise ConfigError("Canonical event session_id is required")
    attributes = value.get("attributes", value.get("metadata", {}))
    session = value.get("session", value.get("session_metadata", {}))
    context = run_context(value)
    occurred_at = value.get("occurred_at") or value.get("timestamp") or utc_now()
    event = CanonicalEvent(
        type=str(event_type),
        source=str(value.get("source") or default_source),
        session_id=str(session_id),
        event_id=str(value.get("id") or value.get("event_id") or uuid.uuid4()),
        timestamp=str(occurred_at),
        occurred_at=str(occurred_at),
        **context,
        turn_id=str(value.get("turn_id") or ""),
        tool_name=str(value.get("tool_name") or value.get("tool") or ""),
        outcome=str(value.get("outcome") or "success").lower(),
        duration_ms=duration_ms(value.get("duration_ms")),
        request=value.get("request", content.get("request")),
        response=value.get("response", content.get("response")),
        error=str(value.get("error") or ""),
        attributes=attributes if isinstance(attributes, dict) else {},
        session=session if isinstance(session, dict) else {},
    )
    return event.validate()
