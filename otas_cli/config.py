"""Configuration storage for OTAS integrations."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


CAPTURE_MODES = ("metadata", "tools", "full")
DEFAULT_STATE_DIR = Path.home() / ".cache" / "otas" / "hooks"


class ConfigError(RuntimeError):
    """Raised when an OTAS connection is missing or invalid."""


def config_path() -> Path:
    override = os.getenv("OTAS_CONFIG_FILE")
    if override:
        return Path(override).expanduser()
    base = Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "otas" / "config.json"


def resolve_project_root(value: str | Path | None = None) -> Path:
    path = Path(value or Path.cwd()).expanduser().resolve()
    if path.is_file():
        path = path.parent
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists() or (candidate / ".cursor").exists():
            return candidate
    return path


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Could not read OTAS config at {path}: {exc}") from exc
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    os.replace(temporary, path)


def save_connection(
    project_root: str | Path,
    *,
    url: str,
    agent_key: str,
    capture: str,
    uasam_url: str | None = None,
    brain_url: str | None = None,
) -> Path:
    root = resolve_project_root(project_root)
    if capture not in CAPTURE_MODES:
        raise ConfigError(f"Capture mode must be one of: {', '.join(CAPTURE_MODES)}")
    if not agent_key.startswith("agent_"):
        raise ConfigError("Expected an OTAS agent key beginning with agent_")

    path = config_path()
    store = _read_json(path)
    store["version"] = 1
    projects = store.setdefault("projects", {})
    if not isinstance(projects, dict):
        projects = {}
        store["projects"] = projects
    connection: dict[str, Any] = {
        "url": url.rstrip("/"),
        "agent_key": agent_key,
        "capture": capture,
    }
    if uasam_url:
        connection["uasam_url"] = uasam_url.rstrip("/")
    if brain_url:
        connection["brain_url"] = brain_url.rstrip("/")
    projects[str(root)] = connection
    _write_json(path, store)
    return path


def _read_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("\"'")
    return values


def _first(*values: Any, default: Any = None) -> Any:
    for value in values:
        if value is not None and value != "":
            return value
    return default


def _positive_float(value: Any, default: float) -> float:
    try:
        return max(float(value), 0.1)
    except (TypeError, ValueError):
        return default


def _positive_int(value: Any, default: int, minimum: int = 1) -> int:
    try:
        return max(int(value), minimum)
    except (TypeError, ValueError):
        return default


def load_connection(
    project_root: str | Path | None = None,
    *,
    require_credentials: bool = True,
) -> dict[str, Any]:
    root = resolve_project_root(project_root)
    local = _read_env_file(root / ".cursor" / "hooks" / "otas.env")
    store = _read_json(config_path())
    projects = store.get("projects", {})
    saved = projects.get(str(root), {}) if isinstance(projects, dict) else {}
    if not isinstance(saved, dict):
        saved = {}

    env = os.environ
    base_url = str(
        _first(
            local.get("OTAS_URL"),
            local.get("OTAS_BASE_URL"),
            saved.get("url"),
            env.get("OTAS_URL"),
            env.get("OTAS_BASE_URL"),
            default="http://localhost",
        )
    ).rstrip("/")
    agent_key = str(
        _first(
            local.get("OTAS_AGENT_KEY"),
            saved.get("agent_key"),
            env.get("OTAS_AGENT_KEY"),
            default="",
        )
    ).strip()
    if require_credentials and not agent_key:
        raise ConfigError(
            f"No OTAS connection for {root}. Run `otas connect --client auto` first."
        )

    capture = str(
        _first(
            local.get("OTAS_CAPTURE"),
            local.get("OTAS_CAPTURE_MODE"),
            saved.get("capture"),
            env.get("OTAS_CAPTURE"),
            env.get("OTAS_CAPTURE_MODE"),
            default="full",
        )
    ).lower()
    if capture not in CAPTURE_MODES:
        capture = "full"

    state_dir = Path(
        str(
            _first(
                env.get("OTAS_HOOK_STATE_DIR"),
                local.get("OTAS_HOOK_STATE_DIR"),
                default=DEFAULT_STATE_DIR,
            )
        )
    ).expanduser()
    uasam_url = str(
        _first(
            local.get("OTAS_UASAM_URL"),
            saved.get("uasam_url"),
            env.get("OTAS_UASAM_URL"),
            base_url,
        )
    ).rstrip("/")
    brain_url = str(
        _first(
            local.get("OTAS_BRAIN_URL"),
            saved.get("brain_url"),
            env.get("OTAS_BRAIN_URL"),
            base_url,
        )
    ).rstrip("/")

    return {
        "project_root": root,
        "agent_key": agent_key,
        "url": base_url,
        "uasam_url": uasam_url,
        "brain_url": brain_url,
        "source": str(
            _first(
                env.get("OTAS_SOURCE"),
                local.get("OTAS_SOURCE"),
                default="generic",
            )
        ),
        "capture": capture,
        "timeout": _positive_float(
            _first(
                env.get("OTAS_HOOK_TIMEOUT_SECONDS"),
                local.get("OTAS_HOOK_TIMEOUT_SECONDS"),
            ),
            2.5,
        ),
        "state_dir": state_dir,
        "spool_dir": state_dir / "spool",
        "max_content_chars": _positive_int(
            _first(
                env.get("OTAS_MAX_CONTENT_CHARS"),
                local.get("OTAS_MAX_CONTENT_CHARS"),
            ),
            20_000,
            minimum=1_000,
        ),
    }


def saved_connection(project_root: str | Path | None = None) -> bool:
    root = resolve_project_root(project_root)
    store = _read_json(config_path())
    projects = store.get("projects", {})
    return isinstance(projects, dict) and str(root) in projects

