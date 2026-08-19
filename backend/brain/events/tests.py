import json
import uuid
from datetime import timedelta
from unittest.mock import Mock, patch

import jwt
from celery.exceptions import CeleryError
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import BackendEvent
from .tasks import persist_backend_event
from .utils import validate_agent_run_access, validate_agent_session_token
from .views import (
    REQUIRED_FIELDS,
    _critical_path_for_events,
    _event_id_from_body,
    _queue_or_save_event,
)


PROJECT_ID = "10000000-0000-0000-0000-000000000001"
OTHER_PROJECT_ID = "10000000-0000-0000-0000-000000000002"
AGENT_ID = "20000000-0000-0000-0000-000000000001"
OTHER_AGENT_ID = "20000000-0000-0000-0000-000000000002"
SESSION_ID = "30000000-0000-0000-0000-000000000001"
OTHER_SESSION_ID = "30000000-0000-0000-0000-000000000002"
RUN_ID = "40000000-0000-0000-0000-000000000001"
OTHER_RUN_ID = "40000000-0000-0000-0000-000000000002"
HANDOFF_ID = "50000000-0000-0000-0000-000000000001"


def event_payload(event_id):
    return {
        "event_id": str(event_id),
        "project_id": PROJECT_ID,
        "agent_id": AGENT_ID,
        "agent_session_id": SESSION_ID,
        "path": "/v1/tools/search",
        "method": "POST",
        "status_code": 200,
        "latency_ms": 12.5,
        "trace_id": "a" * 32,
        "span_id": "b" * 16,
    }


def canonical_event(**overrides):
    value = {
        "schema": "otas.event/v2",
        "event_id": "60000000-0000-0000-0000-000000000001",
        "occurred_at": "2026-08-18T20:00:00Z",
        "type": "tool.completed",
        "source": "cursor",
        "session_id": SESSION_ID,
        "run_id": RUN_ID,
        "handoff_id": HANDOFF_ID,
        "parent_event_id": "60000000-0000-0000-0000-000000000000",
        "attempt": 2,
        "sequence": 7,
        "outcome": "success",
        "duration_ms": 12.5,
        "content": {
            "request": {"query": "safe"},
            "response": {"matches": 3},
        },
        "attributes": {
            "path": "cursor/search",
            "method": "TOOL",
            "status_code": 200,
            "token_usage": {
                "source": "estimated",
                "input_tokens_estimated": 4,
            },
        },
    }
    value.update(overrides)
    return value


def agent_auth_data():
    return {
        "agent_id": AGENT_ID,
        "project_id": PROJECT_ID,
        "agent_name": "worker",
        "provider": "test",
    }


def token_data(**overrides):
    value = {
        "agent_id": AGENT_ID,
        "agent_session_id": SESSION_ID,
        "agent_run_id": RUN_ID,
        "project_id": PROJECT_ID,
        "handoff_id": HANDOFF_ID,
    }
    value.update(overrides)
    return value


def project_auth_response(project_id=PROJECT_ID):
    response = Mock()
    response.status_code = 200
    response.json.return_value = {
        "status": 1,
        "Response": {
            "UserProjectMapping": {
                "User": {"id": "user-1"},
                "Project": {"project_id": project_id},
                "Privilege": "member",
            }
        },
    }
    return response


def create_event(
    event_id,
    *,
    project_id=PROJECT_ID,
    agent_id=AGENT_ID,
    session_id=SESSION_ID,
    run_id=RUN_ID,
    event_time=None,
    latency_ms=1,
    parent_event_id=None,
    handoff_id=None,
    event_type="tool.completed",
    outcome="success",
    attempt=1,
    sequence=1,
    status_code=200,
    error=None,
    custom_properties=None,
    metadata=None,
):
    return BackendEvent.objects.create(
        event_id=event_id,
        project_id=project_id,
        agent_id=agent_id,
        agent_session_id=session_id,
        agent_run_id=run_id,
        handoff_id=handoff_id,
        parent_event_id=parent_event_id,
        event_type=event_type,
        outcome=outcome,
        attempt=attempt,
        sequence=sequence,
        event_time=event_time or timezone.now(),
        path=f"test/{event_type}",
        method="EVENT",
        status_code=status_code,
        latency_ms=latency_ms,
        error=error,
        custom_properties=custom_properties,
        metadata=metadata,
    )


class PersistBackendEventTaskTests(TestCase):
    def test_task_is_idempotent_for_redelivery(self):
        payload = event_payload("00000000-0000-0000-0000-000000000001")

        first = persist_backend_event.run(payload)
        second = persist_backend_event.run(payload)

        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(BackendEvent.objects.count(), 1)


class QueueEventTests(TestCase):
    @patch("events.views.persist_backend_event.apply_async")
    def test_event_is_queued_through_celery(self, apply_async):
        apply_async.return_value.id = "task-123"
        payload = event_payload("00000000-0000-0000-0000-000000000002")

        result = _queue_or_save_event(payload)

        apply_async.assert_called_once_with(args=[payload], retry=False)
        self.assertEqual(result["persistence"], "redis_celery")
        self.assertEqual(result["task_id"], "task-123")
        self.assertEqual(result["http_status"], 202)
        self.assertFalse(BackendEvent.objects.exists())

    @patch("events.views.persist_backend_event.apply_async")
    def test_event_falls_back_to_postgres_if_redis_is_down(self, apply_async):
        apply_async.side_effect = CeleryError("broker unavailable")
        payload = event_payload("00000000-0000-0000-0000-000000000003")

        result = _queue_or_save_event(payload)

        self.assertEqual(result["persistence"], "postgres_sync_fallback")
        self.assertEqual(result["http_status"], 201)
        self.assertTrue(
            BackendEvent.objects.filter(event_id=payload["event_id"]).exists()
        )


class EventContractTests(TestCase):
    def test_project_id_is_derived_from_authenticated_key(self):
        self.assertNotIn("project_id", REQUIRED_FIELDS)

    def test_client_event_id_is_preserved_for_retry_idempotency(self):
        event_id = "00000000-0000-0000-0000-000000000004"
        self.assertEqual(
            _event_id_from_body({"event_id": event_id}),
            uuid.UUID(event_id),
        )

    def test_v1_event_id_is_generated_when_client_omits_it(self):
        self.assertIsInstance(_event_id_from_body({}), uuid.UUID)

    def test_invalid_client_event_id_is_rejected(self):
        with self.assertRaises(ValueError):
            _event_id_from_body({"event_id": "not-a-uuid"})

    def test_lineage_attempt_and_sequence_are_strictly_positive(self):
        event = BackendEvent(
            **event_payload("00000000-0000-0000-0000-000000000005"),
            attempt=0,
            sequence=0,
        )
        with self.assertRaises(ValidationError):
            event.full_clean()


@override_settings(JWT_SECRET="test-secret")
class SessionTokenTests(TestCase):
    def test_run_project_and_handoff_claims_are_returned(self):
        encoded = jwt.encode(
            {
                "agent_id": AGENT_ID,
                "agent_session_id": SESSION_ID,
                "agent_run_id": RUN_ID,
                "project_id": PROJECT_ID,
                "handoff_id": HANDOFF_ID,
            },
            "test-secret",
            algorithm="HS256",
        )
        self.assertEqual(validate_agent_session_token(encoded), token_data())

    def test_legacy_token_remains_valid(self):
        encoded = jwt.encode(
            {
                "agent_id": AGENT_ID,
                "agent_session_id": SESSION_ID,
            },
            "test-secret",
            algorithm="HS256",
        )
        self.assertEqual(
            validate_agent_session_token(encoded),
            {
                "agent_id": AGENT_ID,
                "agent_session_id": SESSION_ID,
                "agent_run_id": None,
                "project_id": None,
                "handoff_id": None,
            },
        )


class RunAccessCallbackTests(TestCase):
    @patch("events.utils.requests.get")
    def test_uasam_run_detail_must_match_run_and_project(self, get):
        get.return_value.status_code = 200
        get.return_value.json.return_value = {
            "status": 1,
            "response": {
                "run": {
                    "id": RUN_ID,
                    "project_id": PROJECT_ID,
                }
            },
        }
        result = validate_agent_run_access(RUN_ID, PROJECT_ID, "user-jwt")
        self.assertTrue(result["ok"])

        get.return_value.json.return_value["response"]["run"][
            "project_id"
        ] = OTHER_PROJECT_ID
        result = validate_agent_run_access(RUN_ID, PROJECT_ID, "user-jwt")
        self.assertFalse(result["ok"])
        self.assertEqual(result["http_status"], 403)
        self.assertEqual(result["status_description"], "run_project_mismatch")

    @patch("events.utils.requests.get")
    def test_uasam_run_lookup_invalid_json_is_not_authorized(self, get):
        get.return_value.status_code = 200
        get.return_value.json.side_effect = ValueError("invalid json")
        result = validate_agent_run_access(RUN_ID, PROJECT_ID, "user-jwt")
        self.assertFalse(result["ok"])
        self.assertEqual(result["http_status"], 502)


class CanonicalEventCaptureTests(TestCase):
    def post(self, body):
        return self.client.post(
            "/api/v2/events/",
            data=json.dumps(body),
            content_type="application/json",
            HTTP_X_OTAS_AGENT_KEY="agent_test_secret",
            HTTP_X_OTAS_AGENT_SESSION_TOKEN="session-jwt",
        )

    def authenticated(self, *, session_claims=None):
        return (
            patch("events.views.validate_agent_key", return_value=agent_auth_data()),
            patch(
                "events.views.validate_agent_session_token",
                return_value=session_claims or token_data(),
            ),
        )

    @patch("events.views.persist_backend_event.apply_async")
    def test_v2_persists_lineage_and_client_occurrence_time(self, apply_async):
        apply_async.side_effect = CeleryError("broker unavailable")
        auth_patch, token_patch = self.authenticated()
        with auth_patch, token_patch:
            response = self.post(canonical_event())

        self.assertEqual(response.status_code, 201)
        event = BackendEvent.objects.get()
        self.assertEqual(str(event.event_id), canonical_event()["event_id"])
        self.assertEqual(str(event.agent_run_id), RUN_ID)
        self.assertEqual(str(event.handoff_id), HANDOFF_ID)
        self.assertEqual(
            str(event.parent_event_id),
            canonical_event()["parent_event_id"],
        )
        self.assertEqual(event.event_type, "tool.completed")
        self.assertEqual(event.outcome, "success")
        self.assertEqual(event.attempt, 2)
        self.assertEqual(event.sequence, 7)
        self.assertEqual(event.event_time.isoformat(), "2026-08-18T20:00:00+00:00")
        self.assertGreater(event.created_at, event.event_time)
        self.assertEqual(event.request_body, '{"query":"safe"}')
        self.assertEqual(event.custom_properties["token_usage"]["source"], "estimated")

    @patch("events.views.persist_backend_event.apply_async")
    def test_v2_replay_is_idempotent(self, apply_async):
        apply_async.side_effect = CeleryError("broker unavailable")
        auth_patch, token_patch = self.authenticated()
        with auth_patch, token_patch:
            first = self.post(canonical_event())
            second = self.post(canonical_event(duration_ms=999))

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(BackendEvent.objects.count(), 1)
        self.assertEqual(BackendEvent.objects.get().latency_ms, 12.5)

    def test_v2_requires_stable_client_event_id(self):
        body = canonical_event()
        body.pop("event_id")
        auth_patch, token_patch = self.authenticated()
        with auth_patch, token_patch:
            response = self.post(body)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["field"], "event_id")

    def test_v2_rejects_invalid_canonical_fields(self):
        cases = (
            ({"schema": "otas.event/v1"}, "unsupported_event_schema"),
            ({"occurred_at": "not-a-time"}, "invalid_occurred_at"),
            ({"type": "Tool Completed"}, "invalid_event_type"),
            ({"outcome": "maybe"}, "invalid_outcome"),
            ({"attempt": 0}, "invalid_attempt"),
            ({"content": []}, "invalid_content"),
            ({"attributes": []}, "invalid_attributes"),
        )
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                auth_patch, token_patch = self.authenticated()
                with auth_patch, token_patch:
                    response = self.post(canonical_event(**overrides))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["status_description"], expected)

    def test_payload_ids_cannot_override_authenticated_scope(self):
        cases = (
            ({"project_id": OTHER_PROJECT_ID}, "payload_project_mismatch"),
            ({"agent_id": OTHER_AGENT_ID}, "payload_agent_mismatch"),
            ({"session_id": OTHER_SESSION_ID}, "payload_session_mismatch"),
            ({"run_id": OTHER_RUN_ID}, "payload_run_mismatch"),
            (
                {"handoff_id": "50000000-0000-0000-0000-000000000002"},
                "payload_handoff_mismatch",
            ),
        )
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                auth_patch, token_patch = self.authenticated()
                with auth_patch, token_patch:
                    response = self.post(canonical_event(**overrides))
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["status_description"], expected)
        self.assertFalse(BackendEvent.objects.exists())

    def test_session_claims_cannot_override_agent_key_scope(self):
        auth_patch, token_patch = self.authenticated(
            session_claims=token_data(agent_id=OTHER_AGENT_ID)
        )
        with auth_patch, token_patch:
            response = self.post(canonical_event())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json()["status_description"],
            "session_agent_mismatch",
        )

    def test_legacy_jwt_can_send_non_lineage_v2_event(self):
        body = canonical_event(
            run_id=None,
            handoff_id=None,
            parent_event_id=None,
            attempt=None,
            sequence=None,
        )
        with (
            patch("events.views.validate_agent_key", return_value=agent_auth_data()),
            patch(
                "events.views.validate_agent_session_token",
                return_value=token_data(
                    agent_run_id=None,
                    project_id=None,
                    handoff_id=None,
                ),
            ),
            patch("events.views.persist_backend_event.apply_async") as apply_async,
        ):
            apply_async.return_value.id = "task-legacy"
            response = self.post(body)
        self.assertEqual(response.status_code, 202)

    def test_v1_agent_ingest_remains_compatible_with_legacy_token(self):
        with (
            patch("events.views.validate_agent_key", return_value=agent_auth_data()),
            patch(
                "events.views.validate_agent_session_token",
                return_value={
                    "agent_id": AGENT_ID,
                    "agent_session_id": SESSION_ID,
                    "agent_run_id": None,
                    "project_id": None,
                    "handoff_id": None,
                },
            ),
            patch("events.views.persist_backend_event.apply_async") as apply_async,
        ):
            apply_async.return_value.id = "task-v1"
            response = self.client.post(
                "/api/v1/backend/log/agent/",
                data=json.dumps(
                    {
                        "path": "legacy/tool",
                        "method": "POST",
                        "status_code": 200,
                        "latency_ms": 5,
                    }
                ),
                content_type="application/json",
                HTTP_X_OTAS_AGENT_KEY="agent_test_secret",
                HTTP_X_OTAS_AGENT_SESSION_TOKEN="legacy-jwt",
            )
        self.assertEqual(response.status_code, 202)


class ProjectTokenAnalyticsApiTests(TestCase):
    endpoint = "/api/v1/project/token-analytics/"

    def get(self, params=None, *, auth_response=None):
        with patch(
            "decorators.requests.post",
            return_value=auth_response or project_auth_response(),
        ):
            return self.client.get(
                self.endpoint,
                params or {},
                HTTP_X_OTAS_USER_TOKEN="user-jwt",
                HTTP_X_OTAS_PROJECT_ID=PROJECT_ID,
            )

    def test_mixed_reported_estimated_missing_and_malformed_usage(self):
        create_event(
            "75000000-0000-0000-0000-000000000001",
            custom_properties={
                "token_usage": {
                    "source": "estimated",
                    "input_tokens_estimated": 10,
                    "output_tokens_estimated": 5,
                    "total_tokens_estimated": 15,
                }
            },
        )
        create_event(
            "75000000-0000-0000-0000-000000000002",
            agent_id=OTHER_AGENT_ID,
            session_id=OTHER_SESSION_ID,
            sequence=2,
            custom_properties={
                "token_usage": {
                    "source": "openai",
                    "input_tokens": 20,
                    "output_tokens": 7,
                    "reasoning_tokens": 3,
                    "total_tokens": 30,
                }
            },
        )
        create_event(
            "75000000-0000-0000-0000-000000000003",
            sequence=3,
        )
        create_event(
            "75000000-0000-0000-0000-000000000004",
            sequence=4,
            custom_properties={
                "token_usage": {
                    "source": "estimated",
                    "input_tokens_estimated": "not-a-number",
                    "total_tokens_estimated": -1,
                }
            },
        )
        create_event(
            "75000000-0000-0000-0000-000000000005",
            sequence=5,
            custom_properties={"token_usage": "malformed"},
            metadata={
                "token_usage": {
                    "source": "reported",
                    "total_tokens": "9",
                }
            },
        )

        response = self.get()

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["billing_grade"])
        self.assertEqual(body["totals"]["event_count"], 5)
        self.assertEqual(body["totals"]["events_with_usage"], 3)
        self.assertEqual(body["totals"]["events_without_usage"], 2)
        self.assertEqual(body["totals"]["coverage_ratio"], 0.6)
        self.assertEqual(
            body["totals"]["sources"]["estimated"],
            {
                "event_count": 1,
                "input_tokens": 10,
                "output_tokens": 5,
                "reasoning_tokens": 0,
                "total_tokens": 15,
            },
        )
        self.assertEqual(
            body["totals"]["sources"]["reported"],
            {
                "event_count": 2,
                "input_tokens": 20,
                "output_tokens": 7,
                "reasoning_tokens": 3,
                "total_tokens": 39,
            },
        )
        agents = {item["agent_id"]: item for item in body["agents"]}
        self.assertEqual(agents[AGENT_ID]["events_with_usage"], 2)
        self.assertEqual(agents[AGENT_ID]["events_without_usage"], 2)
        self.assertEqual(agents[OTHER_AGENT_ID]["events_with_usage"], 1)

    def test_total_prefers_explicit_total_and_falls_back_to_components(self):
        create_event(
            "76000000-0000-0000-0000-000000000001",
            custom_properties={
                "token_usage": {
                    "source": "provider",
                    "input_tokens": 10,
                    "output_tokens": 20,
                    "total_tokens": 100,
                }
            },
        )
        create_event(
            "76000000-0000-0000-0000-000000000002",
            sequence=2,
            custom_properties={
                "token_usage": {
                    "source": "reported",
                    "input_tokens": 2,
                    "output_tokens": 3,
                }
            },
        )
        create_event(
            "76000000-0000-0000-0000-000000000003",
            sequence=3,
            custom_properties={
                "token_usage": {
                    "source": "estimated",
                    "input_tokens_estimated": 4,
                    "reasoning_tokens_estimated": 6,
                }
            },
        )

        sources = self.get().json()["totals"]["sources"]

        self.assertEqual(sources["reported"]["total_tokens"], 105)
        self.assertEqual(sources["estimated"]["total_tokens"], 10)

    @patch(
        "events.views.validate_agent_run_access",
        return_value={"ok": True, "run": {"id": RUN_ID}},
    )
    def test_date_and_run_filters_are_combined(self, run_access):
        today = timezone.now()
        create_event(
            "77000000-0000-0000-0000-000000000001",
            event_time=today,
        )
        create_event(
            "77000000-0000-0000-0000-000000000002",
            event_time=today - timedelta(days=2),
            sequence=2,
        )
        create_event(
            "77000000-0000-0000-0000-000000000003",
            run_id=OTHER_RUN_ID,
            event_time=today,
            sequence=3,
        )

        day = today.date().isoformat()
        response = self.get(
            {
                "start_date": day,
                "end_date": day,
                "run_id": RUN_ID,
            }
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["totals"]["event_count"], 1)
        self.assertEqual(
            response.json()["filters"],
            {
                "start_date": day,
                "end_date": day,
                "run_id": RUN_ID,
            },
        )
        run_access.assert_called_once_with(RUN_ID, PROJECT_ID, "user-jwt")

    def test_invalid_date_filters_are_rejected(self):
        invalid = self.get({"start_date": "08/18/2026"})
        reversed_range = self.get(
            {
                "start_date": "2026-08-19",
                "end_date": "2026-08-18",
            }
        )

        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(reversed_range.status_code, 400)

    def test_project_authorization_and_query_scope_block_cross_project_data(self):
        create_event("78000000-0000-0000-0000-000000000001")
        create_event(
            "78000000-0000-0000-0000-000000000002",
            project_id=OTHER_PROJECT_ID,
            sequence=2,
        )

        scoped = self.get()
        denied_response = Mock()
        denied_response.status_code = 403
        denied_response.json.return_value = {
            "status": 0,
            "status_description": "forbidden",
        }
        denied = self.get(auth_response=denied_response)

        self.assertEqual(scoped.status_code, 200)
        self.assertEqual(scoped.json()["totals"]["event_count"], 1)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["status_description"], "forbidden")


class RunReadApiTests(TestCase):
    def get(self, path, params=None):
        return self.client.get(
            path,
            params or {"run_id": RUN_ID},
            HTTP_X_OTAS_USER_TOKEN="user-jwt",
            HTTP_X_OTAS_PROJECT_ID=PROJECT_ID,
        )

    def auth_context(self, *, run_access=None):
        return (
            patch(
                "decorators.requests.post",
                return_value=project_auth_response(),
            ),
            patch(
                "events.views.validate_agent_run_access",
                return_value=run_access or {"ok": True, "run": {"id": RUN_ID}},
            ),
        )

    def test_cross_agent_events_require_project_not_agent_authorization(self):
        create_event(
            "70000000-0000-0000-0000-000000000001",
            agent_id=AGENT_ID,
        )
        create_event(
            "70000000-0000-0000-0000-000000000002",
            agent_id=OTHER_AGENT_ID,
            session_id=OTHER_SESSION_ID,
            sequence=2,
        )
        create_event(
            "70000000-0000-0000-0000-000000000003",
            project_id=OTHER_PROJECT_ID,
            sequence=3,
        )
        project_patch, run_patch = self.auth_context()
        with project_patch, run_patch:
            response = self.get("/api/v1/agent/run/events/")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["count"], 2)
        self.assertEqual(
            {event["agent_id"] for event in body["events"]},
            {AGENT_ID, OTHER_AGENT_ID},
        )

    def test_run_lookup_failure_is_explicit(self):
        project_patch, run_patch = self.auth_context(
            run_access={
                "ok": False,
                "http_status": 503,
                "status_description": "run_auth_service_error",
            }
        )
        with project_patch, run_patch:
            response = self.get("/api/v1/agent/run/events/")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json()["status_description"],
            "run_auth_service_error",
        )

    def test_summary_computes_counts_latency_handoffs_and_labeled_tokens(self):
        base = timezone.now() - timedelta(seconds=10)
        first = create_event(
            "71000000-0000-0000-0000-000000000001",
            event_time=base,
            latency_ms=100,
            event_type="handoff.proposed",
            handoff_id=HANDOFF_ID,
            custom_properties={
                "token_usage": {
                    "source": "estimated",
                    "input_tokens_estimated": 10,
                }
            },
        )
        create_event(
            "71000000-0000-0000-0000-000000000002",
            agent_id=OTHER_AGENT_ID,
            session_id=OTHER_SESSION_ID,
            event_time=base + timedelta(seconds=2),
            latency_ms=300,
            event_type="handoff.accepted",
            handoff_id=HANDOFF_ID,
            outcome="failure",
            attempt=2,
            sequence=2,
            status_code=500,
            error="failed",
            custom_properties={
                "token_usage": {
                    "source": "client",
                    "output_tokens": 20,
                }
            },
        )
        create_event(
            "71000000-0000-0000-0000-000000000003",
            event_time=base + timedelta(seconds=1),
            latency_ms=200,
            sequence=3,
        )
        first.refresh_from_db()

        project_patch, run_patch = self.auth_context()
        with project_patch, run_patch:
            response = self.get("/api/v1/agent/run/summary/")
        self.assertEqual(response.status_code, 200)
        summary = response.json()["summary"]
        self.assertEqual(summary["agent_count"], 2)
        self.assertEqual(summary["session_count"], 2)
        self.assertEqual(summary["event_count"], 3)
        self.assertEqual(summary["error_count"], 1)
        self.assertEqual(summary["failure_count"], 1)
        self.assertEqual(summary["attempt_count"], 2)
        self.assertEqual(summary["retry_count"], 1)
        self.assertEqual(summary["handoff_count"], 1)
        self.assertEqual(summary["handoff_wait_ms"]["measured_count"], 1)
        self.assertEqual(summary["handoff_wait_ms"]["total"], 2000)
        self.assertEqual(summary["wall_latency_ms"], 2300)
        self.assertEqual(summary["total_active_latency_ms"], 600)
        self.assertIn("p95", summary["ingestion_lag_ms"])
        self.assertEqual(
            summary["token_totals"],
            [
                {
                    "metric": "input_tokens_estimated",
                    "label": "estimated",
                    "total": 10,
                },
                {
                    "metric": "output_tokens",
                    "label": "reported",
                    "total": 20,
                },
            ],
        )
        self.assertFalse(summary["token_totals_billing_grade"])

    def test_critical_path_is_longest_weighted_lineage(self):
        base = timezone.now()
        root = create_event(
            "72000000-0000-0000-0000-000000000001",
            event_time=base,
            latency_ms=5,
        )
        long_child = create_event(
            "72000000-0000-0000-0000-000000000002",
            event_time=base + timedelta(milliseconds=5),
            latency_ms=10,
            parent_event_id=root.event_id,
            sequence=2,
        )
        create_event(
            "72000000-0000-0000-0000-000000000003",
            event_time=base + timedelta(milliseconds=5),
            latency_ms=10,
            parent_event_id=root.event_id,
            sequence=3,
        )
        leaf = create_event(
            "72000000-0000-0000-0000-000000000004",
            event_time=base + timedelta(milliseconds=15),
            latency_ms=4,
            parent_event_id=long_child.event_id,
            sequence=4,
        )

        project_patch, run_patch = self.auth_context()
        with project_patch, run_patch:
            response = self.get("/api/v1/agent/run/critical-path/")
        body = response.json()
        self.assertTrue(body["valid"])
        self.assertEqual(body["total_latency_ms"], 19)
        self.assertEqual(
            [event["event_id"] for event in body["critical_path"]],
            [str(root.event_id), str(long_child.event_id), str(leaf.event_id)],
        )

    def test_cycle_and_incomplete_lineage_never_claim_a_path(self):
        first_id = uuid.UUID("73000000-0000-0000-0000-000000000001")
        second_id = uuid.UUID("73000000-0000-0000-0000-000000000002")
        create_event(first_id, parent_event_id=second_id)
        create_event(second_id, parent_event_id=first_id, sequence=2)
        project_patch, run_patch = self.auth_context()
        with project_patch, run_patch:
            response = self.get("/api/v1/agent/run/critical-path/")
        result = response.json()
        self.assertEqual(result["status_description"], "critical_path_unavailable")
        self.assertFalse(result["valid"])
        self.assertIn("cycle_detected", result["issues"])
        self.assertIsNone(result["critical_path"])

        BackendEvent.objects.all().delete()
        missing_id = uuid.UUID("73000000-0000-0000-0000-000000000099")
        create_event(first_id, parent_event_id=missing_id)
        project_patch, run_patch = self.auth_context()
        with project_patch, run_patch:
            response = self.get("/api/v1/agent/run/critical-path/")
        result = response.json()
        self.assertFalse(result["valid"])
        self.assertEqual(result["issues"], ["incomplete_lineage"])
        self.assertEqual(result["missing_parent_event_ids"], [str(missing_id)])
        self.assertIsNone(result["critical_path"])

    def test_equal_weight_paths_use_stable_event_id_tie_breaking(self):
        higher_id = "74000000-0000-0000-0000-000000000002"
        lower_id = "74000000-0000-0000-0000-000000000001"
        create_event(higher_id, latency_ms=10)
        create_event(lower_id, latency_ms=10, sequence=2)

        result = _critical_path_for_events(
            BackendEvent.objects.filter(agent_run_id=RUN_ID)
        )
        self.assertTrue(result["valid"])
        self.assertEqual(
            [event["event_id"] for event in result["critical_path"]],
            [lower_id],
        )
