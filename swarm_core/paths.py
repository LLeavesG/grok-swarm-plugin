"""Path resolution for Grok Swarm workspaces, active pointers, and plugin root."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Optional


def plugin_root() -> Path:
    env_root = os.environ.get("GROK_PLUGIN_ROOT") or os.environ.get("CLAUDE_PLUGIN_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def grok_home() -> Path:
    return Path(os.environ.get("GROK_HOME", "~/.grok")).expanduser().resolve()


def detect_workspace_root(cwd: Optional[str | Path] = None) -> Path:
    base = Path(cwd or os.environ.get("GROK_WORKSPACE_ROOT") or os.getcwd()).expanduser().resolve()
    try:
        out = subprocess.run(
            ["git", "-C", str(base), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip()).resolve()
    except OSError:
        pass
    return base


def swarms_root(workspace: str | Path) -> Path:
    ws = Path(workspace).expanduser().resolve()
    override = os.environ.get("GROK_SWARM_STATE_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    return ws / ".grok" / "swarms"


def sanitize_slug(text: str, default: str = "swarm") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", (text or "").strip().lower()).strip("-_")
    return cleaned[:48] or default


def active_pointer_path(workspace: str | Path) -> Path:
    return swarms_root(workspace) / "active.json"


def write_active_pointer(workspace: str | Path, swarm_id: str, swarm_dir: Path) -> None:
    ptr = active_pointer_path(workspace)
    ptr.parent.mkdir(parents=True, exist_ok=True)
    tmp = ptr.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(
            {
                "swarm_id": swarm_id,
                "swarm_dir": str(swarm_dir.resolve()),
                "workspace": str(Path(workspace).expanduser().resolve()),
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, ptr)


def resolve_swarm_dir(
    workspace: Optional[str | Path] = None,
    swarm_id: Optional[str] = None,
    swarm_dir: Optional[str | Path] = None,
) -> Optional[Path]:
    if swarm_dir:
        p = Path(swarm_dir).expanduser().resolve()
        return p if p.exists() else None
    env_dir = os.environ.get("GROK_SWARM_DIR")
    if env_dir and not swarm_id:
        p = Path(env_dir).expanduser().resolve()
        if p.exists():
            return p
    ws = detect_workspace_root(workspace)
    root = swarms_root(ws)
    if swarm_id:
        candidate = root / swarm_id
        return candidate if candidate.exists() else None
    ptr = active_pointer_path(ws)
    if ptr.exists():
        try:
            data = json.loads(ptr.read_text(encoding="utf-8"))
            cand = Path(data.get("swarm_dir", ""))
            if cand.exists():
                return cand
        except (OSError, json.JSONDecodeError):
            pass
    if root.exists():
        dirs = sorted(
            (d for d in root.iterdir() if d.is_dir() and (d / "swarm.json").exists()),
            key=lambda d: d.stat().st_mtime,
            reverse=True,
        )
        if dirs:
            return dirs[0]
    return None
