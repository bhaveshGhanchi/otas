from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from benchmark.runner import BenchmarkRunner, MockAPITransport, write_result
from examples.multiagent_demo.patch_crew import run_patch_crew
from otas_cli import claude, codex, generic
from otas_cli.cli import main
from otas_cli.client import (
    OTASError,
    accept_handoff,
    complete_run,
    complete_session,
    create_handoff,
    create_run,
    create_session,
)
from otas_cli.config import load_connection, save_connection
from otas_cli.cursor import (
    HOOK_EVENTS,
    build_envelope,
    enqueue_event,
    hooks_installed,
    install_hooks,
)
from otas_cli.delivery import deliver_envelope, drain_spool
from otas_cli.events import (
    CanonicalEvent,
    build_event_envelope,
    canonical_event_from_dict,
)


AGENT_KEY = "agent_exampleprefix_example-secret-value-123456789"


class OTASCLITests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "project"
        (self.root / ".git").mkdir(parents=True)
        self.config_home = Path(self.temporary.name) / "config"
        self.state_dir = Path(self.temporary.name) / "state"
        self.environment = patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": str(self.config_home),
                "OTAS_HOOK_STATE_DIR": str(self.state_dir),
            },
            clear=True,
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def connect(self, capture="metadata"):
        save_connection(
            self.root,
            url="https://otas.example.test",
            agent_key=AGENT_KEY,
            capture=capture,
        )
        return load_connection(self.root)

    def payload(self, event="beforeSubmitPrompt"):
        return {
            "hook_event_name": event,
            "conversation_id": "conversation-1",
            "cwd": str(self.root),
            "prompt": f"Deploy it with api_key={AGENT_KEY}",
            "model": "test-model",
        }

    def test_connection_uses_one_url_and_one_agent_key(self):
        config = self.connect()

        self.assertEqual(config["uasam_url"], "https://otas.example.test")
        self.assertEqual(config["brain_url"], "https://otas.example.test")
        self.assertEqual(config["agent_key"], AGENT_KEY)
        self.assertNotIn("project_id", config)

    def test_saved_project_connection_wins_over_legacy_global_environment(self):
        self.connect()
        os.environ["OTAS_URL"] = "https://legacy.example.test"
        os.environ["OTAS_AGENT_KEY"] = "agent_legacy_legacy-secret-value-123456789"

        config = load_connection(self.root)

        self.assertEqual(config["url"], "https://otas.example.test")
        self.assertEqual(config["agent_key"], AGENT_KEY)

    def test_installer_preserves_unrelated_hooks(self):
        hooks_path = self.root / ".cursor" / "hooks.json"
        hooks_path.parent.mkdir()
        hooks_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "hooks": {
                        "sessionStart": [
                            {"command": "echo custom"},
                            {"command": "python3 .cursor/hooks/otas_bridge.py"},
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )

        install_hooks(self.root, command="otas cursor hook")

        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertEqual(data["hooks"]["sessionStart"][0]["command"], "echo custom")
        self.assertEqual(
            sum(
                entry["command"] == "otas cursor hook"
                for entry in data["hooks"]["sessionStart"]
            ),
            1,
        )
        self.assertTrue(hooks_installed(self.root))
        self.assertTrue(all(event in data["hooks"] for event in HOOK_EVENTS))

    def test_metadata_capture_does_not_spool_prompt_content(self):
        config = self.connect(capture="metadata")

        envelope = build_envelope(self.payload(), config)

        self.assertEqual(envelope["body"]["request_body"], "")
        self.assertEqual(
            envelope["body"]["custom_properties"]["content_capture"]["mode"],
            "metadata",
        )
        self.assertNotIn("project_id", envelope["body"])

    def test_full_capture_redacts_agent_key_before_spooling(self):
        config = self.connect(capture="full")

        path = enqueue_event(self.payload(), config)
        stored = path.read_text(encoding="utf-8")

        self.assertNotIn(AGENT_KEY, stored)
        self.assertIn("[REDACTED]", stored)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_tools_capture_excludes_prompts_but_keeps_shell_commands(self):
        config = self.connect(capture="tools")
        prompt = build_envelope(self.payload(), config)
        shell_payload = {
            "hook_event_name": "postToolUse",
            "conversation_id": "conversation-1",
            "cwd": str(self.root),
            "tool_name": "Shell",
            "tool_input": {"command": "python -m unittest"},
            "tool_output": {"output": "OK"},
        }

        shell = build_envelope(shell_payload, config)

        self.assertEqual(prompt["body"]["request_body"], "")
        self.assertEqual(shell["body"]["request_body"], "python -m unittest")
        self.assertEqual(shell["body"]["response_body"], "OK")

    def test_claude_events_are_normalized_to_shared_schema(self):
        config = self.connect(capture="full")
        prompt = build_event_envelope(
            claude.normalize_event(
                {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "claude-session",
                "cwd": str(self.root),
                "prompt": "Explain this function",
                "model": "claude-sonnet",
                }
            ),
            config,
        )
        response = build_event_envelope(
            claude.normalize_event(
                {
                "hook_event_name": "Stop",
                "session_id": "claude-session",
                "cwd": str(self.root),
                "last_assistant_message": "Here is the explanation.",
                }
            ),
            config,
        )

        self.assertEqual(prompt["body"]["path"], "claude/turn.prompt")
        self.assertEqual(prompt["body"]["request_body"], "Explain this function")
        self.assertEqual(response["body"]["path"], "claude/turn.response")
        self.assertEqual(
            response["body"]["response_body"],
            "Here is the explanation.",
        )
        self.assertFalse(response["end_session"])
        self.assertEqual(response["conversation_id"], "claude-session")

    def test_codex_tool_response_and_failure_status_are_captured(self):
        config = self.connect(capture="tools")
        event = build_event_envelope(
            codex.normalize_event(
                {
                "hook_event_name": "PostToolUse",
                "session_id": "codex-session",
                "cwd": str(self.root),
                "tool_name": "Bash",
                "tool_input": {"command": "npm test"},
                "tool_response": {"stdout": "failed", "exit_code": 1},
                }
            ),
            config,
        )

        self.assertEqual(event["body"]["path"], "codex/Bash")
        self.assertEqual(event["body"]["method"], "SHELL")
        self.assertEqual(event["body"]["status_code"], 500)
        self.assertIn("failed", event["body"]["response_body"])

    def test_claude_and_codex_installers_preserve_unrelated_hooks(self):
        claude_path = self.root / ".claude" / "settings.json"
        claude_path.parent.mkdir()
        claude_path.write_text(
            json.dumps(
                {
                    "permissions": {"allow": ["Bash(npm test)"]},
                    "hooks": {
                        "SessionStart": [
                            {
                                "matcher": "startup",
                                "hooks": [{"type": "command", "command": "echo custom"}],
                            }
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )

        claude.install_hooks(
            self.root,
            command="otas hook --client claude",
        )
        codex.install_hooks(
            self.root,
            command="otas hook --client codex",
        )

        claude_data = json.loads(claude_path.read_text(encoding="utf-8"))
        self.assertEqual(claude_data["permissions"]["allow"], ["Bash(npm test)"])
        self.assertEqual(
            claude_data["hooks"]["SessionStart"][0]["hooks"][0]["command"],
            "echo custom",
        )
        self.assertTrue(claude.hooks_installed(self.root))
        self.assertTrue(codex.hooks_installed(self.root))
        self.assertTrue(
            all(event in claude_data["hooks"] for event in claude.HOOK_EVENTS)
        )
        codex_data = json.loads(
            (self.root / ".codex" / "hooks.json").read_text(encoding="utf-8")
        )
        self.assertTrue(
            all(event in codex_data["hooks"] for event in codex.HOOK_EVENTS)
        )

    def test_event_id_is_stable_inside_queued_envelope(self):
        config = self.connect(capture="metadata")

        path = enqueue_event(self.payload(), config)
        envelope = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(
            envelope["body"]["event_id"],
            json.loads(path.read_text(encoding="utf-8"))["body"]["event_id"],
        )

    def test_v1_event_is_migrated_to_canonical_v2_envelope(self):
        config = self.connect(capture="metadata")
        event_id = "b8f6200d-58b7-4d12-b352-285992b89745"
        event = canonical_event_from_dict(
            {
                "schema": "otas.event/v1",
                "id": event_id,
                "timestamp": "2026-01-01T00:00:00+00:00",
                "type": "tool.completed",
                "source": "legacy-client",
                "session_id": "legacy-session",
                "tool_name": "Shell",
            }
        )

        envelope = build_event_envelope(event, config)

        self.assertEqual(envelope["schema"], "otas.event-envelope/v2")
        self.assertEqual(envelope["event"]["schema"], "otas.event/v2")
        self.assertEqual(envelope["event"]["event_id"], event_id)
        self.assertEqual(
            envelope["event"]["occurred_at"],
            "2026-01-01T00:00:00+00:00",
        )
        self.assertEqual(envelope["event"]["attempt"], 1)
        self.assertNotIn("sequence", envelope["event"])
        self.assertNotIn(
            "token_usage",
            envelope["body"]["custom_properties"],
        )

    def test_nonpositive_sequence_is_omitted_from_v2_wire_event(self):
        config = self.connect(capture="metadata")
        envelope = build_event_envelope(
            CanonicalEvent(
                type="task.completed",
                source="test",
                session_id="sequence-test",
                sequence=0,
            ),
            config,
        )

        self.assertNotIn("sequence", envelope["event"])
        self.assertNotIn("sequence", envelope["body"]["metadata"])

    def test_token_usage_is_sanitized_labeled_and_preserved_for_brain(self):
        config = self.connect(capture="metadata")
        envelope = build_event_envelope(
            CanonicalEvent(
                type="turn.response",
                source="test",
                session_id="token-test",
                attributes={
                    "token_usage": {
                        "source": "client",
                        "input_tokens": 12,
                        "output_tokens": 7,
                        "reasoning_tokens": 3,
                        "total_tokens": 22,
                        "api_key": AGENT_KEY,
                    }
                },
            ),
            config,
        )
        expected = {
            "source": "reported",
            "input_tokens": 12,
            "output_tokens": 7,
            "reasoning_tokens": 3,
            "total_tokens": 22,
        }

        self.assertEqual(envelope["event"]["attributes"]["token_usage"], expected)
        self.assertEqual(
            envelope["body"]["custom_properties"]["token_usage"],
            expected,
        )
        self.assertNotIn(AGENT_KEY, json.dumps(envelope))

        estimated = build_event_envelope(
            CanonicalEvent(
                type="turn.response",
                source="test",
                session_id="estimated-token-test",
                attributes={
                    "token_usage": {
                        "input_tokens_estimated": 4,
                        "total_tokens_estimated": 4,
                    }
                },
            ),
            config,
        )["event"]["attributes"]["token_usage"]
        self.assertEqual(
            estimated,
            {
                "source": "estimated",
                "input_tokens": 4,
                "total_tokens": 4,
            },
        )

    def test_all_adapters_propagate_explicit_run_context(self):
        context = {
            "OTAS_RUN_ID": "a2c6fc93-7147-42a9-b26f-6679af64d2b3",
            "OTAS_PARENT_EVENT_ID": "a752973c-fb33-4070-8fab-75930714bd9d",
            "OTAS_HANDOFF_ID": "7f92e550-ee04-4e3e-bc6b-b232650cc29a",
            "OTAS_ATTEMPT": "2",
            "OTAS_SEQUENCE": "9",
        }
        with patch.dict(os.environ, context, clear=False):
            cursor_event = build_envelope(
                {
                    **self.payload(),
                    "run_id": "c242b8e2-2221-48d2-82c5-1680044df63c",
                    "sequence": 10,
                    "token_usage": {
                        "source": "provider",
                        "input_tokens": 5,
                        "output_tokens": 2,
                    },
                },
                self.connect(),
            )["event"]
            claude_event = claude.normalize_event(
                {
                    "hook_event_name": "SessionStart",
                    "session_id": "claude-run-session",
                    "cwd": str(self.root),
                }
            )
            codex_event = codex.normalize_event(
                {
                    "hook_event_name": "SessionStart",
                    "session_id": "codex-run-session",
                    "cwd": str(self.root),
                    "attempt": 3,
                }
            )
            generic_event = generic.normalize_event(
                {
                    "type": "task.completed",
                    "source": "generic-test",
                    "session_id": "generic-run-session",
                }
            )

        self.assertEqual(
            cursor_event["run_id"],
            "c242b8e2-2221-48d2-82c5-1680044df63c",
        )
        self.assertEqual(cursor_event["sequence"], 10)
        self.assertEqual(
            cursor_event["attributes"]["token_usage"],
            {
                "source": "reported",
                "input_tokens": 5,
                "output_tokens": 2,
            },
        )
        for event in (claude_event, generic_event):
            self.assertEqual(
                event.run_id,
                "a2c6fc93-7147-42a9-b26f-6679af64d2b3",
            )
            self.assertEqual(
                event.parent_event_id,
                "a752973c-fb33-4070-8fab-75930714bd9d",
            )
            self.assertEqual(
                event.handoff_id,
                "7f92e550-ee04-4e3e-bc6b-b232650cc29a",
            )
            self.assertEqual(event.attempt, 2)
            self.assertEqual(event.sequence, 9)
        self.assertEqual(codex_event.attempt, 3)

    @patch("otas_cli.delivery.log_event")
    @patch("otas_cli.delivery.log_event_v2")
    @patch("otas_cli.delivery.create_session")
    @patch("otas_cli.delivery.verify_agent")
    def test_v2_delivery_falls_back_only_when_endpoint_is_unsupported(
        self,
        verify_agent,
        create_session,
        log_event_v2,
        log_event,
    ):
        config = self.connect(capture="metadata")
        verify_agent.return_value = {"project_id": "project-1"}
        create_session.return_value = {
            "session_id": "session-1",
            "jwt_token": "session-jwt",
        }
        log_event_v2.side_effect = OTASError("not found", status_code=404)
        log_event.return_value = {"status": 1, "response": {}}
        envelope = build_event_envelope(
            CanonicalEvent(
                type="task.completed",
                source="test",
                session_id="conversation-v2-fallback",
                run_id="18694140-12e0-498b-9f39-4c1dfd54caf9",
            ),
            config,
        )

        deliver_envelope(envelope)

        log_event_v2.assert_called_once()
        log_event.assert_called_once()

    @patch("otas_cli.delivery.log_event")
    @patch("otas_cli.delivery.log_event_v2")
    @patch("otas_cli.delivery.create_session")
    @patch("otas_cli.delivery.verify_agent")
    def test_accepted_v2_event_is_not_duplicated_to_legacy_endpoint(
        self,
        verify_agent,
        create_session,
        log_event_v2,
        log_event,
    ):
        config = self.connect(capture="metadata")
        verify_agent.return_value = {"project_id": "project-1"}
        create_session.return_value = {
            "session_id": "session-2",
            "jwt_token": "session-jwt",
        }
        log_event_v2.return_value = {"status": 1, "response": {}}
        envelope = build_event_envelope(
            CanonicalEvent(
                type="task.completed",
                source="test",
                session_id="conversation-v2-accepted",
                run_id="4964d721-d0df-49e9-bbc8-14ac7fa91916",
            ),
            config,
        )

        deliver_envelope(envelope)

        log_event_v2.assert_called_once()
        log_event.assert_not_called()
        canonical = log_event_v2.call_args.args[2]
        self.assertEqual(canonical["session_id"], "session-2")
        self.assertEqual(
            canonical["attributes"]["client_session_id"],
            "conversation-v2-accepted",
        )

    @patch("otas_cli.client.request_json")
    def test_client_run_handoff_and_completion_payloads_match_contract(
        self,
        request_json,
    ):
        config = self.connect()
        request_json.return_value = {
            "status": 1,
            "response": {"jwt_token": "session-jwt"},
        }
        create_session(
            config,
            {"source": "test"},
            agent_run_id="run-id",
            parent_session_id="parent-session",
            handoff_id="handoff-id",
            attempt=2,
            role="coder",
            idempotency_key="session-once",
        )
        session_payload = request_json.call_args.kwargs["payload"]
        self.assertEqual(session_payload["agent_run_id"], "run-id")
        self.assertEqual(session_payload["parent_session_id"], "parent-session")
        self.assertEqual(session_payload["handoff_id"], "handoff-id")
        self.assertEqual(session_payload["attempt"], 2)

        request_json.return_value = {"status": 1, "response": {}}
        create_run(config, {"task": "test"}, idempotency_key="run-once")
        self.assertEqual(
            request_json.call_args.kwargs["payload"]["idempotency_key"],
            "run-once",
        )
        complete_run(config, "run-id", outcome="failure")
        self.assertEqual(
            request_json.call_args.kwargs["payload"]["status"],
            "failed",
        )
        complete_session(
            config,
            "session-id",
            session_token="session-jwt",
            outcome="cancelled",
        )
        self.assertEqual(
            request_json.call_args.kwargs["payload"]["status"],
            "cancelled",
        )
        create_handoff(
            config,
            run_id="run-id",
            from_session_id="source-session",
            to_agent_id="target-agent",
            reason="review",
            payload={"safe": True},
            idempotency_key="handoff-once",
        )
        handoff_payload = request_json.call_args.kwargs["payload"]
        self.assertEqual(handoff_payload["agent_run_id"], "run-id")
        self.assertEqual(handoff_payload["from_session_id"], "source-session")
        self.assertEqual(handoff_payload["to_agent_id"], "target-agent")
        accept_handoff(config, "handoff-id", to_session_id="target-session")
        self.assertEqual(
            request_json.call_args.kwargs["payload"]["to_session_id"],
            "target-session",
        )

    def test_patch_crew_forces_one_rejected_review_before_success(self):
        first = run_patch_crew()
        second = run_patch_crew()
        reviews = [
            event
            for event in first["events"]
            if event["type"].startswith("review.")
        ]

        self.assertEqual(first, second)
        self.assertEqual(first["review_attempts"], 2)
        self.assertEqual(
            [(event["type"], event["attempt"]) for event in reviews],
            [("review.rejected", 1), ("review.accepted", 2)],
        )
        self.assertEqual(reviews[0]["attributes"]["reason"], "missing_test")
        self.assertEqual(first["status"], "accepted")

    def test_mock_benchmark_counts_and_artifact_are_deterministic_and_sanitized(self):
        runner = BenchmarkRunner(
            MockAPITransport(),
            mode="mock",
            user_token="private-user-token",
            project_id="mock-project",
            poll_timeout=1,
        )

        result = runner.run()

        self.assertEqual(result["configuration"]["agent_count"], 10)
        self.assertEqual(result["configuration"]["tasks_per_agent"], 80)
        self.assertEqual(result["counts"]["completed_tasks"], 800)
        self.assertEqual(result["counts"]["completed_task_sessions"], 800)
        self.assertEqual(result["counts"]["participating_agent_identities"], 10)
        self.assertEqual(result["counts"]["accepted_unique_events"], 1620)
        self.assertEqual(result["counts"]["stable_events_after_replay"], 1620)
        self.assertEqual(result["reliability"]["duplicate_event_submissions"], 40)
        self.assertEqual(result["reliability"]["failures"], 0)
        self.assertTrue(result["reliability"]["event_count_idempotent"])
        self.assertTrue(result["lineage"]["acyclic"])
        leaked_key = "agent_benchmark_private_value_123456789"
        result["diagnostic"] = leaked_key
        destination = Path(self.temporary.name) / "latest.json"

        write_result(result, destination, forbidden_values=[leaked_key])

        artifact = destination.read_text(encoding="utf-8")
        self.assertNotIn(leaked_key, artifact)
        self.assertNotIn("private-user-token", artifact)
        self.assertNotIn('"content"', artifact)
        self.assertIn("[REDACTED]", artifact)

    @patch("otas_cli.delivery.log_event")
    @patch("otas_cli.delivery.create_session")
    @patch("otas_cli.delivery.verify_agent")
    def test_drain_creates_one_session_and_delivers_queued_event(
        self,
        verify_agent,
        create_session,
        log_event,
    ):
        config = self.connect(capture="metadata")
        verify_agent.return_value = {"project_id": "project-1"}
        create_session.return_value = {
            "jwt_token": "session-jwt",
            "traceparent": "00-" + ("a" * 32) + "-" + ("b" * 16) + "-01",
        }
        log_event.return_value = {
            "status": 1,
            "response": {"event_id": "event-id"},
        }
        enqueue_event(self.payload(), config)

        result = drain_spool(self.root, max_seconds=0)

        self.assertEqual(result, {"delivered": 1, "failed": 0, "pending": 0})
        create_session.assert_called_once()
        sent_body = log_event.call_args.args[2]
        self.assertEqual(sent_body["project_id"], "project-1")
        self.assertIn("event_id", sent_body)

    @patch("otas_cli.cli.verify_agent")
    def test_connect_command_saves_connection_and_installs_hooks(self, verify_agent):
        verify_agent.return_value = {
            "project_id": "project-1",
            "agent": {"id": "agent-1", "name": "Cursor"},
        }

        with redirect_stdout(StringIO()):
            exit_code = main(
                [
                    "cursor",
                    "connect",
                    "--project",
                    str(self.root),
                    "--url",
                    "https://otas.example.test",
                    "--agent-key",
                    AGENT_KEY,
                    "--capture",
                    "tools",
                    "--no-test",
                ]
            )

        self.assertEqual(exit_code, 0)
        self.assertTrue(hooks_installed(self.root))
        self.assertEqual(load_connection(self.root)["capture"], "tools")

    @patch("otas_cli.cli.verify_agent")
    def test_general_connect_installs_all_supported_agent_hooks(self, verify_agent):
        verify_agent.return_value = {
            "project_id": "project-1",
            "agent": {"id": "agent-1", "name": "Universal"},
        }

        with redirect_stdout(StringIO()):
            exit_code = main(
                [
                    "connect",
                    "--platform",
                    "all",
                    "--project",
                    str(self.root),
                    "--url",
                    "https://otas.example.test",
                    "--agent-key",
                    AGENT_KEY,
                    "--no-test",
                ]
            )

        self.assertEqual(exit_code, 0)
        self.assertTrue(hooks_installed(self.root))
        self.assertTrue(claude.hooks_installed(self.root))
        self.assertTrue(codex.hooks_installed(self.root))


if __name__ == "__main__":
    unittest.main()

