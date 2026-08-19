import json
import jwt # type: ignore
import logging
import uuid
from datetime import datetime, timedelta
from django.http import JsonResponse
from django.views import View
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.shortcuts import render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.shortcuts import render
from django.core.exceptions import ValidationError


from decorators import agent_authenticator, user_project_auth_required
from users.constants import JWT_SECRET
from tracing import current_traceparent, session_span
from .models import AgentSession, Agent, AgentHandoff, AgentKey, AgentRun
from projects.models import UserProjectMapping

logger = logging.getLogger(__name__)


def _error(description, status=400, **extra):
    payload = {"status": 0, "status_description": description}
    payload.update(extra)
    return JsonResponse(payload, status=status)


def _body(request):
    try:
        value = json.loads(request.body or "{}")
    except json.JSONDecodeError as exc:
        raise ValidationError("invalid_json") from exc
    if not isinstance(value, dict):
        raise ValidationError("invalid_json")
    return value


def _json_object(value, field_name):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError({field_name: "Must be a JSON object."})
    return value


def _nullable_idempotency_key(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError({"idempotency_key": "Must be a string."})
    value = value.strip()
    if len(value) > 255:
        raise ValidationError({"idempotency_key": "Must be at most 255 characters."})
    return value or None


def _request_traceparent(request, body=None):
    if body and body.get("traceparent"):
        return str(body["traceparent"])
    return request.headers.get("traceparent", "")


def _request_trace_id(request, body):
    trace_id = body.get("trace_id")
    if trace_id is not None:
        trace_id = str(trace_id).strip()
        if len(trace_id) > 64:
            raise ValidationError({"trace_id": "Must be at most 64 characters."})
        return trace_id
    traceparent = _request_traceparent(request, body)
    parts = traceparent.split("-")
    return parts[1] if len(parts) == 4 and len(parts[1]) == 32 else ""


def _iso(value):
    return value.isoformat() if value else None


def _serialize_run(agent_run):
    return {
        "id": str(agent_run.id),
        "project_id": str(agent_run.project_id),
        "root_agent_id": str(agent_run.root_agent_id) if agent_run.root_agent_id else None,
        "status": agent_run.status,
        "idempotency_key": agent_run.idempotency_key,
        "trace_id": agent_run.trace_id,
        "started_at": _iso(agent_run.started_at),
        "ended_at": _iso(agent_run.ended_at),
        "summary": agent_run.summary,
        "meta": agent_run.meta,
        "created_by_user_id": (
            str(agent_run.created_by_user_id) if agent_run.created_by_user_id else None
        ),
        "created_by_agent_id": (
            str(agent_run.created_by_agent_id) if agent_run.created_by_agent_id else None
        ),
        "created_at": agent_run.created_at.isoformat(),
    }


def _serialize_session(session):
    return {
        "id": str(session.id),
        "agent_id": str(session.agent_id),
        "agent_key_id": str(session.agent_key_id) if session.agent_key_id else None,
        "agent_run_id": str(session.run_id) if session.run_id else None,
        "parent_session_id": (
            str(session.parent_session_id) if session.parent_session_id else None
        ),
        "handoff_id": str(session.handoff_id) if session.handoff_id else None,
        "role": session.role,
        "status": session.status,
        "attempt": session.attempt,
        "sequence": session.sequence,
        "created_at": session.created_at.isoformat(),
        "ended_at": _iso(session.ended_at),
        "meta": session.meta,
    }


def _serialize_handoff(handoff):
    return {
        "id": str(handoff.id),
        "run_id": str(handoff.run_id),
        "from_session_id": str(handoff.from_session_id),
        "from_agent_id": str(handoff.from_agent_id),
        "to_agent_id": str(handoff.to_agent_id),
        "to_session_id": str(handoff.to_session_id) if handoff.to_session_id else None,
        "status": handoff.status,
        "reason": handoff.reason,
        "payload": handoff.payload,
        "idempotency_key": handoff.idempotency_key,
        "traceparent": handoff.traceparent,
        "created_at": handoff.created_at.isoformat(),
        "accepted_at": _iso(handoff.accepted_at),
        "completed_at": _iso(handoff.completed_at),
    }


def _session_response(agent_session, traceparent, idempotent_replay=False):
    payload = {
        "agent_session_id": str(agent_session.id),
        "agent_id": str(agent_session.agent_id),
        "project_id": str(agent_session.agent.project_id),
        "agent_run_id": str(agent_session.run_id) if agent_session.run_id else None,
        "parent_session_id": (
            str(agent_session.parent_session_id) if agent_session.parent_session_id else None
        ),
        "handoff_id": str(agent_session.handoff_id) if agent_session.handoff_id else None,
        "exp": datetime.utcnow() + timedelta(days=30),
        "iat": datetime.utcnow(),
    }
    jwt_token = jwt.encode(payload, JWT_SECRET, algorithm="HS256")
    return JsonResponse({
        "status": 1,
        "status_description": "agent_session_created",
        "response": {
            "Header_value": "X-OTAS-AGENT-SESSION-TOKEN",
            "agent_session_id": str(agent_session.id),
            "jwt_token": jwt_token,
            "traceparent": traceparent or None,
            "idempotent_replay": idempotent_replay,
        }
    }, status=200)


@method_decorator(user_project_auth_required, name='dispatch')
class AgentCreateView(View):
    """
    POST /api/agent/v1/create/
    
    Create a new Agent and Agent SDK key for a project.
    
    Headers:
    - X-OTAS-USER-TOKEN: User JWT token
    - X-OTAS-PROJECT-ID: Project UUID
    
    Body: {
            "agnet_name": "backend agent",
            "agent_description": "Does some xyz on some abc",
            "agent_provider": "Anthropic"
            }

    """
    def post(self, request, *args, **kwargs):
        user = request.user
        project = request.project
        privilege = request.privilege

        if privilege != UserProjectMapping.PRIVILEGE_ADMIN:
            return JsonResponse({
                "status": 0,
                "status_description": "forbidden"
            }, status=403)

        try:
            body = json.loads(request.body or "{}")
        except json.JSONDecodeError:
            print("Invalid JSON in request body")
            return JsonResponse({
                "status": 0,
                "status_description": "agent_creation_failed"
            }, status=400)

        name = body.get("agent_name")
        description = body.get("agent_description", "")
        provider = body.get("agent_provider")

        if not name or not provider:
            print("Missing required fields: Name and Provider")
            return JsonResponse({
                "status": 0,
                "status_description": "agent_creation_failed"
            }, status=400)

        try:
            with transaction.atomic():

                agent = Agent.objects.create(
                    name=name.strip(),
                    description=description.strip(),
                    provider=provider.strip(),
                    project=project,
                    created_by=user,
                    created_at=timezone.now(),
                )

                full_key, prefix = AgentKey.generate_key()

                expires_at = timezone.now() + timezone.timedelta(days=30)

                agent_key = AgentKey.objects.create(
                    prefix=prefix,
                    agent=agent,
                    created_at=timezone.now(),
                    expires_at=expires_at,
                    active=True
                )

                agent_key.hash_key(full_key)
                agent_key.save()

            return JsonResponse({
                "status": 1,
                "status_description": "agent_created",
                "response": {
                    "agent": {
                        "id": str(agent.id),
                        "name": agent.name,
                        "description": agent.description,
                        "provider": agent.provider,
                        "project_id": str(project.id),
                        "created_by": str(user.id),
                        "created_at": agent.created_at.isoformat(),
                    },
                    "agent_key": {
                        "id": str(agent_key.id),
                        "prefix": agent_key.prefix,
                        "api_key": full_key,  
                        "agent_id": str(agent.id),
                        "created_at": agent_key.created_at.isoformat(),
                        "expires_at": agent_key.expires_at.isoformat(), # type: ignore
                        "active": agent_key.active
                    }
                }
            }, status=201)

        except Exception:
            logger.exception("Agent creation failed")
            print("Exception during agent creation")
            return JsonResponse({
                "status": 0,
                "status_description": "agent_creation_failed"
            }, status=400)

@method_decorator(agent_authenticator, name='dispatch')
class CreateAgentSessionViewV1(View):
    """
    POST /api/agent/v1/session/create
    Header: X-OTAS-AGENT-KEY
    Body: {"meta": {...}}
    """

    def post(self, request, *args, **kwargs):
        try:
            body = _body(request)
            meta = _json_object(body.get("meta", {}), "meta")
            idempotency_key = _nullable_idempotency_key(body.get("idempotency_key"))
            attempt = body.get("attempt", 1)
            if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
                raise ValidationError({"attempt": "Must be an integer greater than or equal to 1."})
        except ValidationError as exc:
            description = "invalid_json" if "invalid_json" in str(exc) else "invalid_session_payload"
            return _error(description, 400, errors=exc.messages)

        try:
            with session_span(
                request,
                "otas.session.create",
                {"otas.agent_id": str(request.agent.id)},
            ):
                traceparent = request.headers.get("traceparent") or current_traceparent()
                if traceparent:
                    meta = dict(meta)
                    meta.setdefault("traceparent", traceparent)
                if idempotency_key:
                    meta.setdefault("idempotency_key", idempotency_key)

                with transaction.atomic():
                    project = request.agent.project
                    agent_run = None
                    parent_session = None
                    handoff = None

                    run_id = body.get("agent_run_id")
                    if run_id:
                        agent_run = AgentRun.objects.filter(
                            id=run_id,
                            project=project,
                        ).first()
                        if not agent_run:
                            return _error("agent_run_not_found_or_no_access", 403)

                    parent_session_id = body.get("parent_session_id")
                    if parent_session_id:
                        parent_session = (
                            AgentSession.objects
                            .select_related("agent", "run")
                            .filter(id=parent_session_id, agent__project=project)
                            .first()
                        )
                        if not parent_session:
                            return _error("parent_session_not_found_or_no_access", 403)
                        if agent_run and parent_session.run_id != agent_run.id:
                            return _error("parent_session_run_mismatch", 400)
                        if not agent_run:
                            agent_run = parent_session.run

                    handoff_id = body.get("handoff_id")
                    if handoff_id:
                        handoff = (
                            AgentHandoff.objects
                            .select_for_update()
                            .select_related("run", "from_session", "to_agent")
                            .filter(id=handoff_id, run__project=project)
                            .first()
                        )
                        if not handoff:
                            return _error("handoff_not_found_or_no_access", 403)
                        if handoff.to_agent_id != request.agent.id:
                            return _error("handoff_target_mismatch", 403)
                        if handoff.status not in (
                            AgentHandoff.Status.ACCEPTED,
                            AgentHandoff.Status.COMPLETED,
                        ):
                            return _error("handoff_not_accepted", 409)
                        if agent_run and handoff.run_id != agent_run.id:
                            return _error("handoff_run_mismatch", 400)
                        if not agent_run:
                            agent_run = handoff.run
                        if parent_session and parent_session.id != handoff.from_session_id:
                            return _error("handoff_parent_mismatch", 400)
                        if not parent_session:
                            parent_session = handoff.from_session
                        if handoff.to_session_id:
                            existing = handoff.to_session
                            if (
                                idempotency_key
                                and existing
                                and existing.meta.get("idempotency_key") == idempotency_key
                            ):
                                return _session_response(existing, traceparent, True)
                            return _error("handoff_already_has_session", 409)

                    role_default = AgentSession.Role.WORKER
                    if agent_run and not parent_session:
                        role_default = AgentSession.Role.ROOT
                    elif parent_session or handoff:
                        role_default = AgentSession.Role.DELEGATE
                    role = body.get("role", role_default)
                    if role not in AgentSession.Role.values:
                        return _error("invalid_session_role", 400)

                    sequence = 0
                    if agent_run:
                        maximum = (
                            AgentSession.objects
                            .filter(run=agent_run)
                            .aggregate(maximum=Max("sequence"))["maximum"]
                        )
                        sequence = (maximum if maximum is not None else -1) + 1

                    agent_session = AgentSession(
                        agent=request.agent,
                        agent_key=request.agent_key,
                        run=agent_run,
                        parent_session=parent_session,
                        handoff=handoff,
                        role=role,
                        attempt=attempt,
                        sequence=sequence,
                        meta=meta,
                    )
                    agent_session.full_clean()
                    agent_session.save()

                    if handoff:
                        handoff.to_session = agent_session
                        handoff.save(update_fields=["to_session"])

                return _session_response(agent_session, traceparent)
        except (ValidationError, ValueError, TypeError) as exc:
            return _error("invalid_session_lineage", 400, errors=getattr(exc, "messages", [str(exc)]))
        except IntegrityError:
            return _error("session_lineage_conflict", 409)
        except Exception as e:
            logger.exception("Agent session creation failed")
            return JsonResponse({
                "status": 0,
                "status_description": f"server_error: {str(e)}"
            }, status=500)

@method_decorator(user_project_auth_required, name='dispatch')
class AgentListView(View):
    """
    GET /api/agent/v1/list/

    Headers:
        X-OTAS-USER-TOKEN
        X-OTAS-PROJECT-ID
    """

    def get(self, request, *args, **kwargs):
        project = request.project

        agents = (
            Agent.objects
            .filter(project=project, is_active=True)
            .prefetch_related("keys")
        )

        agent_list = []

        for agent in agents:
            keys = agent.keys.filter(active=True) # type: ignore

            key_data = []
            for key in keys:
                key_data.append({
                    "id": str(key.id),
                    "prefix": key.prefix,
                    "name": key.name,
                    "created_at": key.created_at.isoformat(),
                    "expires_at": key.expires_at.isoformat() if key.expires_at else None,
                    "active": key.active,
                })

            agent_list.append({
                "id": str(agent.id),
                "name": agent.name,
                "description": agent.description,
                "provider": agent.provider,
                "created_at": agent.created_at.isoformat(),
                "created_by": str(agent.created_by_id), # type: ignore
                "is_active": agent.is_active,
                "agent_keys": key_data,
            })

        return JsonResponse({
            "status": 1,
            "status_description": "agents_listed",
            "response": {
                "project_id": str(project.id),
                "agents": agent_list
            }
        }, status=200)

@method_decorator(user_project_auth_required, name='dispatch')
class AgentSessionListView(View):
    """
    GET /api/agent/v1/sessions/list/

    Param:
        "agent_id": "<uuid>"
    """

    def get(self, request, *args, **kwargs):
        project = request.project

        agent_id = request.GET.get("agent_id")
        if not agent_id:
            return JsonResponse({
                "status": 0,
                "status_description": "agent_id_required"
            }, status=400)

        try:
            agent_uuid = uuid.UUID(agent_id)
            agent = Agent.objects.get(
                id=agent_uuid,
                project=project,
                is_active=True
            )
        except (ValueError, Agent.DoesNotExist):
            return JsonResponse({
                "status": 0,
                "status_description": "agent_not_found_or_no_access"
            }, status=403)

        sessions = (
            AgentSession.objects
            .filter(agent=agent)
            .select_related("agent_key")
            .order_by("-created_at")
        )

        session_list = []

        for session in sessions:
            session_list.append({
                "id": str(session.id),
                "agent_key_id": str(session.agent_key_id) if session.agent_key else None, # type: ignore
                "created_at": session.created_at.isoformat(),
                "meta": session.meta,
            })

        return JsonResponse({
            "status": 1,
            "status_description": "agent_sessions_listed",
            "response": {
                "agent_id": str(agent.id),
                "sessions": session_list
            }
        }, status=200)
    
@method_decorator(user_project_auth_required, name='dispatch')
class AgentKeyCreateView(View):
    """
    POST /api/agent/v1/agents/key/create/
    
    Generate a new SDK key for an existing Agent.
    
    Headers:
    - X-OTAS-USER-TOKEN: User JWT token
    - X-OTAS-PROJECT-ID: Project UUID
    
    Body: { "agent_id": "<uuid>" }
    """
    def post(self, request, *args, **kwargs):
        user = request.user
        project = request.project
        privilege = request.privilege

        # Ensure only admins can create/renew keys
        if privilege != UserProjectMapping.PRIVILEGE_ADMIN:
            return JsonResponse({
                "status": 0,
                "status_description": "forbidden"
            }, status=403)

        try:
            body = json.loads(request.body or "{}")
            agent_id = body.get("agent_id")
        except json.JSONDecodeError:
            return JsonResponse({
                "status": 0,
                "status_description": "invalid_json"
            }, status=400)

        if not agent_id:
            return JsonResponse({
                "status": 0,
                "status_description": "agent_id_required"
            }, status=400)

        try:
            # Verify the agent exists and belongs to the project
            agent = Agent.objects.get(id=agent_id, project=project, is_active=True)
            
            with transaction.atomic():
                # revoke any earlier valid key for this agent before issuing a new one
                AgentKey.objects.filter(agent=agent, active=True).update(active=False, revoked_at=timezone.now())

                full_key, prefix = AgentKey.generate_key()
                expires_at = timezone.now() + timezone.timedelta(days=30)

                agent_key = AgentKey.objects.create(
                    prefix=prefix,
                    agent=agent,
                    created_at=timezone.now(),
                    expires_at=expires_at,
                    active=True
                )

                agent_key.hash_key(full_key)
                agent_key.save()

            return JsonResponse({
                "status": 1,
                "status_description": "agent_key_created",
                "response": {
                    "agent_id": str(agent.id),
                    "agent_key": {
                        "id": str(agent_key.id),
                        "prefix": agent_key.prefix,
                        "api_key": full_key,
                        "created_at": agent_key.created_at.isoformat(),
                        "expires_at": agent_key.expires_at.isoformat(),  # type: ignore
                        "active": agent_key.active
                    }
                }
            }, status=201)
        except (Agent.DoesNotExist, ValidationError, ValueError):
            return JsonResponse({
                "status": 0, 
                "status_description": "agent_not_found_or_invalid_id"
            }, status=404)
        except Exception as e:
            logger.exception("Agent key creation failed")
            return JsonResponse({
                "status": 0,
                "status_description": "server_error"
            }, status=500)
        


@method_decorator(user_project_auth_required, name='dispatch')
class AgentKeyRevokeView(View):
    """
    POST /api/agent/v1/agents/key/revoke/
    Revokes an existing SDK key for the given agent. Only project admins can call it.

    Body: { "agent_key_id": "<uuid>" }
    """
    def post(self, request, *args, **kwargs):
        user = request.user
        project = request.project
        privilege = request.privilege

        if privilege != UserProjectMapping.PRIVILEGE_ADMIN:
            return JsonResponse({"status":0,"status_description":"forbidden"}, status=403)

        try:
            body = json.loads(request.body or "{}")
            key_id = body.get("agent_key_id")
        except json.JSONDecodeError:
            return JsonResponse({"status":0,"status_description":"invalid_json"}, status=400)

        if not key_id:
            return JsonResponse({"status":0,"status_description":"agent_key_id_required"}, status=400)

        try:
            agent_key = AgentKey.objects.get(id=key_id, agent__project=project, active=True)
            agent_key.active = False
            agent_key.revoked_at = timezone.now()
            agent_key.save()
            return JsonResponse({"status":1,"status_description":"agent_key_revoked","response":{"id":str(agent_key.id)}}, status=200)
        except AgentKey.DoesNotExist:
            return JsonResponse({"status":0,"status_description":"agent_key_not_found"}, status=404)
        except Exception:
            logger.exception("Agent key revoke failed")
            return JsonResponse({"status":0,"status_description":"server_error"}, status=500)
        
        
@method_decorator(agent_authenticator, name='dispatch')
class AgentAuthVerifyView(View):
    """
    POST /api/agent/v1/auth/verify/
    
    Validates an Agent Key and returns the associated Project and Agent info.
    Mirroring the behavior of the SDK authenticator.
    
    Header:
    - X-OTAS-AGENT-KEY: agent_prefix_secret
    
    Body: {} (Matches the SDK style where the key is in the header)
    """
    def post(self, request, *args, **kwargs):
        # request.agent and request.agent_key are populated by agent_authenticator
        agent = request.agent
        
        try:
            # Retrieve the project ID associated with this agent
            project_id = str(agent.project_id)
            
            return JsonResponse({
                "status": 1,
                "status_description": "authenticated",
                "response": {
                    "project_id": project_id,
                    "agent": {
                        "id": str(agent.id),
                        "name": agent.name,
                        "provider": agent.provider
                    },
                }
            }, status=200)
            
        except Exception as e:
            logger.exception("Agent auth verification failed")
            return JsonResponse({
                "status": 0,
                "status_description": "verification_failed"
            }, status=500)


@method_decorator(user_project_auth_required, name='dispatch')
class AgentUserAuthenticate(View):

    def post(self, request, *args, **kwargs):
        user = request.user
        project = request.project
        try:
            agent_id = request.headers.get("X-OTAS-AGENT-ID")

            if not agent_id:
                return JsonResponse(
                    {"status": 0, "status_description": "missing_agent_id"},
                    status=400,
                )

            # Check agent belongs to the project
            try:
                agent = Agent.objects.get(id=agent_id, project=project, is_active=True)
            except Agent.DoesNotExist:
                return JsonResponse(
                    {"status": 0, "status_description": "agent_not_found"},
                    status=404,
                )

            return JsonResponse(
                {
                    "status": 1,
                    "status_description": "authenticated",
                    "agent": {
                        "id": str(agent.id),
                        "name": agent.name,
                        "project_id": str(project.id),
                    },
                },
                status=200,
            )

        except Exception:
            logger.exception("Agent authenticate failed")
            return JsonResponse({"status": 0, "status_description": "server_error"}, status=500)


@method_decorator(agent_authenticator, name='dispatch')
class AgentRunCreateView(View):
    def post(self, request, *args, **kwargs):
        try:
            body = _body(request)
            idempotency_key = _nullable_idempotency_key(body.get("idempotency_key"))
            meta = _json_object(body.get("meta", {}), "meta")
            summary = _json_object(body.get("summary", {}), "summary")
            status = body.get("status", AgentRun.Status.RUNNING)
            if status not in (AgentRun.Status.PENDING, AgentRun.Status.RUNNING):
                return _error("invalid_run_status", 400)

            root_agent = request.agent
            if "root_agent_id" in body:
                root_agent_id = body.get("root_agent_id")
                if root_agent_id is None:
                    root_agent = None
                else:
                    root_agent = Agent.objects.filter(
                        id=root_agent_id,
                        project=request.agent.project,
                    ).first()
                    if not root_agent:
                        return _error("root_agent_not_found_or_no_access", 403)

            if idempotency_key:
                existing = AgentRun.objects.filter(
                    project=request.agent.project,
                    idempotency_key=idempotency_key,
                ).first()
                if existing:
                    return JsonResponse({
                        "status": 1,
                        "status_description": "agent_run_exists",
                        "response": {
                            "agent_run_id": str(existing.id),
                            "run": _serialize_run(existing),
                            "idempotent_replay": True,
                        },
                    }, status=200)

            trace_id = _request_trace_id(request, body)
            try:
                with transaction.atomic():
                    agent_run = AgentRun(
                        project=request.agent.project,
                        root_agent=root_agent,
                        status=status,
                        idempotency_key=idempotency_key,
                        trace_id=trace_id,
                        started_at=timezone.now() if status == AgentRun.Status.RUNNING else None,
                        summary=summary,
                        meta=meta,
                        created_by_agent=request.agent,
                    )
                    # The database constraint is the concurrency boundary for
                    # idempotency; model validation still checks project lineage.
                    agent_run.full_clean(validate_constraints=False)
                    agent_run.save()
            except IntegrityError:
                if idempotency_key:
                    existing = AgentRun.objects.filter(
                        project=request.agent.project,
                        idempotency_key=idempotency_key,
                    ).first()
                    if existing:
                        return JsonResponse({
                            "status": 1,
                            "status_description": "agent_run_exists",
                            "response": {
                                "agent_run_id": str(existing.id),
                                "run": _serialize_run(existing),
                                "idempotent_replay": True,
                            },
                        }, status=200)
                raise

            return JsonResponse({
                "status": 1,
                "status_description": "agent_run_created",
                "response": {
                    "agent_run_id": str(agent_run.id),
                    "run": _serialize_run(agent_run),
                    "idempotent_replay": False,
                },
            }, status=201)
        except ValidationError as exc:
            description = "invalid_json" if "invalid_json" in str(exc) else "invalid_run_payload"
            return _error(description, 400, errors=exc.messages)
        except (ValueError, TypeError):
            return _error("invalid_run_payload", 400)
        except Exception:
            logger.exception("Agent run creation failed")
            return _error("server_error", 500)


@method_decorator(agent_authenticator, name='dispatch')
class AgentRunCompleteView(View):
    def post(self, request, run_id, *args, **kwargs):
        try:
            body = _body(request)
            target_status = body.get("status", AgentRun.Status.SUCCEEDED)
            if target_status not in (
                AgentRun.Status.SUCCEEDED,
                AgentRun.Status.FAILED,
                AgentRun.Status.CANCELLED,
            ):
                return _error("invalid_run_completion_status", 400)
            summary = _json_object(body.get("summary", {}), "summary")
            meta_update = _json_object(body.get("meta", {}), "meta")

            with transaction.atomic():
                agent_run = (
                    AgentRun.objects
                    .select_for_update()
                    .filter(id=run_id, project=request.agent.project)
                    .first()
                )
                if not agent_run:
                    return _error("agent_run_not_found_or_no_access", 403)
                if agent_run.status in (
                    AgentRun.Status.SUCCEEDED,
                    AgentRun.Status.FAILED,
                    AgentRun.Status.CANCELLED,
                ):
                    if agent_run.status != target_status:
                        return _error("agent_run_already_completed", 409)
                    return JsonResponse({
                        "status": 1,
                        "status_description": "agent_run_completed",
                        "response": {
                            "run": _serialize_run(agent_run),
                            "idempotent_replay": True,
                        },
                    }, status=200)

                agent_run.status = target_status
                agent_run.started_at = agent_run.started_at or agent_run.created_at
                agent_run.ended_at = timezone.now()
                if summary:
                    agent_run.summary = summary
                if meta_update:
                    agent_run.meta = {**agent_run.meta, **meta_update}
                agent_run.full_clean()
                agent_run.save(update_fields=[
                    "status",
                    "started_at",
                    "ended_at",
                    "summary",
                    "meta",
                ])

            return JsonResponse({
                "status": 1,
                "status_description": "agent_run_completed",
                "response": {
                    "run": _serialize_run(agent_run),
                    "idempotent_replay": False,
                },
            }, status=200)
        except ValidationError as exc:
            description = "invalid_json" if "invalid_json" in str(exc) else "invalid_run_payload"
            return _error(description, 400, errors=exc.messages)
        except Exception:
            logger.exception("Agent run completion failed")
            return _error("server_error", 500)


@method_decorator(agent_authenticator, name='dispatch')
class AgentHandoffCreateView(View):
    def post(self, request, *args, **kwargs):
        try:
            body = _body(request)
            run_id = body.get("agent_run_id") or body.get("run_id")
            from_session_id = body.get("from_session_id")
            to_agent_id = body.get("to_agent_id")
            if not run_id or not from_session_id or not to_agent_id:
                return _error("missing_handoff_fields", 400)

            agent_run = AgentRun.objects.filter(
                id=run_id,
                project=request.agent.project,
            ).first()
            if not agent_run:
                return _error("agent_run_not_found_or_no_access", 403)

            from_session = (
                AgentSession.objects
                .select_related("agent")
                .filter(
                    id=from_session_id,
                    run=agent_run,
                    agent=request.agent,
                )
                .first()
            )
            if not from_session:
                return _error("source_session_not_found_or_no_access", 403)

            to_agent = Agent.objects.filter(
                id=to_agent_id,
                project=request.agent.project,
                is_active=True,
            ).first()
            if not to_agent:
                return _error("target_agent_not_found_or_no_access", 403)

            idempotency_key = _nullable_idempotency_key(body.get("idempotency_key"))
            payload = _json_object(body.get("payload", {}), "payload")
            reason = body.get("reason", "")
            if not isinstance(reason, str):
                raise ValidationError({"reason": "Must be a string."})
            traceparent = _request_traceparent(request, body)
            if len(traceparent) > 255:
                raise ValidationError({"traceparent": "Must be at most 255 characters."})

            if idempotency_key:
                existing = AgentHandoff.objects.filter(
                    run=agent_run,
                    idempotency_key=idempotency_key,
                ).first()
                if existing:
                    return JsonResponse({
                        "status": 1,
                        "status_description": "agent_handoff_exists",
                        "response": {
                            "agent_handoff_id": str(existing.id),
                            "handoff": _serialize_handoff(existing),
                            "idempotent_replay": True,
                        },
                    }, status=200)

            try:
                with transaction.atomic():
                    handoff = AgentHandoff(
                        run=agent_run,
                        from_session=from_session,
                        from_agent=request.agent,
                        to_agent=to_agent,
                        reason=reason,
                        payload=payload,
                        idempotency_key=idempotency_key,
                        traceparent=traceparent,
                    )
                    # Let the conditional unique constraint arbitrate concurrent
                    # retries while retaining model-level project validation.
                    handoff.full_clean(validate_constraints=False)
                    handoff.save()
            except IntegrityError:
                if idempotency_key:
                    existing = AgentHandoff.objects.filter(
                        run=agent_run,
                        idempotency_key=idempotency_key,
                    ).first()
                    if existing:
                        return JsonResponse({
                            "status": 1,
                            "status_description": "agent_handoff_exists",
                            "response": {
                                "agent_handoff_id": str(existing.id),
                                "handoff": _serialize_handoff(existing),
                                "idempotent_replay": True,
                            },
                        }, status=200)
                raise

            return JsonResponse({
                "status": 1,
                "status_description": "agent_handoff_created",
                "response": {
                    "agent_handoff_id": str(handoff.id),
                    "handoff": _serialize_handoff(handoff),
                    "idempotent_replay": False,
                },
            }, status=201)
        except ValidationError as exc:
            description = "invalid_json" if "invalid_json" in str(exc) else "invalid_handoff_payload"
            return _error(description, 400, errors=exc.messages)
        except (ValueError, TypeError):
            return _error("invalid_handoff_payload", 400)
        except Exception:
            logger.exception("Agent handoff creation failed")
            return _error("server_error", 500)


@method_decorator(agent_authenticator, name='dispatch')
class AgentHandoffAcceptView(View):
    def post(self, request, handoff_id, *args, **kwargs):
        try:
            body = _body(request)
            with transaction.atomic():
                handoff = (
                    AgentHandoff.objects
                    .select_for_update()
                    .select_related("run")
                    .filter(id=handoff_id, run__project=request.agent.project)
                    .first()
                )
                if not handoff:
                    return _error("agent_handoff_not_found_or_no_access", 403)
                if handoff.to_agent_id != request.agent.id:
                    return _error("handoff_target_mismatch", 403)
                if handoff.status in (
                    AgentHandoff.Status.REJECTED,
                    AgentHandoff.Status.EXPIRED,
                ):
                    return _error("agent_handoff_not_acceptable", 409)

                to_session = None
                to_session_id = body.get("to_session_id")
                if to_session_id:
                    to_session = (
                        AgentSession.objects
                        .select_for_update()
                        .filter(
                            id=to_session_id,
                            run=handoff.run,
                            agent=request.agent,
                        )
                        .first()
                    )
                    if not to_session:
                        return _error("target_session_not_found_or_no_access", 403)

                if handoff.status in (
                    AgentHandoff.Status.ACCEPTED,
                    AgentHandoff.Status.COMPLETED,
                ):
                    if to_session and handoff.to_session_id != to_session.id:
                        return _error("agent_handoff_already_accepted", 409)
                    return JsonResponse({
                        "status": 1,
                        "status_description": "agent_handoff_accepted",
                        "response": {
                            "handoff": _serialize_handoff(handoff),
                            "idempotent_replay": True,
                        },
                    }, status=200)

                if to_session:
                    if to_session.handoff_id and to_session.handoff_id != handoff.id:
                        return _error("target_session_already_has_handoff", 409)
                    to_session.handoff = handoff
                    if not to_session.parent_session_id:
                        to_session.parent_session = handoff.from_session
                    to_session.full_clean()
                    to_session.save(update_fields=["handoff", "parent_session"])
                    handoff.to_session = to_session

                handoff.status = AgentHandoff.Status.ACCEPTED
                handoff.accepted_at = timezone.now()
                handoff.full_clean()
                handoff.save(update_fields=["status", "accepted_at", "to_session"])

            return JsonResponse({
                "status": 1,
                "status_description": "agent_handoff_accepted",
                "response": {
                    "handoff": _serialize_handoff(handoff),
                    "idempotent_replay": False,
                },
            }, status=200)
        except ValidationError as exc:
            description = "invalid_json" if "invalid_json" in str(exc) else "invalid_handoff_payload"
            return _error(description, 400, errors=exc.messages)
        except IntegrityError:
            return _error("agent_handoff_already_accepted", 409)
        except Exception:
            logger.exception("Agent handoff acceptance failed")
            return _error("server_error", 500)


@method_decorator(agent_authenticator, name='dispatch')
class AgentSessionCompleteView(View):
    def post(self, request, session_id, *args, **kwargs):
        try:
            body = _body(request)
            target_status = body.get("status", AgentSession.Status.COMPLETED)
            if target_status not in (
                AgentSession.Status.COMPLETED,
                AgentSession.Status.FAILED,
                AgentSession.Status.CANCELLED,
            ):
                return _error("invalid_session_completion_status", 400)
            meta_update = _json_object(body.get("meta", {}), "meta")

            with transaction.atomic():
                agent_session = (
                    AgentSession.objects
                    .select_for_update()
                    .select_related("agent")
                    .filter(
                        id=session_id,
                        agent__project=request.agent.project,
                    )
                    .first()
                )
                if not agent_session:
                    return _error("agent_session_not_found_or_no_access", 403)
                if agent_session.agent_id != request.agent.id:
                    return _error("agent_session_owner_mismatch", 403)
                if agent_session.status != AgentSession.Status.ACTIVE:
                    if agent_session.status != target_status:
                        return _error("agent_session_already_completed", 409)
                    return JsonResponse({
                        "status": 1,
                        "status_description": "agent_session_completed",
                        "response": {
                            "session": _serialize_session(agent_session),
                            "idempotent_replay": True,
                        },
                    }, status=200)

                agent_session.status = target_status
                agent_session.ended_at = timezone.now()
                if meta_update:
                    agent_session.meta = {**agent_session.meta, **meta_update}
                agent_session.full_clean()
                agent_session.save(update_fields=["status", "ended_at", "meta"])

                if (
                    target_status == AgentSession.Status.COMPLETED
                    and agent_session.handoff_id
                ):
                    handoff = (
                        AgentHandoff.objects
                        .select_for_update()
                        .filter(id=agent_session.handoff_id, to_session=agent_session)
                        .first()
                    )
                    if handoff and handoff.status == AgentHandoff.Status.ACCEPTED:
                        handoff.status = AgentHandoff.Status.COMPLETED
                        handoff.completed_at = timezone.now()
                        handoff.save(update_fields=["status", "completed_at"])

            return JsonResponse({
                "status": 1,
                "status_description": "agent_session_completed",
                "response": {
                    "session": _serialize_session(agent_session),
                    "idempotent_replay": False,
                },
            }, status=200)
        except ValidationError as exc:
            description = "invalid_json" if "invalid_json" in str(exc) else "invalid_session_payload"
            return _error(description, 400, errors=exc.messages)
        except Exception:
            logger.exception("Agent session completion failed")
            return _error("server_error", 500)


@method_decorator(user_project_auth_required, name='dispatch')
class AgentRunListView(View):
    def get(self, request, *args, **kwargs):
        runs = (
            AgentRun.objects
            .filter(project=request.project)
            .select_related("root_agent", "created_by_agent", "created_by_user")
            .order_by("-created_at")
        )
        status = request.GET.get("status")
        if status:
            if status not in AgentRun.Status.values:
                return _error("invalid_run_status", 400)
            runs = runs.filter(status=status)
        root_agent_id = request.GET.get("root_agent_id")
        if root_agent_id:
            runs = runs.filter(root_agent_id=root_agent_id)
        return JsonResponse({
            "status": 1,
            "status_description": "agent_runs_listed",
            "response": {
                "project_id": str(request.project.id),
                "runs": [_serialize_run(agent_run) for agent_run in runs],
            },
        }, status=200)


@method_decorator(user_project_auth_required, name='dispatch')
class AgentRunDetailView(View):
    def get(self, request, run_id, *args, **kwargs):
        agent_run = (
            AgentRun.objects
            .select_related("root_agent", "created_by_agent", "created_by_user")
            .filter(id=run_id, project=request.project)
            .first()
        )
        if not agent_run:
            return _error("agent_run_not_found_or_no_access", 404)
        sessions = (
            agent_run.sessions
            .select_related("agent", "agent_key", "parent_session", "handoff")
            .order_by("sequence", "created_at")
        )
        handoffs = (
            agent_run.handoffs
            .select_related("from_agent", "to_agent", "from_session", "to_session")
            .order_by("created_at")
        )
        return JsonResponse({
            "status": 1,
            "status_description": "agent_run_retrieved",
            "response": {
                "run": _serialize_run(agent_run),
                "sessions": [_serialize_session(session) for session in sessions],
                "handoffs": [_serialize_handoff(handoff) for handoff in handoffs],
            },
        }, status=200)


@method_decorator(user_project_auth_required, name='dispatch')
class AgentRunTreeView(View):
    def get(self, request, run_id, *args, **kwargs):
        agent_run = AgentRun.objects.filter(id=run_id, project=request.project).first()
        if not agent_run:
            return _error("agent_run_not_found_or_no_access", 404)

        sessions = list(
            agent_run.sessions
            .select_related("agent", "parent_session", "handoff")
            .order_by("sequence", "created_at")
        )
        by_id = {session.id: session for session in sessions}
        children = {}
        roots = []
        for session in sessions:
            if session.parent_session_id and session.parent_session_id in by_id:
                children.setdefault(session.parent_session_id, []).append(session.id)
            else:
                roots.append(session.id)

        visited = set()

        def build_node(session_id, path):
            session = by_id[session_id]
            node = _serialize_session(session)
            if session_id in path:
                node["lineage_cycle"] = True
                node["children"] = []
                return node
            visited.add(session_id)
            node["children"] = [
                build_node(child_id, path | {session_id})
                for child_id in children.get(session_id, [])
            ]
            return node

        tree = [build_node(session_id, set()) for session_id in roots]
        for session in sessions:
            if session.id not in visited:
                tree.append(build_node(session.id, set()))

        return JsonResponse({
            "status": 1,
            "status_description": "agent_run_tree_retrieved",
            "response": {
                "run": _serialize_run(agent_run),
                "tree": tree,
                "handoffs": [
                    _serialize_handoff(handoff)
                    for handoff in agent_run.handoffs.order_by("created_at")
                ],
            },
        }, status=200)