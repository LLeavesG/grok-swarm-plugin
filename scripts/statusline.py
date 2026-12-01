#!/usr/bin/env python3
"""Optional Grok Build `[ui.status_line]` script showing active Swarm status + OSC 8 UI link."""

from __future__ import annotations

import json
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from swarm_core.board import SwarmBoard
from swarm_core.paths import resolve_swarm_dir
from swarm_core.view import build_view


def main() -> int:
    raw = sys.stdin.read().strip()
    payload = {}
    if raw:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {}

    cwd = (payload.get("workspace") or {}).get("repo_root") or payload.get("cwd")
    sdir = resolve_swarm_dir(workspace=cwd)
    if not sdir:
        return 0

    try:
        view = build_view(SwarmBoard(sdir))
    except Exception:
        return 0

    sw = view["swarm"]
    if sw.get("status") != "active":
        return 0

    c = view["counts"]
    url = sw.get("ui_url")
    link = f"\033]8;;{url}\033\\board\033]8;;\033\\" if url else "board"
    latest = view["posts"][-1] if view["posts"] else None
    tail = f" · #{latest['seq']} @{latest['agent']}" if latest else ""
    print(
        f"🐝 {sw['title']} [{sw.get('preset', 'balanced')}] │ "
        f"{c['working']} active · {c['waiting']} wait · {c['paused_quota']} quota │ "
        f"{view['post_count']} posts{tail} │ {link}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
