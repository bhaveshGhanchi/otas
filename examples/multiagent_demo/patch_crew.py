"""External deterministic scheduler for the Patch Crew mock."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from uuid import UUID, uuid5

from otas_cli.events import CanonicalEvent


NAMESPACE = UUID("01f65da8-e5ba-43eb-b793-d6dff311891f")
BASE_TIME = datetime(2026, 1, 1, tzinfo=timezone.utc)
ROLES = ("coordinator", "researcher", "coder", "reviewer")


class MemorySink:
    """Collect canonical events exactly as an OTAS event sink would receive them."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def emit(self, event: CanonicalEvent) -> None:
        self.events.append(event.validate().to_dict())


class PatchCrewOrchestrator:
    """Own role scheduling; role workers never schedule one another."""

    def __init__(
        self,
        *,
        sink: MemorySink | None = None,
        provider_commands: dict[str, str] | None = None,
    ) -> None:
        self.sink = sink or MemorySink()
        self.provider_commands = provider_commands or {}
        unknown = set(self.provider_commands) - set(ROLES)
        if unknown:
            raise ValueError(f"Unknown Patch Crew roles: {', '.join(sorted(unknown))}")
        self.run_id = str(uuid5(NAMESPACE, "patch-crew/run"))
        self.sequence = 0
        self.last_event_id = ""

    def _id(self, value: str) -> str:
        return str(uuid5(NAMESPACE, value))

    def _session_id(self, role: str, attempt: int) -> str:
        return self._id(f"{self.run_id}/session/{role}/{attempt}")

    def _invoke_provider(
        self,
        role: str,
        *,
        attempt: int,
        parent_event_id: str,
        handoff_id: str = "",
    ) -> None:
        """Optionally launch a real hooked provider with explicit OTAS context."""

        command = self.provider_commands.get(role)
        if not command:
            return
        environment = dict(os.environ)
        environment.update(
            {
                "OTAS_RUN_ID": self.run_id,
                "OTAS_PARENT_EVENT_ID": parent_event_id,
                "OTAS_HANDOFF_ID": handoff_id,
                "OTAS_ATTEMPT": str(attempt),
                "OTAS_SEQUENCE": str(self.sequence + 1),
                "PATCH_CREW_ROLE": role,
            }
        )
        subprocess.run(
            shlex.split(command),
            check=True,
            env=environment,
        )

    def emit(
        self,
        role: str,
        event_type: str,
        *,
        parent_event_id: str = "",
        handoff_id: str = "",
        attempt: int = 1,
        outcome: str = "success",
        error: str = "",
        attributes: dict[str, Any] | None = None,
    ) -> str:
        self.sequence += 1
        event_id = self._id(
            f"{self.run_id}/event/{self.sequence}/{role}/{event_type}/{attempt}"
        )
        occurred_at = (BASE_TIME + timedelta(milliseconds=self.sequence)).isoformat()
        event = CanonicalEvent(
            type=event_type,
            source=f"patch-crew/{role}",
            session_id=self._session_id(role, attempt),
            event_id=event_id,
            timestamp=occurred_at,
            occurred_at=occurred_at,
            run_id=self.run_id,
            parent_event_id=parent_event_id,
            handoff_id=handoff_id,
            attempt=attempt,
            sequence=self.sequence,
            outcome=outcome,
            error=error,
            attributes={"role": role, **(attributes or {})},
            session={"role": role},
        )
        self.sink.emit(event)
        self.last_event_id = event_id
        return event_id

    def run(self) -> dict[str, Any]:
        root = self.emit(
            "coordinator",
            "run.started",
            attributes={"task": "Patch calculator and cover regression"},
        )

        research_handoff = self._id(f"{self.run_id}/handoff/research")
        self._invoke_provider(
            "researcher",
            attempt=1,
            parent_event_id=root,
            handoff_id=research_handoff,
        )
        research_start = self.emit(
            "researcher",
            "session.start",
            parent_event_id=root,
            handoff_id=research_handoff,
        )
        research_done = self.emit(
            "researcher",
            "task.completed",
            parent_event_id=research_start,
            handoff_id=research_handoff,
            attributes={"finding": "zero-input regression requires a test"},
        )
        self.emit(
            "researcher",
            "session.end",
            parent_event_id=research_done,
            handoff_id=research_handoff,
        )

        coder_handoff = self._id(f"{self.run_id}/handoff/code/1")
        self._invoke_provider(
            "coder",
            attempt=1,
            parent_event_id=research_done,
            handoff_id=coder_handoff,
        )
        code_start = self.emit(
            "coder",
            "session.start",
            parent_event_id=research_done,
            handoff_id=coder_handoff,
            attempt=1,
        )
        first_patch = self.emit(
            "coder",
            "file.edited",
            parent_event_id=code_start,
            handoff_id=coder_handoff,
            attempt=1,
            attributes={"files": ["calculator.py"], "tests_added": False},
        )
        self.emit(
            "coder",
            "session.end",
            parent_event_id=first_patch,
            handoff_id=coder_handoff,
            attempt=1,
        )

        review_handoff = self._id(f"{self.run_id}/handoff/review/1")
        self._invoke_provider(
            "reviewer",
            attempt=1,
            parent_event_id=first_patch,
            handoff_id=review_handoff,
        )
        review_start = self.emit(
            "reviewer",
            "session.start",
            parent_event_id=first_patch,
            handoff_id=review_handoff,
            attempt=1,
        )
        rejected = self.emit(
            "reviewer",
            "review.rejected",
            parent_event_id=review_start,
            handoff_id=review_handoff,
            attempt=1,
            outcome="failure",
            error="missing regression test",
            attributes={"reason": "missing_test"},
        )
        self.emit(
            "reviewer",
            "session.end",
            parent_event_id=rejected,
            handoff_id=review_handoff,
            attempt=1,
            outcome="failure",
        )

        retry_handoff = self._id(f"{self.run_id}/handoff/code/2")
        self._invoke_provider(
            "coder",
            attempt=2,
            parent_event_id=rejected,
            handoff_id=retry_handoff,
        )
        retry_start = self.emit(
            "coder",
            "session.start",
            parent_event_id=rejected,
            handoff_id=retry_handoff,
            attempt=2,
        )
        fixed_patch = self.emit(
            "coder",
            "file.edited",
            parent_event_id=retry_start,
            handoff_id=retry_handoff,
            attempt=2,
            attributes={
                "files": ["calculator.py", "test_calculator.py"],
                "tests_added": True,
            },
        )
        self.emit(
            "coder",
            "session.end",
            parent_event_id=fixed_patch,
            handoff_id=retry_handoff,
            attempt=2,
        )

        second_review_handoff = self._id(f"{self.run_id}/handoff/review/2")
        self._invoke_provider(
            "reviewer",
            attempt=2,
            parent_event_id=fixed_patch,
            handoff_id=second_review_handoff,
        )
        second_review_start = self.emit(
            "reviewer",
            "session.start",
            parent_event_id=fixed_patch,
            handoff_id=second_review_handoff,
            attempt=2,
        )
        accepted = self.emit(
            "reviewer",
            "review.accepted",
            parent_event_id=second_review_start,
            handoff_id=second_review_handoff,
            attempt=2,
            attributes={"tests_passed": True},
        )
        self.emit(
            "reviewer",
            "session.end",
            parent_event_id=accepted,
            handoff_id=second_review_handoff,
            attempt=2,
        )
        completed = self.emit(
            "coordinator",
            "run.completed",
            parent_event_id=accepted,
            attributes={"review_attempts": 2, "status": "accepted"},
        )
        return {
            "schema": "otas.patch-crew-demo/v1",
            "run_id": self.run_id,
            "status": "accepted",
            "review_attempts": 2,
            "terminal_event_id": completed,
            "events": list(self.sink.events),
        }


def run_patch_crew(
    *,
    output: str | Path | None = None,
    provider_commands: dict[str, str] | None = None,
) -> dict[str, Any]:
    result = PatchCrewOrchestrator(
        provider_commands=provider_commands,
    ).run()
    if output:
        path = Path(output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


def parse_provider_commands(values: Iterable[str]) -> dict[str, str]:
    commands: dict[str, str] = {}
    for value in values:
        role, separator, command = value.partition("=")
        if not separator or not command.strip():
            raise ValueError("Provider commands use ROLE=COMMAND")
        commands[role.strip()] = command.strip()
    return commands
