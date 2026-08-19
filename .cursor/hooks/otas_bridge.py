#!/usr/bin/env python3
"""Compatibility entry point for the packaged OTAS Cursor hook."""

from pathlib import Path
import sys


PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from otas_cli.cursor import handle_hook


if __name__ == "__main__":
    raise SystemExit(handle_hook(project_root=PROJECT_ROOT))

