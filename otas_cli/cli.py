"""Command-line interface for OTAS agent integrations."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

from . import __version__
from . import claude as claude_adapter
from . import codex as codex_adapter
from . import cursor as cursor_adapter
from . import generic as generic_adapter
from .client import OTASError, send_test_event, verify_agent
from .config import (
    CAPTURE_MODES,
    ConfigError,
    config_path,
    load_connection,
    resolve_project_root,
    save_connection,
)
from .delivery import drain_spool, pending_events


CLIENTS = ("cursor", "claude", "codex", "generic", "auto", "all")
HOOK_CLIENTS = ("cursor", "claude", "codex", "generic")
ADAPTERS = {
    "cursor": cursor_adapter,
    "claude": claude_adapter,
    "codex": codex_adapter,
}


def _project_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--project",
        default=".",
        help="Project directory (default: current directory)",
    )


def _connect_args(
    parser: argparse.ArgumentParser,
    *,
    include_client: bool,
) -> None:
    _project_arg(parser)
    if include_client:
        parser.add_argument(
            "--client",
            "--platform",
            dest="client",
            choices=CLIENTS,
            default="auto",
            help="Agent client to configure (default: auto)",
        )
    parser.add_argument(
        "--url",
        default=os.getenv("OTAS_URL", "http://localhost"),
        help="Unified OTAS gateway URL (default: http://localhost)",
    )
    parser.add_argument("--uasam-url", help="Legacy split UASAM URL")
    parser.add_argument("--brain-url", help="Legacy split Brain URL")
    parser.add_argument(
        "--agent-key",
        help="Agent key; omit to enter it without shell-history exposure",
    )
    parser.add_argument(
        "--capture",
        choices=CAPTURE_MODES,
        default="metadata",
        help="Content capture policy (default: metadata)",
    )
    parser.add_argument(
        "--no-test",
        action="store_true",
        help="Skip sending a test event",
    )


def _install_args(
    parser: argparse.ArgumentParser,
    *,
    include_client: bool,
) -> None:
    _project_arg(parser)
    if include_client:
        parser.add_argument(
            "--client",
            "--platform",
            dest="client",
            choices=CLIENTS,
            default="auto",
            help="Agent client to configure (default: auto)",
        )


def _doctor_args(
    parser: argparse.ArgumentParser,
    *,
    include_client: bool,
) -> None:
    _install_args(parser, include_client=include_client)
    parser.add_argument("--send-test", action="store_true")


def _add_legacy_client(
    subcommands: argparse._SubParsersAction[argparse.ArgumentParser],
    client: str,
) -> None:
    client_parser = subcommands.add_parser(
        client,
        help=f"Compatibility commands for {client}",
    )
    commands = client_parser.add_subparsers(
        dest="client_command",
        required=True,
    )
    connect = commands.add_parser("connect")
    _connect_args(connect, include_client=False)
    install = commands.add_parser("install")
    _install_args(install, include_client=False)
    hook = commands.add_parser("hook", help=f"Receive {client} lifecycle hooks")
    _project_arg(hook)
    drain = commands.add_parser("drain")
    _project_arg(drain)
    drain.add_argument("--max-seconds", type=float, default=60)
    drain.add_argument("--quiet", action="store_true")
    doctor = commands.add_parser("doctor")
    _doctor_args(doctor, include_client=False)
    if client == "codex":
        notify = commands.add_parser(
            "notify",
            help="Accept a legacy Codex notify JSON argument",
        )
        _project_arg(notify)
        notify.add_argument("payload")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="otas",
        description="Connect coding agents to OTAS observability.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subcommands = parser.add_subparsers(dest="command", required=True)

    connect = subcommands.add_parser(
        "connect",
        help="Save a connection and configure an agent client",
    )
    _connect_args(connect, include_client=True)

    install = subcommands.add_parser(
        "install",
        help="Install client hooks using an existing connection",
    )
    _install_args(install, include_client=True)

    hook = subcommands.add_parser("hook", help="Receive lifecycle events from agents")
    _project_arg(hook)
    hook.add_argument("--client", choices=HOOK_CLIENTS, required=True)
    hook.add_argument(
        "--source",
        default="generic",
        help=argparse.SUPPRESS,
    )

    drain = subcommands.add_parser("drain", help="Deliver queued events")
    _project_arg(drain)
    drain.add_argument("--max-seconds", type=float, default=60)
    drain.add_argument("--quiet", action="store_true")

    doctor = subcommands.add_parser("doctor", help="Check integration health")
    _doctor_args(doctor, include_client=True)

    emit = subcommands.add_parser(
        "emit",
        help="Queue a canonical OTAS event from JSON or command arguments",
    )
    _project_arg(emit)
    emit.add_argument("--json", help="Canonical event JSON; otherwise read stdin")
    emit.add_argument("--source", default="generic")
    emit.add_argument("--type", dest="event_type")
    emit.add_argument("--session-id")
    emit.add_argument("--run-id")
    emit.add_argument("--parent-event-id")
    emit.add_argument("--handoff-id")
    emit.add_argument("--attempt", type=int)
    emit.add_argument("--sequence", type=int)
    emit.add_argument("--occurred-at")
    emit.add_argument("--turn-id", default="")
    emit.add_argument("--tool", default="")
    emit.add_argument(
        "--outcome",
        choices=("success", "failure", "cancelled", "unknown"),
        default="success",
    )
    emit.add_argument("--duration-ms", type=float, default=0)
    emit.add_argument("--request")
    emit.add_argument("--response")
    emit.add_argument("--error", default="")
    emit.add_argument(
        "--wait",
        action="store_true",
        help="Attempt delivery before returning",
    )

    for client in ("cursor", "claude", "codex"):
        _add_legacy_client(subcommands, client)
    return parser


def _temporary_connection(args: argparse.Namespace, agent_key: str) -> dict[str, Any]:
    root = resolve_project_root(args.project)
    url = args.url.rstrip("/")
    return {
        "project_root": root,
        "url": url,
        "uasam_url": (args.uasam_url or url).rstrip("/"),
        "brain_url": (args.brain_url or url).rstrip("/"),
        "agent_key": agent_key,
        "timeout": 5.0,
    }


def _detect_clients(root: Path) -> list[str]:
    markers = [
        client
        for client, directory in (
            ("cursor", ".cursor"),
            ("claude", ".claude"),
            ("codex", ".codex"),
        )
        if (root / directory).exists()
    ]
    if markers:
        return markers
    installed = []
    if shutil.which("cursor-agent") or shutil.which("agent"):
        installed.append("cursor")
    if shutil.which("claude"):
        installed.append("claude")
    if shutil.which("codex"):
        installed.append("codex")
    return installed or ["generic"]


def _requested_clients(args: argparse.Namespace) -> list[str]:
    requested = (
        args.command
        if args.command in {"cursor", "claude", "codex"}
        else getattr(args, "client", "auto")
    )
    if requested == "auto":
        return _detect_clients(resolve_project_root(args.project))
    if requested == "all":
        return list(ADAPTERS)
    return [requested]


def _install_clients(root: Path, clients: list[str]) -> list[tuple[str, Path]]:
    installed: list[tuple[str, Path]] = []
    for client in clients:
        adapter = ADAPTERS.get(client)
        if adapter:
            installed.append((client, adapter.install_hooks(root)))
    return installed


def _connect(args: argparse.Namespace) -> int:
    root = resolve_project_root(args.project)
    existing = load_connection(root, require_credentials=False)
    agent_key = (
        args.agent_key
        or os.getenv("OTAS_AGENT_KEY")
        or existing.get("agent_key")
        or getpass.getpass("OTAS agent key: ")
    ).strip()
    if not agent_key:
        raise ConfigError("An OTAS agent key is required")
    if not agent_key.startswith("agent_"):
        raise ConfigError("Expected an OTAS agent key beginning with agent_")

    temporary = _temporary_connection(args, agent_key)
    identity = verify_agent(temporary)
    saved_at = save_connection(
        root,
        url=temporary["url"],
        uasam_url=args.uasam_url,
        brain_url=args.brain_url,
        agent_key=agent_key,
        capture=args.capture,
    )
    clients = _requested_clients(args)
    installed = _install_clients(root, clients)
    agent = identity.get("agent", {}) if isinstance(identity, dict) else {}
    agent_name = agent.get("name") if isinstance(agent, dict) else None
    print(f"Connected {root} to {agent_name or 'OTAS agent'}.")
    print(f"Credentials: {saved_at}")
    for client, path in installed:
        print(f"{client.title()} hooks: {path}")
    if clients == ["generic"]:
        print("No client hooks were changed; use `otas emit` with canonical JSON.")
    if "codex" in clients:
        print("In Codex, open /hooks and trust the new project hook definitions.")

    if not args.no_test:
        source = clients[0] if len(clients) == 1 else "otas-cli"
        result = send_test_event(temporary, source=source)
        response = result.get("response", {})
        event_id = response.get("event_id") if isinstance(response, dict) else None
        print(f"Test event delivered{f' ({event_id})' if event_id else ''}.")
    if installed:
        print("Restart active agent clients so they reload project hook configuration.")
    return 0


def _install(args: argparse.Namespace) -> int:
    root = resolve_project_root(args.project)
    load_connection(root)
    clients = _requested_clients(args)
    installed = _install_clients(root, clients)
    for client, path in installed:
        print(f"Installed OTAS {client} hooks at {path}.")
    if clients == ["generic"]:
        print("Generic mode needs no hook config; pipe canonical JSON to `otas emit`.")
    if "codex" in clients:
        print("In Codex, open /hooks and trust the new project hook definitions.")
    return 0


def _config_permissions_secure(path: Path) -> bool:
    if os.name == "nt" or not path.exists():
        return True
    return stat.S_IMODE(path.stat().st_mode) & 0o077 == 0


def _doctor(args: argparse.Namespace) -> int:
    root = resolve_project_root(args.project)
    checks: list[tuple[bool, str]] = []
    try:
        config = load_connection(root)
    except ConfigError as exc:
        checks.append((False, str(exc)))
        config = None

    clients = _requested_clients(args)
    for client in clients:
        adapter = ADAPTERS.get(client)
        if not adapter:
            checks.append((True, "Generic canonical event adapter is available"))
            continue
        installed = adapter.hooks_installed(root)
        checks.append(
            (
                installed,
                f"{client.title()} hooks are installed"
                if installed
                else f"{client.title()} hooks are missing; run "
                f"`otas install --client {client}`",
            )
        )
    path = config_path()
    if path.exists():
        private = _config_permissions_secure(path)
        checks.append(
            (
                private,
                f"Credential file permissions are private ({path})"
                if private
                else f"Credential file is accessible by other users ({path})",
            )
        )
    elif config:
        checks.append((True, "Using legacy environment or project-local credentials"))

    if config:
        try:
            identity = verify_agent(config)
            agent = identity.get("agent", {})
            name = agent.get("name") if isinstance(agent, dict) else None
            checks.append(
                (True, f"Authentication succeeded{f' as {name}' if name else ''}")
            )
        except OTASError as exc:
            checks.append((False, str(exc)))
        count = pending_events(config)
        checks.append(
            (
                True,
                f"{count} queued event{'s' if count != 1 else ''} awaiting delivery",
            )
        )
        if args.send_test:
            try:
                source = clients[0] if len(clients) == 1 else "otas-cli"
                send_test_event(config, source=source)
                checks.append((True, "Test event delivered"))
            except OTASError as exc:
                checks.append((False, f"Test delivery failed: {exc}"))

    for passed, message in checks:
        print(f"[{'ok' if passed else 'fail'}] {message}")
    return 0 if checks and all(passed for passed, _ in checks) else 1


def _hook(args: argparse.Namespace) -> int:
    if args.client == "cursor":
        return cursor_adapter.handle_hook(project_root=args.project)
    if args.client == "claude":
        return claude_adapter.handle_hook(project_root=args.project)
    if args.client == "codex":
        return codex_adapter.handle_hook(project_root=args.project)
    return generic_adapter.handle_hook(
        project_root=args.project,
        default_source=args.source,
    )


def _emit(args: argparse.Namespace) -> int:
    if args.json:
        payload = json.loads(args.json)
    elif args.event_type:
        if not args.session_id:
            raise ConfigError("--session-id is required with --type")
        payload = {
            "type": args.event_type,
            "source": args.source,
            "session_id": args.session_id,
            "run_id": args.run_id,
            "parent_event_id": args.parent_event_id,
            "handoff_id": args.handoff_id,
            "attempt": args.attempt,
            "sequence": args.sequence,
            "occurred_at": args.occurred_at,
            "turn_id": args.turn_id,
            "tool_name": args.tool,
            "outcome": args.outcome,
            "duration_ms": args.duration_ms,
            "request": args.request,
            "response": args.response,
            "error": args.error,
        }
    else:
        payload = json.load(sys.stdin)
    if not isinstance(payload, dict):
        raise ConfigError("Canonical event input must be a JSON object")
    path = generic_adapter.emit_event(
        payload,
        project_root=args.project,
        default_source=args.source,
        background=not args.wait,
    )
    print(f"Queued canonical event at {path}.")
    if args.wait:
        result = drain_spool(args.project, max_seconds=30)
        print(
            "Delivered {delivered}; failed {failed}; pending {pending}.".format(
                **result
            )
        )
        return 0 if result["pending"] == 0 else 1
    return 0


def _drain(args: argparse.Namespace) -> int:
    result = drain_spool(args.project, max_seconds=args.max_seconds)
    if not args.quiet:
        print(
            "Delivered {delivered}; failed {failed}; pending {pending}.".format(
                **result
            )
        )
    return 0 if result["pending"] == 0 else 1


def _run(args: argparse.Namespace) -> int:
    if args.command == "connect":
        return _connect(args)
    if args.command == "install":
        return _install(args)
    if args.command == "hook":
        return _hook(args)
    if args.command == "drain":
        return _drain(args)
    if args.command == "doctor":
        return _doctor(args)
    if args.command == "emit":
        return _emit(args)
    if args.command in {"cursor", "claude", "codex"}:
        if args.client_command == "connect":
            return _connect(args)
        if args.client_command == "install":
            return _install(args)
        if args.client_command == "hook":
            args.client = args.command
            return _hook(args)
        if args.client_command == "drain":
            return _drain(args)
        if args.client_command == "doctor":
            return _doctor(args)
        if args.command == "codex" and args.client_command == "notify":
            return codex_adapter.handle_notification(
                args.payload,
                project_root=args.project,
            )
    raise ConfigError(f"Unknown command: {args.command}")


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return _run(args)
    except (ConfigError, OTASError, OSError, json.JSONDecodeError) as exc:
        print(f"otas: {exc}", file=sys.stderr)
        return 1
