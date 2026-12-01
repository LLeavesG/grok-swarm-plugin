"""Subprocess tests for hooks/stop_guard.py and hooks/stop_failure.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from swarm_core.board import SwarmBoard

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


class TestHooks(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name) / "repo"
        self.ws.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_hook(self, script_name: str, payload: dict, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "hooks" / script_name)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def test_stop_guard_noop_for_non_swarm_session(self) -> None:
        proc = self._run_hook("stop_guard.py", {"reason": "end_turn", "session_id": "unrelated", "cwd": str(self.ws)})
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")

    def test_stop_guard_blocks_lost_wakeup_race(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="Hook Race")
        board.add_member(name="alice", brief="Work on parser")
        res = board.read_for_member(member="alice")
        board.mark_wait(member="alice", since=res["latest_seq"])

        env = {"GROK_SWARM_DIR": str(board.dir), "GROK_SWARM_MEMBER": "alice"}

        # No new post -> allow clean sleep
        p_ok = self._run_hook("stop_guard.py", {"reason": "end_turn"}, env)
        self.assertEqual(p_ok.returncode, 0)
        self.assertEqual(p_ok.stdout.strip(), "")

        # Post arrives right before alice stops -> Stop Hook MUST block
        board.post(agent="coordinator", text="@alice urgent follow-up before sleeping")
        p_blk = self._run_hook("stop_guard.py", {"reason": "end_turn"}, env)
        self.assertEqual(p_blk.returncode, 0)
        reply = json.loads(p_blk.stdout)
        self.assertEqual(reply["decision"], "block")
        self.assertIn("new messages arrived", reply["reason"])

        # Non-end_turn session-end fire -> never blocks
        board.post(agent="coordinator", text="@alice another message")
        p_shut = self._run_hook("stop_guard.py", {"reason": "shutdown"}, env)
        self.assertEqual(p_shut.stdout.strip(), "")

    def test_stop_failure_marks_paused_quota(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="Quota Hook")
        board.add_member(name="bob", brief="Work on UI")
        env = {"GROK_SWARM_DIR": str(board.dir), "GROK_SWARM_MEMBER": "bob"}

        proc = self._run_hook(
            "stop_failure.py",
            {"error": "rate_limit", "errorDetails": "HTTP 429 capacity exceeded"},
            env,
        )
        self.assertEqual(proc.returncode, 0)
        m = board.read_members()["bob"]
        self.assertEqual(m["status"], "paused_quota")
        self.assertIn("rate_limit", m["last_error"])
        self.assertIn("PAUSED_QUOTA @bob", board.events_log_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
