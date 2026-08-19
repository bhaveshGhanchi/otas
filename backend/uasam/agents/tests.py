import json

import jwt
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from projects.models import Project, UserProjectMapping
from users.constants import JWT_SECRET
from users.models import User
from users.services import UserServices

from .models import Agent, AgentHandoff, AgentKey, AgentRun, AgentSession


class LineageTestCase(TestCase):
    traceparent = "00-11111111111111111111111111111111-2222222222222222-01"

    def setUp(self):
        self.owner = User.objects.create(
            first_name="Project",
            last_name="Owner",
            email="owner@example.com",
            password="password",
        )
        self.member = User.objects.create(
            first_name="Project",
            last_name="Member",
            email="member@example.com",
            password="password",
        )
        self.project = Project.objects.create(
            name="Primary",
            created_by=self.owner,
        )
        self.other_project = Project.objects.create(
            name="Other",
            created_by=self.owner,
        )
        UserProjectMapping.objects.create(
            user=self.owner,
            project=self.project,
            privilege=UserProjectMapping.PRIVILEGE_ADMIN,
        )
        UserProjectMapping.objects.create(
            user=self.member,
            project=self.project,
            privilege=UserProjectMapping.PRIVILEGE_MEMBER,
        )
        UserProjectMapping.objects.create(
            user=self.owner,
            project=self.other_project,
            privilege=UserProjectMapping.PRIVILEGE_ADMIN,
        )
        self.root_agent = self.make_agent(self.project, "root")
        self.target_agent = self.make_agent(self.project, "target")
        self.other_agent = self.make_agent(self.other_project, "other")
        self.root_key, self.root_key_record = self.make_agent_key(self.root_agent)
        self.target_key, self.target_key_record = self.make_agent_key(self.target_agent)
        self.other_key, self.other_key_record = self.make_agent_key(self.other_agent)
        self.member_token = UserServices.generate_jwt_token(self.member)

    def make_agent(self, project, name):
        return Agent.objects.create(
            name=name,
            provider="test",
            project=project,
            created_by=self.owner,
        )

    def make_agent_key(self, agent):
        full_key, prefix = AgentKey.generate_key()
        key = AgentKey(prefix=prefix, hashed_key="", agent=agent)
        key.hash_key(full_key)
        key.save()
        return full_key, key

    def agent_post(self, name, key, body=None, kwargs=None, **headers):
        return self.client.post(
            reverse(name, kwargs=kwargs or {}),
            data=json.dumps(body or {}),
            content_type="application/json",
            HTTP_X_OTAS_AGENT_KEY=key,
            **headers,
        )

    def project_get(self, name, project=None, kwargs=None, include_project=True):
        headers = {"HTTP_X_OTAS_USER_TOKEN": self.member_token}
        if include_project:
            headers["HTTP_X_OTAS_PROJECT_ID"] = str((project or self.project).id)
        return self.client.get(reverse(name, kwargs=kwargs or {}), **headers)

    def make_run(self, project=None, root_agent=None, **values):
        project = project or self.project
        if root_agent is None and project == self.project:
            root_agent = self.root_agent
        return AgentRun.objects.create(
            project=project,
            root_agent=root_agent,
            created_by_agent=root_agent,
            status=AgentRun.Status.RUNNING,
            **values,
        )


class AgentLineageModelTests(LineageTestCase):
    def test_run_rejects_cross_project_agent_provenance(self):
        agent_run = AgentRun(
            project=self.project,
            root_agent=self.other_agent,
            created_by_agent=self.other_agent,
        )
        with self.assertRaises(ValidationError):
            agent_run.full_clean()

    def test_handoff_and_session_validate_same_project_and_run(self):
        agent_run = self.make_run()
        root_session = AgentSession.objects.create(
            agent=self.root_agent,
            run=agent_run,
            role=AgentSession.Role.ROOT,
        )
        handoff = AgentHandoff(
            run=agent_run,
            from_session=root_session,
            from_agent=self.root_agent,
            to_agent=self.other_agent,
        )
        with self.assertRaises(ValidationError):
            handoff.full_clean()

        other_run = self.make_run()
        child = AgentSession(
            agent=self.target_agent,
            run=other_run,
            parent_session=root_session,
            attempt=0,
        )
        with self.assertRaises(ValidationError):
            child.full_clean()

    def test_conditional_idempotency_and_single_handoff_session_constraints(self):
        run = self.make_run(idempotency_key="run-key")
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_run(idempotency_key="run-key")

        source = AgentSession.objects.create(agent=self.root_agent, run=run)
        handoff = AgentHandoff.objects.create(
            run=run,
            from_session=source,
            from_agent=self.root_agent,
            to_agent=self.target_agent,
            idempotency_key="handoff-key",
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            AgentHandoff.objects.create(
                run=run,
                from_session=source,
                from_agent=self.root_agent,
                to_agent=self.target_agent,
                idempotency_key="handoff-key",
            )

        AgentSession.objects.create(
            agent=self.target_agent,
            run=run,
            handoff=handoff,
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            AgentSession.objects.create(
                agent=self.target_agent,
                run=run,
                handoff=handoff,
            )


class AgentRunApiTests(LineageTestCase):
    def test_run_create_is_agent_authenticated_and_idempotent(self):
        url = reverse("agent-run-create")
        missing = self.client.post(url, data="{}", content_type="application/json")
        self.assertEqual(missing.status_code, 401)

        body = {
            "idempotency_key": "create-run",
            "meta": {"task": "test"},
            "traceparent": self.traceparent,
        }
        first = self.agent_post("agent-run-create", self.root_key, body)
        replay = self.agent_post("agent-run-create", self.root_key, body)

        self.assertEqual(first.status_code, 201)
        self.assertEqual(replay.status_code, 200)
        first_id = first.json()["response"]["agent_run_id"]
        self.assertEqual(first_id, replay.json()["response"]["agent_run_id"])
        self.assertTrue(replay.json()["response"]["idempotent_replay"])
        self.assertEqual(AgentRun.objects.filter(project=self.project).count(), 1)
        agent_run = AgentRun.objects.get(id=first_id)
        self.assertEqual(agent_run.trace_id, "11111111111111111111111111111111")
        self.assertEqual(agent_run.created_by_agent, self.root_agent)

    def test_run_completion_is_project_scoped_and_idempotent(self):
        run = self.make_run()
        denied = self.agent_post(
            "agent-run-complete",
            self.other_key,
            {"status": "succeeded"},
            kwargs={"run_id": run.id},
        )
        self.assertEqual(denied.status_code, 403)

        first = self.agent_post(
            "agent-run-complete",
            self.root_key,
            {"status": "succeeded", "summary": {"result": "ok"}},
            kwargs={"run_id": run.id},
        )
        replay = self.agent_post(
            "agent-run-complete",
            self.target_key,
            {"status": "succeeded"},
            kwargs={"run_id": run.id},
        )
        conflict = self.agent_post(
            "agent-run-complete",
            self.root_key,
            {"status": "failed"},
            kwargs={"run_id": run.id},
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()["response"]["idempotent_replay"])
        self.assertEqual(conflict.status_code, 409)
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.SUCCEEDED)
        self.assertIsNotNone(run.ended_at)


class AgentSessionApiTests(LineageTestCase):
    def test_legacy_session_create_retains_old_claims_and_explicit_id(self):
        response = self.agent_post(
            "agent-session-create",
            self.root_key,
            {"meta": {"legacy": True}},
        )
        self.assertEqual(response.status_code, 200)
        response_data = response.json()["response"]
        self.assertIn("agent_session_id", response_data)
        claims = jwt.decode(
            response_data["jwt_token"],
            JWT_SECRET,
            algorithms=["HS256"],
        )
        self.assertEqual(claims["agent_session_id"], response_data["agent_session_id"])
        self.assertEqual(claims["agent_id"], str(self.root_agent.id))
        self.assertEqual(claims["project_id"], str(self.project.id))
        self.assertIsNone(claims["agent_run_id"])
        self.assertIsNone(claims["parent_session_id"])
        self.assertIsNone(claims["handoff_id"])

    def test_lineage_session_create_sets_parent_claims_and_preserves_traceparent(self):
        run = self.make_run()
        root_response = self.agent_post(
            "agent-session-create",
            self.root_key,
            {
                "agent_run_id": str(run.id),
                "role": "root",
                "attempt": 1,
            },
            HTTP_TRACEPARENT=self.traceparent,
        )
        self.assertEqual(root_response.status_code, 200)
        root_id = root_response.json()["response"]["agent_session_id"]
        self.assertEqual(root_response.json()["response"]["traceparent"], self.traceparent)

        child_response = self.agent_post(
            "agent-session-create",
            self.target_key,
            {
                "agent_run_id": str(run.id),
                "parent_session_id": root_id,
                "role": "worker",
                "attempt": 2,
            },
        )
        self.assertEqual(child_response.status_code, 200)
        claims = jwt.decode(
            child_response.json()["response"]["jwt_token"],
            JWT_SECRET,
            algorithms=["HS256"],
        )
        self.assertEqual(claims["agent_run_id"], str(run.id))
        self.assertEqual(claims["parent_session_id"], root_id)
        child = AgentSession.objects.get(id=claims["agent_session_id"])
        self.assertEqual(child.attempt, 2)
        self.assertEqual(child.sequence, 1)

    def test_session_create_rejects_cross_project_run(self):
        other_run = self.make_run(
            project=self.other_project,
            root_agent=self.other_agent,
        )
        response = self.agent_post(
            "agent-session-create",
            self.root_key,
            {"agent_run_id": str(other_run.id)},
        )
        self.assertEqual(response.status_code, 403)


class AgentHandoffApiTests(LineageTestCase):
    def setUp(self):
        super().setUp()
        self.run = self.make_run()
        self.source = AgentSession.objects.create(
            agent=self.root_agent,
            agent_key=self.root_key_record,
            run=self.run,
            role=AgentSession.Role.ROOT,
        )

    def create_handoff(self, **overrides):
        body = {
            "agent_run_id": str(self.run.id),
            "from_session_id": str(self.source.id),
            "to_agent_id": str(self.target_agent.id),
            "idempotency_key": "delegate-once",
            "reason": "Delegate a task",
            "payload": {"redacted": True},
        }
        body.update(overrides)
        return self.agent_post(
            "agent-handoff-create",
            self.root_key,
            body,
            HTTP_TRACEPARENT=self.traceparent,
        )

    def test_handoff_create_is_idempotent_and_rejects_cross_project_target(self):
        denied = self.create_handoff(to_agent_id=str(self.other_agent.id))
        self.assertEqual(denied.status_code, 403)

        first = self.create_handoff()
        replay = self.create_handoff()
        self.assertEqual(first.status_code, 201)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(
            first.json()["response"]["agent_handoff_id"],
            replay.json()["response"]["agent_handoff_id"],
        )
        self.assertEqual(AgentHandoff.objects.filter(run=self.run).count(), 1)
        handoff = AgentHandoff.objects.get(run=self.run)
        self.assertEqual(handoff.traceparent, self.traceparent)

    def test_only_target_accepts_once_and_target_session_completes_handoff(self):
        created = self.create_handoff()
        handoff_id = created.json()["response"]["agent_handoff_id"]

        wrong_target = self.agent_post(
            "agent-handoff-accept",
            self.root_key,
            {},
            kwargs={"handoff_id": handoff_id},
        )
        self.assertEqual(wrong_target.status_code, 403)

        accepted = self.agent_post(
            "agent-handoff-accept",
            self.target_key,
            {},
            kwargs={"handoff_id": handoff_id},
        )
        replay = self.agent_post(
            "agent-handoff-accept",
            self.target_key,
            {},
            kwargs={"handoff_id": handoff_id},
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()["response"]["idempotent_replay"])

        session = self.agent_post(
            "agent-session-create",
            self.target_key,
            {
                "agent_run_id": str(self.run.id),
                "parent_session_id": str(self.source.id),
                "handoff_id": handoff_id,
                "idempotency_key": "target-session",
                "role": "delegate",
            },
        )
        self.assertEqual(session.status_code, 200)
        session_id = session.json()["response"]["agent_session_id"]
        session_replay = self.agent_post(
            "agent-session-create",
            self.target_key,
            {
                "handoff_id": handoff_id,
                "idempotency_key": "target-session",
            },
        )
        self.assertEqual(session_replay.status_code, 200)
        self.assertEqual(
            session_replay.json()["response"]["agent_session_id"],
            session_id,
        )

        completed = self.agent_post(
            "agent-session-complete",
            self.target_key,
            {"status": "completed"},
            kwargs={"session_id": session_id},
        )
        self.assertEqual(completed.status_code, 200)
        handoff = AgentHandoff.objects.get(id=handoff_id)
        self.assertEqual(handoff.status, AgentHandoff.Status.COMPLETED)
        self.assertIsNotNone(handoff.completed_at)


class AgentRunReadApiTests(LineageTestCase):
    def setUp(self):
        super().setUp()
        self.run = self.make_run()
        self.root_session = AgentSession.objects.create(
            agent=self.root_agent,
            run=self.run,
            role=AgentSession.Role.ROOT,
            sequence=0,
        )
        self.child_session = AgentSession.objects.create(
            agent=self.target_agent,
            run=self.run,
            parent_session=self.root_session,
            role=AgentSession.Role.WORKER,
            sequence=1,
        )
        self.other_run = self.make_run(
            project=self.other_project,
            root_agent=self.other_agent,
        )

    def test_member_can_list_detail_and_tree_only_for_header_project(self):
        listed = self.project_get("agent-run-list")
        detail = self.project_get(
            "agent-run-detail",
            kwargs={"run_id": self.run.id},
        )
        tree = self.project_get(
            "agent-run-tree",
            kwargs={"run_id": self.run.id},
        )

        self.assertEqual(listed.status_code, 200)
        self.assertEqual(
            [item["id"] for item in listed.json()["response"]["runs"]],
            [str(self.run.id)],
        )
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(len(detail.json()["response"]["sessions"]), 2)
        self.assertEqual(tree.status_code, 200)
        root_node = tree.json()["response"]["tree"][0]
        self.assertEqual(root_node["id"], str(self.root_session.id))
        self.assertEqual(root_node["children"][0]["id"], str(self.child_session.id))

        hidden = self.project_get(
            "agent-run-detail",
            kwargs={"run_id": self.other_run.id},
        )
        self.assertEqual(hidden.status_code, 404)

    def test_run_reads_require_explicit_project_header(self):
        response = self.project_get("agent-run-list", include_project=False)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["status_description"], "missing_headers")
