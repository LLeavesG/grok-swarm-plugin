#!/usr/bin/env python3
"""StopFailure hook: captures rate_limit/quota exhaustion for Swarm members."""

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

    swarm_dir_env = os.environ.get("GROK_SWARM_DIR")
    member_env = os.environ.get("GROK_SWARM_MEMBER")
    session_id = str(event.get("session_id") or event.get("sessionId") or "")

    sdir = Path(swarm_dir_env).expanduser().resolve() if swarm_dir_env else resolve_swarm_dir(workspace=event.get("cwd"))
    if not sdir or not sdir.exists():
        return 0

    try:
        board = SwarmBoard(sdir)
        member_name = member_env or board.find_member_by_session_id(session_id)
        if not member_name:
            return 0
        err_type = str(event.get("error") or "unknown")
        details = str(event.get("errorDetails") or event.get("error_details") or event.get("lastAssistantMessage") or "")[:300]
        if err_type == "rate_limit":
            board.update_member_runtime(
                member_name,
                status="paused_quota",
                current_tool=None,
                last_error=f"rate_limit: {details}",
            )
            board.emit_coordinator_event(
                f"PAUSED_QUOTA @{member_name} hit rate_limit ({details[:120]})"
            )
        else:
            board.update_member_runtime(
                member_name,
                current_tool=None,
                last_error=f"{err_type}: {details}",
            )
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
