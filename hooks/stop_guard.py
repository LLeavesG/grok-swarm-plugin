#!/usr/bin/env python3
"""Antigravity-style Stop Hook race-lock for Grok Swarm.

Prevents lost wakeups: when a swarm member finishes its turn (`reason == "end_turn"`),
atomically checks `board.jsonl` under flock for any wake-eligible posts that arrived
after `wait_since` / `last_read_seq`. If found, blocks termination once and instructs
the agent to call `swarm_read` before sleeping again.

Does nothing for normal non-swarm Grok Build sessions.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from swarm_core.board import SwarmBoard
from swarm_core.paths import resolve_swarm_dir


def main() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        return 0
    try:
        event = json.loads(raw)
    except json.JSONDecodeError:
        return 0

    # Gate only genuine turn ends, never session-end observe fires
    reason = event.get("reason")
    if reason and reason != "end_turn":
        return 0

    swarm_dir_env = os.environ.get("GROK_SWARM_DIR")
    member_env = os.environ.get("GROK_SWARM_MEMBER")
    session_id = str(event.get("session_id") or event.get("sessionId") or "")

    # Fast exit for non-swarm sessions
    if not swarm_dir_env and not member_env:
        cwd = event.get("cwd") or os.environ.get("GROK_WORKSPACE_ROOT")
        sdir = resolve_swarm_dir(workspace=cwd)
        if not sdir or not session_id:
            return 0
        try:
            board = SwarmBoard(sdir)
            member_name = board.find_member_by_session_id(session_id)
        except Exception:
            return 0
        if not member_name:
            return 0
    else:
        sdir = Path(swarm_dir_env).expanduser().resolve() if swarm_dir_env else resolve_swarm_dir(workspace=event.get("cwd"))
        if not sdir or not sdir.exists():
            return 0
        board = SwarmBoard(sdir)
        member_name = member_env or board.find_member_by_session_id(session_id)
        if not member_name:
            return 0

    try:
        block = board.check_park_race(member_name)
    except Exception:
        return 0

    if block:
        sys.stdout.write(
            json.dumps(
                {
                    "decision": "block",
                    "reason": f"Stop hook blocked termination: {block['reason']}",
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
