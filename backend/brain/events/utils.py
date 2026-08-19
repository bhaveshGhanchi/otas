from .models import BackendEvent
from .tracing import current_trace_ids
import jwt
import requests
from constants import AGENT_RUN_DETAIL_API
from django.conf import settings
from django.db.models import Aggregate
from django.db.models.fields import FloatField

SDK_AUTH_URL = getattr(settings, 'SDK_AUTH_URL', 'http://uasam-backend:8000/api/project/v1/sdk/backend/key/authenticate/')
AGENT_AUTH_URL = getattr(settings, 'AGENT_AUTH_URL', 'http://uasam-backend:8000/api/agent/v1/auth/verify/')

def validate_agent_session_token(token):
    """
    Gets and validates an agent session JWT token.
    Returns with agent_session_id and agent_id on success, None on failure.
    """
    try:
        payload = jwt.decode(token, settings.JWT_SECRET, algorithms=['HS256'])

        agent_session_id = payload.get('agent_session_id')
        agent_id = payload.get('agent_id')

        if not agent_session_id or not agent_id:
            return None

        return {
            'agent_session_id': agent_session_id,
            'agent_id': agent_id,
            'agent_run_id': payload.get('agent_run_id'),
            'project_id': payload.get('project_id'),
            'handoff_id': payload.get('handoff_id'),
        }

    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return None


def verify_sdk_key(sdk_key):
    """
    Calls the UASAM service to verify the SDK key.
    Returns project info dict if valid, None if invalid.
    """
    try:
        headers = {"X-OTAS-SDK-KEY": sdk_key}
        resp = requests.post(SDK_AUTH_URL, headers=headers)
        print(f"response: {resp}")
        if resp.status_code == 200:
            data = resp.json()
            print(f"response data: {data}")
            if data.get("status") == 1:
                print(f'project: {data["response"]["project"]}')
                return data["response"]["project"]
        return None
    except Exception:
        return None

def build_event_kwargs(token_data, project_info, body, optional_fields, *, event_id=None):
    """
    Build JSON-serializable fields for an SDK event.
    """
    event_kwargs = {
        'agent_session_id': token_data['agent_session_id'],
        'agent_id': token_data['agent_id'],
        'project_id': project_info['id'],
        'path': body['path'],
        'method': body['method'],
        'status_code': body['status_code'],
        'latency_ms': body['latency_ms'],
    }
    if event_id:
        event_kwargs['event_id'] = str(event_id)
    for field in optional_fields:
        if field in body:
            event_kwargs[field] = body[field]
    _attach_trace_ids(event_kwargs, body)
    return event_kwargs


def build_event_and_save(token_data, project_info, body, optional_fields):
    """Build and synchronously persist an SDK event."""
    return BackendEvent.objects.create(
        **build_event_kwargs(token_data, project_info, body, optional_fields)
    )

def validate_agent_key(agent_key):
    """
    Validates an agent key by calling the uasam agent auth verify endpoint.
    Returns agent_id and project_id on success, None on failure.
    """
    try:
        endpoint = AGENT_AUTH_URL  # Use directly, do not append path
        headers = {
            'X-OTAS-AGENT-KEY': agent_key,
        }
        response = requests.post(endpoint, headers=headers, json={}, timeout=5)
        if response.status_code == 200:
            data = response.json()
            if data.get('status') == 1:
                agent_data = data.get('response', {})
                agent_id = agent_data.get('agent', {}).get('id')
                project_id = agent_data.get('project_id')
                if not agent_id or not project_id:
                    return None
                return {
                    'agent_id': agent_id,
                    'project_id': project_id,
                    'agent_name': agent_data.get('agent', {}).get('name'),
                    'provider': agent_data.get('agent', {}).get('provider'),
                }
        return None
    except (requests.RequestException, Exception):
        return None


def validate_agent_run_access(run_id, project_id, user_token):
    """
    Verify that a run exists in the authenticated project.

    Brain does not own the run record, so this lookup is intentionally isolated
    behind one function that can be mocked in tests. Failures are explicit;
    callers must not silently treat an unavailable UASAM service as approval.
    """
    try:
        response = requests.get(
            AGENT_RUN_DETAIL_API.format(run_id=run_id),
            headers={
                "X-OTAS-USER-TOKEN": user_token,
                "X-OTAS-PROJECT-ID": str(project_id),
            },
            timeout=5,
        )
    except requests.exceptions.Timeout:
        return {
            "ok": False,
            "http_status": 503,
            "status_description": "run_auth_service_timeout",
        }
    except requests.exceptions.RequestException:
        return {
            "ok": False,
            "http_status": 503,
            "status_description": "run_auth_service_error",
        }

    try:
        data = response.json()
    except ValueError:
        return {
            "ok": False,
            "http_status": 502,
            "status_description": "run_auth_service_invalid_response",
        }

    if response.status_code != 200:
        return {
            "ok": False,
            "http_status": response.status_code,
            "status_description": data.get(
                "status_description",
                "run_access_denied",
            ),
        }

    response_data = data.get("response", {})
    run_data = response_data.get("run", response_data)
    if not isinstance(run_data, dict):
        run_data = {}
    returned_run_id = run_data.get("id") or run_data.get("run_id")
    returned_project_id = run_data.get("project_id")

    if data.get("status") != 1 or not returned_run_id or not returned_project_id:
        return {
            "ok": False,
            "http_status": 502,
            "status_description": "run_auth_service_invalid_response",
        }
    if (
        str(returned_run_id) != str(run_id)
        or str(returned_project_id) != str(project_id)
    ):
        return {
            "ok": False,
            "http_status": 403,
            "status_description": "run_project_mismatch",
        }

    return {"ok": True, "run": run_data}

def build_agent_event_kwargs(
    agent_info,
    body,
    optional_fields,
    *,
    agent_session_id,
    event_id=None,
):
    """
    Build JSON-serializable fields for an agent event.
    """
    event_kwargs = {
        'agent_session_id': agent_session_id,
        'agent_id': agent_info['agent_id'],
        'project_id': agent_info['project_id'],
        'path': body['path'],
        'method': body['method'],
        'status_code': body['status_code'],
        'latency_ms': body['latency_ms'],
    }
    if event_id:
        event_kwargs['event_id'] = str(event_id)
    for field in optional_fields:
        if field in body:
            event_kwargs[field] = body[field]
    _attach_trace_ids(event_kwargs, body)
    return event_kwargs


def build_agent_event_and_save(agent_info, body, optional_fields, *, agent_session_id):
    """Build and synchronously persist an agent event."""
    return BackendEvent.objects.create(
        **build_agent_event_kwargs(
            agent_info,
            body,
            optional_fields,
            agent_session_id=agent_session_id,
        )
    )


def _attach_trace_ids(event_kwargs, body):
    trace_id, span_id = current_trace_ids()
    event_kwargs["trace_id"] = trace_id or body.get("trace_id")
    event_kwargs["span_id"] = span_id or body.get("span_id")



class Percentile(Aggregate):
    function = "PERCENTILE_CONT"
    name = "Percentile"
    output_field = FloatField() # type: ignore
    template = "%(function)s(%(percentile)s) WITHIN GROUP (ORDER BY %(expressions)s)"

    def __init__(self, expression, percentile, **extra):
        super().__init__(expression, percentile=percentile, **extra)