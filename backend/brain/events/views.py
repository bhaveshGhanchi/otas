import json
import logging
import math
import re
import uuid
from celery.exceptions import CeleryError
from django.http import JsonResponse
from django.db.models import Count
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from datetime import datetime, timedelta
from kombu.exceptions import OperationalError as BrokerOperationalError

from decorators import agent_user_auth_required, user_project_auth_required
from .models import BackendEvent
from .tasks import persist_backend_event
from .tracing import current_trace_ids, ingest_span
from .utils import (
    Percentile,
    build_agent_event_kwargs,
    build_event_kwargs,
    validate_agent_key,
    validate_agent_run_access,
    validate_agent_session_token,
    verify_sdk_key,
)

logger = logging.getLogger(__name__)

REQUIRED_FIELDS = ['path', 'method', 'status_code', 'latency_ms']

OPTIONAL_FIELDS = [
    'request_size_bytes', 'response_size_bytes',
    'request_headers', 'request_body', 'query_params', 'post_data',
    'response_headers', 'response_body',
    'request_content_type', 'response_content_type',
    'custom_properties', 'error', 'metadata',
]

CANONICAL_EVENT_SCHEMA = "otas.event/v2"
CANONICAL_EVENT_TYPE = re.compile(
    r"^[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)+$"
)
CANONICAL_OUTCOMES = {"success", "failure", "cancelled", "unknown"}


class CanonicalEventValidationError(ValueError):
    def __init__(self, status_description, *, field=None):
        self.status_description = status_description
        self.field = field
        super().__init__(status_description)


def _canonical_uuid(value, field, *, required=False):
    if value in (None, ""):
        if required:
            raise CanonicalEventValidationError(
                "missing_required_fields",
                field=field,
            )
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise CanonicalEventValidationError(
            f"invalid_{field}",
            field=field,
        ) from exc


def _canonical_positive_integer(value, field):
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise CanonicalEventValidationError(f"invalid_{field}", field=field)
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise CanonicalEventValidationError(
            f"invalid_{field}",
            field=field,
        ) from exc
    if parsed < 1 or str(parsed) != str(value).strip():
        raise CanonicalEventValidationError(f"invalid_{field}", field=field)
    return parsed


def _canonical_nonnegative_integer(value, field, *, default=0):
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        raise CanonicalEventValidationError(f"invalid_{field}", field=field)
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise CanonicalEventValidationError(
            f"invalid_{field}",
            field=field,
        ) from exc
    if parsed < 0 or str(parsed) != str(value).strip():
        raise CanonicalEventValidationError(f"invalid_{field}", field=field)
    return parsed


def _canonical_float(value, field, *, default=0.0):
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        raise CanonicalEventValidationError(f"invalid_{field}", field=field)
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise CanonicalEventValidationError(
            f"invalid_{field}",
            field=field,
        ) from exc
    if parsed < 0 or not math.isfinite(parsed):
        raise CanonicalEventValidationError(f"invalid_{field}", field=field)
    return parsed


def _canonical_occurred_at(body):
    value = body.get("occurred_at") or body.get("timestamp")
    if not isinstance(value, str) or not value.strip():
        raise CanonicalEventValidationError(
            "missing_required_fields",
            field="occurred_at",
        )
    occurred_at = parse_datetime(value)
    if occurred_at is None or timezone.is_naive(occurred_at):
        raise CanonicalEventValidationError(
            "invalid_occurred_at",
            field="occurred_at",
        )
    return occurred_at


def _canonical_text(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise CanonicalEventValidationError("invalid_content") from exc


def _require_scope_match(payload_value, authenticated_value, description):
    if payload_value in (None, ""):
        return
    if authenticated_value in (None, "") or str(payload_value) != str(authenticated_value):
        raise CanonicalEventValidationError(description)


def _build_canonical_event_kwargs(body, auth_data, token_data):
    """Validate an ``otas.event/v2`` event and adapt it to BackendEvent."""
    if not isinstance(body, dict):
        raise CanonicalEventValidationError("invalid_event")
    if body.get("schema") != CANONICAL_EVENT_SCHEMA:
        raise CanonicalEventValidationError("unsupported_event_schema", field="schema")

    event_id = _canonical_uuid(
        body.get("event_id") or body.get("id"),
        "event_id",
        required=True,
    )
    event_type = body.get("type") or body.get("event_type")
    if not isinstance(event_type, str) or not CANONICAL_EVENT_TYPE.fullmatch(event_type):
        raise CanonicalEventValidationError("invalid_event_type", field="type")
    source = body.get("source")
    if not isinstance(source, str) or not source.strip():
        raise CanonicalEventValidationError(
            "missing_required_fields",
            field="source",
        )

    content = body.get("content", {})
    attributes = body.get("attributes", {})
    if not isinstance(content, dict):
        raise CanonicalEventValidationError("invalid_content", field="content")
    if not isinstance(attributes, dict):
        raise CanonicalEventValidationError("invalid_attributes", field="attributes")

    outcome = str(body.get("outcome") or "unknown").lower()
    if outcome not in CANONICAL_OUTCOMES:
        raise CanonicalEventValidationError("invalid_outcome", field="outcome")

    authenticated_agent_id = auth_data.get("agent_id")
    authenticated_project_id = auth_data.get("project_id")
    token_agent_id = token_data.get("agent_id")
    token_session_id = token_data.get("agent_session_id")
    token_project_id = token_data.get("project_id")

    _require_scope_match(
        token_agent_id,
        authenticated_agent_id,
        "session_agent_mismatch",
    )
    _require_scope_match(
        token_project_id,
        authenticated_project_id,
        "session_project_mismatch",
    )
    _require_scope_match(
        body.get("agent_id"),
        authenticated_agent_id,
        "payload_agent_mismatch",
    )
    _require_scope_match(
        body.get("project_id"),
        authenticated_project_id,
        "payload_project_mismatch",
    )
    _require_scope_match(
        body.get("agent_session_id") or body.get("session_id"),
        token_session_id,
        "payload_session_mismatch",
    )

    token_run_id = _canonical_uuid(
        token_data.get("agent_run_id"),
        "agent_run_id",
    )
    payload_run_id = _canonical_uuid(
        body.get("agent_run_id") or body.get("run_id"),
        "agent_run_id",
    )
    if payload_run_id is not None and payload_run_id != token_run_id:
        raise CanonicalEventValidationError("payload_run_mismatch")

    token_handoff_id = _canonical_uuid(
        token_data.get("handoff_id"),
        "handoff_id",
    )
    payload_handoff_id = _canonical_uuid(
        body.get("handoff_id"),
        "handoff_id",
    )
    if payload_handoff_id is not None and payload_handoff_id != token_handoff_id:
        raise CanonicalEventValidationError("payload_handoff_mismatch")

    parent_event_id = _canonical_uuid(
        body.get("parent_event_id"),
        "parent_event_id",
    )
    attempt = _canonical_positive_integer(body.get("attempt"), "attempt")
    sequence = _canonical_positive_integer(body.get("sequence"), "sequence")
    occurred_at = _canonical_occurred_at(body)
    latency_ms = _canonical_float(
        body.get("duration_ms", attributes.get("latency_ms")),
        "duration_ms",
    )

    method = str(attributes.get("method") or body.get("method") or "EVENT").upper()
    if not method or len(method) > 20:
        raise CanonicalEventValidationError("invalid_method", field="method")
    path = attributes.get("path") or body.get("path") or f"{source}/{event_type}"
    if not isinstance(path, str) or not path:
        raise CanonicalEventValidationError("invalid_path", field="path")

    default_status = {
        "failure": 500,
        "cancelled": 499,
    }.get(outcome, 200)
    status_code = _canonical_positive_integer(
        attributes.get("status_code", body.get("status_code", default_status)),
        "status_code",
    )

    request_body = _canonical_text(content.get("request"))
    response_body = _canonical_text(content.get("response"))
    error = _canonical_text(body.get("error"))
    metadata = {
        "schema": CANONICAL_EVENT_SCHEMA,
        "source": source,
        "occurred_at": occurred_at.isoformat(),
    }
    for field in ("turn_id", "tool_name"):
        if body.get(field) not in (None, ""):
            metadata[field] = body[field]

    event_kwargs = {
        "event_id": str(event_id),
        "event_time": occurred_at,
        "project_id": str(authenticated_project_id),
        "agent_id": str(authenticated_agent_id),
        "agent_session_id": str(token_session_id),
        "agent_run_id": str(token_run_id) if token_run_id else None,
        "handoff_id": str(token_handoff_id) if token_handoff_id else None,
        "parent_event_id": str(parent_event_id) if parent_event_id else None,
        "event_type": event_type,
        "outcome": outcome,
        "attempt": attempt,
        "sequence": sequence,
        "path": path,
        "method": method,
        "status_code": status_code,
        "latency_ms": latency_ms,
        "request_size_bytes": _canonical_nonnegative_integer(
            attributes.get("request_size_bytes"),
            "request_size_bytes",
            default=len((request_body or "").encode("utf-8")),
        ),
        "response_size_bytes": _canonical_nonnegative_integer(
            attributes.get("response_size_bytes"),
            "response_size_bytes",
            default=len((response_body or "").encode("utf-8")),
        ),
        "request_body": request_body,
        "response_body": response_body,
        "request_content_type": attributes.get("request_content_type"),
        "response_content_type": attributes.get("response_content_type"),
        "custom_properties": attributes,
        "error": error,
        "metadata": metadata,
    }
    _attach_body_trace_ids(event_kwargs, body, attributes)
    return event_kwargs


def _attach_body_trace_ids(event_kwargs, body, attributes):
    trace_id, span_id = current_trace_ids()
    event_kwargs["trace_id"] = (
        trace_id or body.get("trace_id") or attributes.get("trace_id")
    )
    event_kwargs["span_id"] = (
        span_id or body.get("span_id") or attributes.get("span_id")
    )


def _event_id_from_body(body):
    """Use a client event ID when supplied so retries stay idempotent."""
    event_id = body.get("event_id")
    if event_id in (None, ""):
        return uuid.uuid4()
    return uuid.UUID(str(event_id))


def _queue_or_save_event(event_kwargs):
    """
    Enqueue an event through Redis, falling back to a direct database write.

    Broker retries are disabled here so an unavailable Redis instance does not
    stall the request. Celery retries transient database failures in the worker.
    """
    try:
        task = persist_backend_event.apply_async(
            args=[event_kwargs],
            retry=False,
        )
        return {
            "persistence": "redis_celery",
            "task_id": task.id,
            "http_status": 202,
            "status_description": "event_queued",
        }
    except (BrokerOperationalError, CeleryError):
        logger.exception(
            "Redis/Celery unavailable; saving event synchronously",
            extra={"event_id": event_kwargs["event_id"]},
        )
        fallback_kwargs = dict(event_kwargs)
        event_id = fallback_kwargs.pop("event_id")
        BackendEvent.objects.get_or_create(
            event_id=event_id,
            defaults=fallback_kwargs,
        )
        return {
            "persistence": "postgres_sync_fallback",
            "task_id": None,
            "http_status": 201,
            "status_description": "event_captured",
        }


def _event_response(event_kwargs, queue_result):
    return JsonResponse(
        {
            "status": 1,
            "status_description": queue_result["status_description"],
            "response": {
                "event_id": str(event_kwargs["event_id"]),
                "trace_id": event_kwargs.get("trace_id"),
                "span_id": event_kwargs.get("span_id"),
                "agent_run_id": event_kwargs.get("agent_run_id"),
                "persistence": queue_result["persistence"],
                "task_id": queue_result["task_id"],
            },
        },
        status=queue_result["http_status"],
    )


@method_decorator(csrf_exempt, name='dispatch')
class BackendEventCaptureView(View):

    def post(self, request, *args, **kwargs):

        sdk_key = request.headers.get('X-OTAS-SDK-KEY')
        if not sdk_key:
            return JsonResponse({
                'status': 0,
                'status_description': 'missing_sdk_key',
            }, status=401)

        project_info = verify_sdk_key(sdk_key)
        if not project_info:
            return JsonResponse({
                'status': 0,
                'status_description': 'invalid_sdk_key',
            }, status=401)

        token = request.headers.get('X-OTAS-AGENT-SESSION-TOKEN')
        if not token:
            return JsonResponse({
                'status': 0,
                'status_description': 'missing_agent_session_token',
            }, status=401)

        token_data = validate_agent_session_token(token)
        if not token_data:
            return JsonResponse({
                'status': 0,
                'status_description': 'invalid_or_expired_token',
            }, status=401)

        try:
            body = json.loads(request.body or '{}')
        except json.JSONDecodeError:
            return JsonResponse({
                'status': 0,
                'status_description': 'invalid_json',
            }, status=400)

        missing = [f for f in REQUIRED_FIELDS if f not in body]
        if missing:
            return JsonResponse({
                'status': 0,
                'status_description': 'missing_required_fields',
                'missing_fields': missing,
            }, status=400)

        try:
            event_id = _event_id_from_body(body)
        except (ValueError, TypeError, AttributeError):
            return JsonResponse({
                'status': 0,
                'status_description': 'invalid_event_id',
            }, status=400)

        try:
            with ingest_span(
                request,
                "otas.ingest.sdk_event",
                {
                    "otas.project_id": project_info.get("id"),
                    "otas.agent_id": token_data.get("agent_id"),
                    "http.route": body.get("path"),
                    "http.request.method": body.get("method"),
                },
            ):
                event_kwargs = build_event_kwargs(
                    token_data,
                    project_info,
                    body,
                    OPTIONAL_FIELDS,
                    event_id=event_id,
                )
                queue_result = _queue_or_save_event(event_kwargs)
            return _event_response(event_kwargs, queue_result)
        except Exception:
            logger.exception('Event capture failed')
            return JsonResponse({
                'status': 0,
                'status_description': 'event_capture_failed',
            }, status=500)


@method_decorator(csrf_exempt, name="dispatch")
class CanonicalEventCaptureView(View):
    """Ingest one authenticated canonical ``otas.event/v2`` event."""

    def post(self, request, *args, **kwargs):
        agent_key = request.headers.get("X-OTAS-AGENT-KEY")
        if not agent_key:
            return JsonResponse(
                {"status": 0, "status_description": "missing_agent_key"},
                status=401,
            )
        auth_data = validate_agent_key(agent_key)
        if not auth_data:
            return JsonResponse(
                {
                    "status": 0,
                    "status_description": "invalid_or_expired_agent_key",
                },
                status=401,
            )

        token = request.headers.get("X-OTAS-AGENT-SESSION-TOKEN")
        if not token:
            return JsonResponse(
                {
                    "status": 0,
                    "status_description": "missing_agent_session_token",
                },
                status=401,
            )
        token_data = validate_agent_session_token(token)
        if not token_data:
            return JsonResponse(
                {"status": 0, "status_description": "invalid_or_expired_token"},
                status=401,
            )

        try:
            body = json.loads(request.body or "{}")
        except json.JSONDecodeError:
            return JsonResponse(
                {"status": 0, "status_description": "invalid_json"},
                status=400,
            )

        try:
            with ingest_span(
                request,
                "otas.ingest.canonical_event",
                {
                    "otas.project_id": auth_data.get("project_id"),
                    "otas.agent_id": auth_data.get("agent_id"),
                    "otas.agent_run_id": token_data.get("agent_run_id"),
                    "otas.event_type": (
                        body.get("type") if isinstance(body, dict) else None
                    ),
                },
            ):
                event_kwargs = _build_canonical_event_kwargs(
                    body,
                    auth_data,
                    token_data,
                )
                queue_result = _queue_or_save_event(event_kwargs)
            return _event_response(event_kwargs, queue_result)
        except CanonicalEventValidationError as exc:
            response = {
                "status": 0,
                "status_description": exc.status_description,
            }
            if exc.field:
                response["field"] = exc.field
                if exc.status_description == "missing_required_fields":
                    response["missing_fields"] = [exc.field]
            mismatch = exc.status_description.endswith("_mismatch")
            return JsonResponse(response, status=403 if mismatch else 400)
        except Exception:
            logger.exception("Canonical event capture failed")
            return JsonResponse(
                {"status": 0, "status_description": "event_capture_failed"},
                status=500,
            )


@method_decorator(csrf_exempt, name='dispatch')
class AgentEventCaptureView(View):
    """
    OTAS-37: Agent Log API endpoint.
    Agents use this endpoint to send logs/events directly with agent key authentication.
    
    POST /api/v1/backend/log/agent/
    Headers: X-OTAS-AGENT-KEY, X-OTAS-AGENT-SESSION-TOKEN
    """

    def post(self, request, *args, **kwargs):
        agent_key = request.headers.get('X-OTAS-AGENT-KEY')
        if not agent_key:
            return JsonResponse({
                'status': 0,
                'status_description': 'missing_agent_key',
            }, status=401)

        auth_data = validate_agent_key(agent_key)
        if not auth_data:
            return JsonResponse({
                'status': 0,
                'status_description': 'invalid_or_expired_agent_key',
            }, status=401)

        token = request.headers.get('X-OTAS-AGENT-SESSION-TOKEN')
        if not token:
            return JsonResponse({
                'status': 0,
                'status_description': 'missing_agent_session_token',
            }, status=401)

        token_data = validate_agent_session_token(token)
        if not token_data:
            return JsonResponse({
                'status': 0,
                'status_description': 'invalid_or_expired_token',
            }, status=401)

        if str(token_data['agent_id']) != str(auth_data['agent_id']):
            return JsonResponse({
                'status': 0,
                'status_description': 'session_agent_mismatch',
            }, status=403)

        try:
            body = json.loads(request.body or '{}')
        except json.JSONDecodeError:
            return JsonResponse({
                'status': 0,
                'status_description': 'invalid_json',
            }, status=400)

        missing = [f for f in REQUIRED_FIELDS if f not in body]
        if missing:
            return JsonResponse({
                'status': 0,
                'status_description': 'missing_required_fields',
                'missing_fields': missing,
            }, status=400)

        try:
            event_id = _event_id_from_body(body)
        except (ValueError, TypeError, AttributeError):
            return JsonResponse({
                'status': 0,
                'status_description': 'invalid_event_id',
            }, status=400)

        try:
            with ingest_span(
                request,
                "otas.ingest.agent_event",
                {
                    "otas.project_id": auth_data.get("project_id"),
                    "otas.agent_id": auth_data.get("agent_id"),
                    "http.route": body.get("path"),
                    "http.request.method": body.get("method"),
                },
            ):
                event_kwargs = build_agent_event_kwargs(
                    auth_data,
                    body,
                    OPTIONAL_FIELDS,
                    agent_session_id=token_data['agent_session_id'],
                    event_id=event_id,
                )
                queue_result = _queue_or_save_event(event_kwargs)
            return _event_response(event_kwargs, queue_result)
        except Exception:
            logger.exception('Agent log capture failed')
            return JsonResponse({
                'status': 0,
                'status_description': 'event_capture_failed',
            }, status=500)


@method_decorator(agent_user_auth_required, name="dispatch")
class AgentPathTimeseriesView(View):
    """
    GET /api/v1/agent/path-timeseries/

    Returns a time-series breakdown of event counts grouped by path for a
    specific agent over a given date range. Intended for rendering line graphs
    showing traffic per endpoint over time.

    Authentication:
        Requires the following headers, validated via agent_user_auth_required:
            X-OTAS-USER-TOKEN  : JWT token identifying the user
            X-OTAS-AGENT-ID    : UUID of the agent
            X-OTAS-PROJECT-ID  : UUID of the project the agent belongs to

    Query Parameters:
        start_date (str): Start of the date range in YYYY-MM-DD format (inclusive).
        end_date   (str): End of the date range in YYYY-MM-DD format (inclusive).

    Success Response (200):
        {
            "status": 1,
            "agent_id": "<agent_uuid>",
            "project_id": "<project_uuid>",
            "paths": [
                {
                    "path": "/example/api/",
                    "data": [
                        { "date": "2026-03-01", "count": 10 },
                        { "date": "2026-03-02", "count": 7 }
                    ]
                }
            ]
        }

        Notes:
            - Only dates that have at least one event are included (no zero-fill).
            - Paths are ordered alphabetically.
            - Dates within each path are ordered ascending.

    Error Responses:
        400 - missing_dates        : start_date or end_date not provided.
        400 - invalid_date_format  : Dates are not in YYYY-MM-DD format.
        400 - invalid_date_range   : start_date is after end_date.
        401 - missing_user_token   : X-OTAS-USER-TOKEN header is absent.
        400 - missing_agent_id     : X-OTAS-AGENT-ID header is absent.
        400 - missing_project_id   : X-OTAS-PROJECT-ID header is absent.
        403 - forbidden            : User does not have access to the project.
        404 - agent_not_found      : Agent does not exist or is inactive.
        503 - auth_service_timeout : UASAM auth service did not respond in time.
        503 - auth_service_error   : UASAM auth service is unreachable.
        500 - server_error         : Unexpected internal error.
    """

    def get(self, request):
        try:
            agent_id = request.auth_agent_id
            start_date = request.GET.get("start_date")
            end_date = request.GET.get("end_date")

            if not start_date or not end_date:
                return JsonResponse(
                    {"status": 0, "status_description": "start_date and end_date are required"},
                    status=400,
                )

            try:
                start = datetime.strptime(start_date, "%Y-%m-%d").date()
                end = datetime.strptime(end_date, "%Y-%m-%d").date()
            except ValueError:
                return JsonResponse(
                    {"status": 0, "status_description": "dates must be in YYYY-MM-DD format"},
                    status=400,
                )

            if start > end:
                return JsonResponse(
                    {"status": 0, "status_description": "start_date must be before or equal to end_date"},
                    status=400,
                )

            qs = (
                BackendEvent.objects.filter(
                    agent_id=agent_id,
                    event_date__gte=start,
                    event_date__lte=end,
                )
                .values("path", "event_date")
                .annotate(count=Count("event_id"))
                .order_by("path", "event_date")
            )

            path_map = {}
            for row in qs:
                path = row["path"]
                if path not in path_map:
                    path_map[path] = []
                path_map[path].append({
                    "date": row["event_date"].isoformat(),
                    "count": row["count"],
                })

            result = [
                {"path": path, "data": data}
                for path, data in path_map.items()
            ]

            return JsonResponse(
                {
                    "status": 1,
                    "agent_id": agent_id,
                    "project_id": request.auth_project_id,
                    "paths": result,
                },
                status=200,
            )

        except Exception:
            logger.exception("AgentPathTimeseriesView failed")
            return JsonResponse({"status": 0, "status_description": "server_error"}, status=500)


def _serialize_backend_event(ev: BackendEvent) -> dict:
    return {
        "event_id": str(ev.event_id),
        "event_time": ev.event_time.isoformat(),
        "occurred_at": ev.event_time.isoformat(),
        "event_date": ev.event_date.isoformat() if ev.event_date else None,
        "project_id": ev.project_id,
        "agent_id": ev.agent_id,
        "agent_session_id": ev.agent_session_id,
        "agent_run_id": str(ev.agent_run_id) if ev.agent_run_id else None,
        "handoff_id": str(ev.handoff_id) if ev.handoff_id else None,
        "parent_event_id": (
            str(ev.parent_event_id) if ev.parent_event_id else None
        ),
        "event_type": ev.event_type,
        "outcome": ev.outcome,
        "attempt": ev.attempt,
        "sequence": ev.sequence,
        "path": ev.path,
        "method": ev.method,
        "status_code": ev.status_code,
        "latency_ms": ev.latency_ms,
        "request_size_bytes": ev.request_size_bytes,
        "response_size_bytes": ev.response_size_bytes,
        "request_headers": ev.request_headers,
        "request_body": ev.request_body,
        "query_params": ev.query_params,
        "post_data": ev.post_data,
        "response_headers": ev.response_headers,
        "response_body": ev.response_body,
        "request_content_type": ev.request_content_type,
        "response_content_type": ev.response_content_type,
        "custom_properties": ev.custom_properties,
        "error": ev.error,
        "metadata": ev.metadata,
        "trace_id": ev.trace_id,
        "span_id": ev.span_id,
        "created_at": ev.created_at.isoformat(),
    }


def _authorized_run(request):
    raw_run_id = request.GET.get("run_id")
    if not raw_run_id:
        return None, JsonResponse(
            {"status": 0, "status_description": "run_id is required"},
            status=400,
        )
    try:
        run_id = uuid.UUID(str(raw_run_id))
    except (ValueError, TypeError, AttributeError):
        return None, JsonResponse(
            {
                "status": 0,
                "status_description": "run_id must be a valid UUID",
            },
            status=400,
        )

    access = validate_agent_run_access(
        str(run_id),
        request.auth_project_id,
        request.auth_user_token,
    )
    if not access.get("ok"):
        return None, JsonResponse(
            {
                "status": 0,
                "status_description": access.get(
                    "status_description",
                    "run_access_denied",
                ),
            },
            status=access.get("http_status", 503),
        )
    return run_id, None


def _run_events(run_id, project_id):
    return BackendEvent.objects.filter(
        agent_run_id=run_id,
        project_id=str(project_id),
    )


def _nearest_rank_percentile(values, percentile):
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(percentile * len(ordered)) - 1)
    return round(ordered[index], 3)


TOKEN_COMPONENT_ALIASES = {
    "input_tokens": (
        "input_tokens",
        "prompt_tokens",
        "input_token_count",
        "prompt_token_count",
    ),
    "output_tokens": (
        "output_tokens",
        "completion_tokens",
        "output_token_count",
        "completion_token_count",
    ),
    "reasoning_tokens": (
        "reasoning_tokens",
        "reasoning_token_count",
        "thinking_tokens",
        "thinking_token_count",
    ),
    "total_tokens": (
        "total_tokens",
        "total_token_count",
    ),
}
REPORTED_TOKEN_SOURCES = {
    "client",
    "provider",
    "provider_reported",
    "reported",
}


def _nonnegative_token_count(value):
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0 or not number.is_integer():
        return None
    return int(number)


def _first_token_value(source, aliases):
    for alias in aliases:
        if alias not in source:
            continue
        value = _nonnegative_token_count(source.get(alias))
        if value is not None:
            return value, True
    return 0, False


def _token_metrics_for_source(usage, source_label):
    """Normalize one usage object without conflating estimates and reports."""
    if not isinstance(usage, dict):
        return None

    declared_source = str(usage.get("source") or "").strip().lower()
    nested = usage.get(source_label)
    nested = nested if isinstance(nested, dict) else {}
    allow_unsuffixed = (
        declared_source == "estimated"
        if source_label == "estimated"
        else (
            declared_source in REPORTED_TOKEN_SOURCES
            or declared_source not in {"", "estimated"}
        )
    )

    values = {}
    present = {}
    for component, aliases in TOKEN_COMPONENT_ALIASES.items():
        suffixed_aliases = tuple(
            f"{alias}_{source_label}" for alias in aliases
        )
        value, found = _first_token_value(usage, suffixed_aliases)
        if not found:
            value, found = _first_token_value(nested, aliases)
        if not found and allow_unsuffixed:
            value, found = _first_token_value(usage, aliases)
        values[component] = value
        present[component] = found

    if not any(present.values()):
        return None

    component_total = sum(
        values[component]
        for component in ("input_tokens", "output_tokens", "reasoning_tokens")
        if present[component]
    )
    # A supplied total is authoritative for that source. Components are never
    # added to it, which prevents total_tokens from being counted twice.
    total_tokens = (
        values["total_tokens"]
        if present["total_tokens"]
        else component_total
    )
    return {
        "input_tokens": values["input_tokens"],
        "output_tokens": values["output_tokens"],
        "reasoning_tokens": values["reasoning_tokens"],
        "total_tokens": total_tokens,
    }


def _token_usage_candidates(custom_properties, metadata):
    """Yield token usage objects in storage-precedence order."""
    seen = set()
    token_keys = {
        alias
        for aliases in TOKEN_COMPONENT_ALIASES.values()
        for alias in aliases
    }
    token_keys.update(
        f"{alias}_{source}"
        for alias in tuple(token_keys)
        for source in ("reported", "estimated")
    )

    for container in (custom_properties, metadata):
        if not isinstance(container, dict):
            continue
        candidates = []
        nested = container.get("token_usage")
        if isinstance(nested, dict):
            candidates.append(nested)
        if token_keys.intersection(container):
            candidates.append(container)
        for candidate in candidates:
            try:
                marker = json.dumps(
                    candidate,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            except (TypeError, ValueError):
                marker = str(id(candidate))
            if marker in seen:
                continue
            seen.add(marker)
            yield candidate


def _event_token_metrics(custom_properties, metadata):
    """Return at most one reported and one estimated record per event."""
    result = {}
    for usage in _token_usage_candidates(custom_properties, metadata):
        for source_label in ("reported", "estimated"):
            if source_label in result:
                continue
            metrics = _token_metrics_for_source(usage, source_label)
            if metrics is not None:
                result[source_label] = metrics
    return result


def _empty_token_source():
    return {
        "event_count": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
    }


def _empty_token_coverage():
    return {
        "event_count": 0,
        "events_with_usage": 0,
        "events_without_usage": 0,
        "coverage_ratio": 0,
    }


def _token_analytics(events):
    agents = {}
    totals = {
        **_empty_token_coverage(),
        "sources": {
            "reported": _empty_token_source(),
            "estimated": _empty_token_source(),
        },
    }

    for event in events:
        agent_id = event["agent_id"]
        agent = agents.setdefault(
            agent_id,
            {
                "agent_id": agent_id,
                **_empty_token_coverage(),
                "sources": {
                    "reported": _empty_token_source(),
                    "estimated": _empty_token_source(),
                },
            },
        )
        agent["event_count"] += 1
        totals["event_count"] += 1

        source_metrics = _event_token_metrics(
            event["custom_properties"],
            event["metadata"],
        )
        coverage_key = (
            "events_with_usage" if source_metrics else "events_without_usage"
        )
        agent[coverage_key] += 1
        totals[coverage_key] += 1

        for source_label, metrics in source_metrics.items():
            agent_source = agent["sources"][source_label]
            total_source = totals["sources"][source_label]
            agent_source["event_count"] += 1
            total_source["event_count"] += 1
            for component, value in metrics.items():
                agent_source[component] += value
                total_source[component] += value

    for coverage in [totals, *agents.values()]:
        coverage["coverage_ratio"] = (
            round(
                coverage["events_with_usage"] / coverage["event_count"],
                4,
            )
            if coverage["event_count"]
            else 0
        )

    ordered_agents = sorted(
        agents.values(),
        key=lambda agent: (
            -sum(
                source["total_tokens"]
                for source in agent["sources"].values()
            ),
            str(agent["agent_id"] or ""),
        ),
    )
    return totals, ordered_agents


def _labeled_token_totals(events):
    totals = {}
    for event in events:
        properties = event.custom_properties
        if not isinstance(properties, dict):
            continue
        usage = properties.get("token_usage")
        if not isinstance(usage, dict):
            continue
        source = str(usage.get("source") or "unknown").lower()
        for metric, value in usage.items():
            if (
                metric == "source"
                or "token" not in str(metric).lower()
                or isinstance(value, bool)
            ):
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(numeric):
                continue
            label = (
                "estimated"
                if "estimated" in str(metric).lower() or source == "estimated"
                else "reported"
                if source in {"client", "provider", "reported"}
                else source
            )
            key = (str(metric), label)
            totals[key] = totals.get(key, 0.0) + numeric

    result = []
    for (metric, label), total in sorted(totals.items()):
        result.append(
            {
                "metric": metric,
                "label": label,
                "total": int(total) if total.is_integer() else round(total, 3),
            }
        )
    return result


def _handoff_wait_summary(events):
    handoffs = {}
    for event in events:
        if not event.handoff_id:
            continue
        handoffs.setdefault(str(event.handoff_id), []).append(event)

    starts = {"handoff.created", "handoff.proposed", "handoff.requested"}
    ends = {"handoff.accepted"}
    waits = []
    for handoff_events in handoffs.values():
        start_times = [
            event.event_time
            for event in handoff_events
            if event.event_type in starts
        ]
        end_times = [
            event.event_time
            for event in handoff_events
            if event.event_type in ends
        ]
        if not start_times or not end_times:
            continue
        started_at = min(start_times)
        accepted_after_start = [
            accepted_at for accepted_at in end_times if accepted_at >= started_at
        ]
        if accepted_after_start:
            waits.append(
                (min(accepted_after_start) - started_at).total_seconds() * 1000
            )

    return {
        "measured_count": len(waits),
        "total": round(sum(waits), 3) if waits else None,
        "average": round(sum(waits) / len(waits), 3) if waits else None,
        "max": round(max(waits), 3) if waits else None,
    }


def _summarize_run(events):
    events = list(events)
    agent_count = len({event.agent_id for event in events if event.agent_id})
    session_count = len(
        {
            event.agent_session_id
            for event in events
            if event.agent_session_id
        }
    )
    error_count = sum(1 for event in events if event.error)
    failure_count = sum(
        1
        for event in events
        if event.outcome == "failure" or event.status_code >= 400
    )
    attempt_pairs = {
        (event.agent_session_id, event.attempt)
        for event in events
        if event.attempt is not None
    }
    retry_pairs = {pair for pair in attempt_pairs if pair[1] > 1}
    handoff_count = len(
        {str(event.handoff_id) for event in events if event.handoff_id}
    )

    active_latency = sum(max(event.latency_ms or 0, 0) for event in events)
    if events:
        started_at = min(event.event_time for event in events)
        ended_at = max(
            event.event_time + timedelta(milliseconds=max(event.latency_ms or 0, 0))
            for event in events
        )
        wall_latency = (ended_at - started_at).total_seconds() * 1000
    else:
        started_at = None
        ended_at = None
        wall_latency = 0

    ingestion_lags = [
        (event.created_at - event.event_time).total_seconds() * 1000
        for event in events
    ]
    average_lag = (
        round(sum(ingestion_lags) / len(ingestion_lags), 3)
        if ingestion_lags
        else None
    )
    handoff_wait = _handoff_wait_summary(events)

    return {
        "agent_count": agent_count,
        "session_count": session_count,
        "event_count": len(events),
        "error_count": error_count,
        "failure_count": failure_count,
        "attempt_count": len(attempt_pairs),
        "retry_count": len(retry_pairs),
        "max_attempt": max((pair[1] for pair in attempt_pairs), default=None),
        "handoff_count": handoff_count,
        "started_at": started_at.isoformat() if started_at else None,
        "ended_at": ended_at.isoformat() if ended_at else None,
        "wall_latency_ms": round(wall_latency, 3),
        "total_active_latency_ms": round(active_latency, 3),
        "ingestion_lag_ms": {
            "average": average_lag,
            "p95": _nearest_rank_percentile(ingestion_lags, 0.95),
            "max": round(max(ingestion_lags), 3) if ingestion_lags else None,
        },
        "handoff_wait_ms": handoff_wait,
        "token_totals": _labeled_token_totals(events),
        "token_totals_billing_grade": False,
    }


def _lineage_cycle_ids(events, by_id):
    state = {}
    cycle_ids = set()

    def visit(event_id, stack, positions):
        current_state = state.get(event_id, 0)
        if current_state == 2:
            return
        if current_state == 1:
            cycle_start = positions[event_id]
            cycle_ids.update(stack[cycle_start:])
            return

        state[event_id] = 1
        positions[event_id] = len(stack)
        stack.append(event_id)
        parent_id = by_id[event_id].parent_event_id
        if parent_id in by_id:
            visit(parent_id, stack, positions)
        stack.pop()
        positions.pop(event_id, None)
        state[event_id] = 2

    for event in events:
        event_id = event.event_id
        if state.get(event_id, 0) == 0:
            visit(event_id, [], {})
    return sorted(str(event_id) for event_id in cycle_ids)


def _critical_path_for_events(events):
    events = list(events)
    by_id = {event.event_id: event for event in events}
    missing = sorted(
        {
            str(event.parent_event_id)
            for event in events
            if event.parent_event_id and event.parent_event_id not in by_id
        }
    )
    cycle_ids = _lineage_cycle_ids(events, by_id)
    issues = []
    if missing:
        issues.append("incomplete_lineage")
    if cycle_ids:
        issues.append("cycle_detected")
    if issues:
        return {
            "valid": False,
            "issues": issues,
            "missing_parent_event_ids": missing,
            "cycle_event_ids": cycle_ids,
            "critical_path": None,
            "total_latency_ms": None,
        }
    if not events:
        return {
            "valid": True,
            "issues": [],
            "missing_parent_event_ids": [],
            "cycle_event_ids": [],
            "critical_path": [],
            "total_latency_ms": 0,
        }

    def node_key(event):
        return (
            event.sequence is None,
            event.sequence or 0,
            event.event_time,
            str(event.event_id),
        )

    indegree = {event.event_id: 0 for event in events}
    children = {event.event_id: [] for event in events}
    for event in events:
        if event.parent_event_id:
            indegree[event.event_id] += 1
            children[event.parent_event_id].append(event.event_id)
    ready = sorted(
        (event for event in events if indegree[event.event_id] == 0),
        key=node_key,
    )
    ordered = []
    while ready:
        event = ready.pop(0)
        ordered.append(event)
        for child_id in sorted(children[event.event_id], key=lambda item: node_key(by_id[item])):
            indegree[child_id] -= 1
            if indegree[child_id] == 0:
                ready.append(by_id[child_id])
                ready.sort(key=node_key)

    scores = {}
    paths = {}
    for event in ordered:
        weight = max(event.latency_ms or 0, 0)
        if event.parent_event_id:
            scores[event.event_id] = scores[event.parent_event_id] + weight
            paths[event.event_id] = paths[event.parent_event_id] + [event.event_id]
        else:
            scores[event.event_id] = weight
            paths[event.event_id] = [event.event_id]

    best_score = max(scores.values())
    candidates = [
        event_id for event_id, score in scores.items() if score == best_score
    ]
    best_event_id = min(
        candidates,
        key=lambda event_id: tuple(str(item) for item in paths[event_id]),
    )
    path = paths[best_event_id]
    return {
        "valid": True,
        "issues": [],
        "missing_parent_event_ids": [],
        "cycle_event_ids": [],
        "critical_path": [
            _serialize_backend_event(by_id[event_id]) for event_id in path
        ],
        "total_latency_ms": round(best_score, 3),
    }


@method_decorator(user_project_auth_required, name="dispatch")
class ProjectTokenAnalyticsView(View):
    def get(self, request):
        raw_start = request.GET.get("start_date")
        raw_end = request.GET.get("end_date")
        try:
            start = (
                datetime.strptime(raw_start, "%Y-%m-%d").date()
                if raw_start
                else None
            )
            end = (
                datetime.strptime(raw_end, "%Y-%m-%d").date()
                if raw_end
                else None
            )
        except ValueError:
            return JsonResponse(
                {
                    "status": 0,
                    "status_description": "dates must be in YYYY-MM-DD format",
                },
                status=400,
            )
        if start and end and start > end:
            return JsonResponse(
                {
                    "status": 0,
                    "status_description": (
                        "start_date must be before or equal to end_date"
                    ),
                },
                status=400,
            )

        run_id = None
        if request.GET.get("run_id"):
            run_id, error_response = _authorized_run(request)
            if error_response:
                return error_response

        events = BackendEvent.objects.filter(
            project_id=str(request.auth_project_id)
        )
        if start:
            events = events.filter(event_date__gte=start)
        if end:
            events = events.filter(event_date__lte=end)
        if run_id:
            events = events.filter(agent_run_id=run_id)

        values = events.values(
            "agent_id",
            "custom_properties",
            "metadata",
        ).iterator(chunk_size=2000)
        totals, agents = _token_analytics(values)
        return JsonResponse(
            {
                "status": 1,
                "status_description": "token_analytics_computed",
                "project_id": request.auth_project_id,
                "filters": {
                    "start_date": start.isoformat() if start else None,
                    "end_date": end.isoformat() if end else None,
                    "run_id": str(run_id) if run_id else None,
                },
                "source_definitions": {
                    "reported": (
                        "Token counts supplied as provider/client-reported "
                        "usage; no pricing or billing validation is applied."
                    ),
                    "estimated": (
                        "CLI-derived token estimates; not billing-grade data."
                    ),
                },
                "billing_grade": False,
                "totals": totals,
                "agents": agents,
            }
        )


@method_decorator(user_project_auth_required, name="dispatch")
class AgentRunEventsView(View):
    _DEFAULT_LIMIT = 500
    _MAX_LIMIT = 1000

    def get(self, request):
        run_id, error_response = _authorized_run(request)
        if error_response:
            return error_response
        try:
            limit = int(request.GET.get("limit", self._DEFAULT_LIMIT))
            offset = int(request.GET.get("offset", 0))
        except ValueError:
            return JsonResponse(
                {
                    "status": 0,
                    "status_description": "limit and offset must be integers",
                },
                status=400,
            )
        if limit < 1 or offset < 0:
            return JsonResponse(
                {
                    "status": 0,
                    "status_description": "invalid pagination",
                },
                status=400,
            )
        limit = min(limit, self._MAX_LIMIT)
        queryset = _run_events(run_id, request.auth_project_id).order_by(
            "event_time",
            "sequence",
            "event_id",
        )
        total = queryset.count()
        events = [
            _serialize_backend_event(event)
            for event in queryset[offset:offset + limit]
        ]
        return JsonResponse(
            {
                "status": 1,
                "status_description": "run_events_listed",
                "project_id": request.auth_project_id,
                "run_id": str(run_id),
                "count": total,
                "returned_count": len(events),
                "limit": limit,
                "offset": offset,
                "events": events,
            }
        )


@method_decorator(user_project_auth_required, name="dispatch")
class AgentRunSummaryView(View):
    def get(self, request):
        run_id, error_response = _authorized_run(request)
        if error_response:
            return error_response
        summary = _summarize_run(
            _run_events(run_id, request.auth_project_id).order_by(
                "event_time",
                "event_id",
            )
        )
        return JsonResponse(
            {
                "status": 1,
                "status_description": "run_summary_computed",
                "project_id": request.auth_project_id,
                "run_id": str(run_id),
                "summary": summary,
            }
        )


@method_decorator(user_project_auth_required, name="dispatch")
class AgentRunCriticalPathView(View):
    def get(self, request):
        run_id, error_response = _authorized_run(request)
        if error_response:
            return error_response
        result = _critical_path_for_events(
            _run_events(run_id, request.auth_project_id).order_by(
                "event_time",
                "event_id",
            )
        )
        return JsonResponse(
            {
                "status": 1,
                "status_description": (
                    "critical_path_computed"
                    if result["valid"]
                    else "critical_path_unavailable"
                ),
                "project_id": request.auth_project_id,
                "run_id": str(run_id),
                **result,
            }
        )


@method_decorator(agent_user_auth_required, name="dispatch")
class AgentSessionEventsView(View):
    """
    GET /api/v1/agent/session/events/

    Lists BackendEvent rows for one agent session, ordered by event_time.

    Headers (via agent_user_auth_required):
        X-OTAS-USER-TOKEN, X-OTAS-AGENT-ID, X-OTAS-PROJECT-ID

    Query:
        session_id (UUID, required) — UASAM AgentSession.id / JWT agent_session_id
        limit (optional, default 200, max 500) — max rows returned
    """

    _DEFAULT_LIMIT = 200
    _MAX_LIMIT = 500

    def get(self, request):
        try:
            session_id = request.GET.get("session_id")
            if not session_id:
                return JsonResponse(
                    {"status": 0, "status_description": "session_id is required"},
                    status=400,
                )
            try:
                uuid.UUID(session_id)
            except ValueError:
                return JsonResponse(
                    {"status": 0, "status_description": "session_id must be a valid UUID"},
                    status=400,
                )

            raw_limit = request.GET.get("limit", str(self._DEFAULT_LIMIT))
            try:
                limit = int(raw_limit)
            except ValueError:
                return JsonResponse(
                    {"status": 0, "status_description": "limit must be an integer"},
                    status=400,
                )
            limit = max(1, min(limit, self._MAX_LIMIT))

            agent_id = str(request.auth_agent_id)
            project_id = str(request.auth_project_id)

            qs = (
                BackendEvent.objects.filter(
                    agent_id=agent_id,
                    project_id=project_id,
                    agent_session_id=session_id,
                )
                .order_by("event_time", "event_id")
                [:limit]
            )

            events = [_serialize_backend_event(ev) for ev in qs]

            return JsonResponse(
                {
                    "status": 1,
                    "status_description": "session_events_listed",
                    "agent_id": agent_id,
                    "project_id": project_id,
                    "session_id": session_id,
                    "count": len(events),
                    "events": events,
                },
                status=200,
            )
        except Exception:
            logger.exception("AgentSessionEventsView failed")
            return JsonResponse(
                {"status": 0, "status_description": "server_error"},
                status=500,
            )
            

@method_decorator(agent_user_auth_required, name="dispatch")
class AgentLatencyPercentilesView(View):
    """
    GET /api/v1/agent/latency-percentiles/

    Returns daily latency percentiles (p50, p95, p99) for a specific agent
    over a given date range. Intended for rendering bar/line graphs showing
    latency distribution over time.

    Authentication:
        Requires the following headers, validated via agent_user_auth_required:
            X-OTAS-USER-TOKEN  : JWT token identifying the user
            X-OTAS-AGENT-ID    : UUID of the agent
            X-OTAS-PROJECT-ID  : UUID of the project the agent belongs to

    Query Parameters:
        start_date (str): Start of the date range in YYYY-MM-DD format (inclusive).
        end_date   (str): End of the date range in YYYY-MM-DD format (inclusive).

    Success Response (200):
        {
            "status": 1,
            "agent_id": "<agent_uuid>",
            "project_id": "<project_uuid>",
            "data": [
                {
                    "date": "2026-03-26",
                    "p50": 142.3,
                    "p95": 489.1,
                    "p99": 1203.7
                },
                ...
            ]
        }

        Notes:
            - Only dates with at least one event are included (no zero-fill).
            - Dates are ordered ascending.
            - All latency values are in milliseconds, rounded to 1 decimal place.
            - Percentiles are computed using Postgres PERCENTILE_CONT (exact interpolation).

    Error Responses:
        400 - missing_dates        : start_date or end_date not provided.
        400 - invalid_date_format  : Dates are not in YYYY-MM-DD format.
        400 - invalid_date_range   : start_date is after end_date.
        401 - missing_user_token   : X-OTAS-USER-TOKEN header is absent.
        400 - missing_agent_id     : X-OTAS-AGENT-ID header is absent.
        400 - missing_project_id   : X-OTAS-PROJECT-ID header is absent.
        403 - forbidden            : User does not have access to the project.
        404 - agent_not_found      : Agent does not exist or is inactive.
        503 - auth_service_timeout : UASAM auth service did not respond in time.
        503 - auth_service_error   : UASAM auth service is unreachable.
        500 - server_error         : Unexpected internal error.
    """

    def get(self, request):
        try:
            agent_id = request.auth_agent_id
            start_date = request.GET.get("start_date")
            end_date = request.GET.get("end_date")

            if not start_date or not end_date:
                return JsonResponse(
                    {"status": 0, "status_description": "start_date and end_date are required"},
                    status=400,
                )

            try:
                start = datetime.strptime(start_date, "%Y-%m-%d").date()
                end = datetime.strptime(end_date, "%Y-%m-%d").date()
            except ValueError:
                return JsonResponse(
                    {"status": 0, "status_description": "dates must be in YYYY-MM-DD format"},
                    status=400,
                )

            if start > end:
                return JsonResponse(
                    {"status": 0, "status_description": "start_date must be before or equal to end_date"},
                    status=400,
                )

            rows = (
                BackendEvent.objects.filter(
                    agent_id=agent_id,
                    event_date__gte=start,
                    event_date__lte=end,
                )
                .values("event_date")
                .annotate(
                    p50=Percentile("latency_ms", 0.50),
                    p95=Percentile("latency_ms", 0.95),
                    p99=Percentile("latency_ms", 0.99),
                )
                .order_by("event_date")
            )

            data = [
                {
                    "date": row["event_date"].isoformat(),
                    "p50": round(row["p50"], 1) if row["p50"] is not None else None,
                    "p95": round(row["p95"], 1) if row["p95"] is not None else None,
                    "p99": round(row["p99"], 1) if row["p99"] is not None else None,
                }
                for row in rows
            ]

            return JsonResponse(
                {
                    "status": 1,
                    "agent_id": agent_id,
                    "project_id": request.auth_project_id,
                    "data": data,
                },
                status=200,
            )

        except Exception:
            logger.exception("AgentLatencyPercentilesView failed")
            return JsonResponse({"status": 0, "status_description": "server_error"}, status=500)
        
        
@method_decorator(agent_user_auth_required, name="dispatch")
class AgentErrorCountView(View):
    """
    GET /api/v1/agent/error-count/

    Returns a daily count of errors for a specific agent over a given date
    range. An error is any event where the error field is non-null/non-empty.
    Intended for rendering a line graph showing error rate over time.

    Authentication:
        Requires the following headers, validated via agent_user_auth_required:
            X-OTAS-USER-TOKEN  : JWT token identifying the user
            X-OTAS-AGENT-ID    : UUID of the agent
            X-OTAS-PROJECT-ID  : UUID of the project the agent belongs to

    Query Parameters:
        start_date (str): Start of the date range in YYYY-MM-DD format (inclusive).
        end_date   (str): End of the date range in YYYY-MM-DD format (inclusive).

    Success Response (200):
        {
            "status": 1,
            "agent_id": "<agent_uuid>",
            "project_id": "<project_uuid>",
            "data": [
                {
                    "date": "2026-03-26",
                    "error_count": 3
                },
                ...
            ]
        }

        Notes:
            - Only dates with at least one error are included (no zero-fill).
            - Dates are ordered ascending.
            - An error is counted when the error field is not null and not empty string.

    Error Responses:
        400 - missing_dates        : start_date or end_date not provided.
        400 - invalid_date_format  : Dates are not in YYYY-MM-DD format.
        400 - invalid_date_range   : start_date is after end_date.
        401 - missing_user_token   : X-OTAS-USER-TOKEN header is absent.
        400 - missing_agent_id     : X-OTAS-AGENT-ID header is absent.
        400 - missing_project_id   : X-OTAS-PROJECT-ID header is absent.
        403 - forbidden            : User does not have access to the project.
        404 - agent_not_found      : Agent does not exist or is inactive.
        503 - auth_service_timeout : UASAM auth service did not respond in time.
        503 - auth_service_error   : UASAM auth service is unreachable.
        500 - server_error         : Unexpected internal error.
    """

    def get(self, request):
        try:
            agent_id = request.auth_agent_id
            start_date = request.GET.get("start_date")
            end_date = request.GET.get("end_date")

            if not start_date or not end_date:
                return JsonResponse(
                    {"status": 0, "status_description": "start_date and end_date are required"},
                    status=400,
                )

            try:
                start = datetime.strptime(start_date, "%Y-%m-%d").date()
                end = datetime.strptime(end_date, "%Y-%m-%d").date()
            except ValueError:
                return JsonResponse(
                    {"status": 0, "status_description": "dates must be in YYYY-MM-DD format"},
                    status=400,
                )

            if start > end:
                return JsonResponse(
                    {"status": 0, "status_description": "start_date must be before or equal to end_date"},
                    status=400,
                )

            rows = (
                BackendEvent.objects.filter(
                    agent_id=agent_id,
                    event_date__gte=start,
                    event_date__lte=end,
                )
                .exclude(error__isnull=True)
                .exclude(error="")
                .values("event_date")
                .annotate(error_count=Count("event_id"))
                .order_by("event_date")
            )

            data = [
                {
                    "date": row["event_date"].isoformat(),
                    "error_count": row["error_count"],
                }
                for row in rows
            ]

            return JsonResponse(
                {
                    "status": 1,
                    "agent_id": agent_id,
                    "project_id": request.auth_project_id,
                    "data": data,
                },
                status=200,
            )

        except Exception:
            logger.exception("AgentErrorCountView failed")
            return JsonResponse({"status": 0, "status_description": "server_error"}, status=500)