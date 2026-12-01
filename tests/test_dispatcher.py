"""Tests for SwarmDispatcher: command building, hot model switch on resume, fork, single-flight, quota auto-fallback, worktree, stall monitor."""

from __future__ import annotations

import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Dict, List

from swarm_core.board import SwarmBoard
from swarm_core.dispatcher import (
    SwarmDispatcher,
    TurnOutcome,
    build_grok_command,
    create_member_worktree,
    remove_member_worktree,
)


class TestDispatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name) / "repo"
        self.ws.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_build_grok_command_fresh_resume_fork_and_readonly(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="Cmd Test", preset="balanced")
        m_w, _ = board.add_member(name="coder", brief="Edit code", role="worker", model="grok-4.7", effort="high")
        cmd_fresh = build_grok_command(grok_bin="grok", member=m_w, prompt="hi", cwd=self.ws)
        self.assertIn("-s", cmd_fresh)
        self.assertNotIn("-r", cmd_fresh)
        self.assertIn("grok-4.7", cmd_fresh)
        self.assertIn("--effort", cmd_fresh)
        self.assertNotIn("--disallowed-tools", cmd_fresh)

        # Warm resume with hot-switched model
        m_w["session_started"] = True
        m_w["desired_model"] = "gemini-4-carbon"
        cmd_resume = build_grok_command(grok_bin="grok", member=m_w, prompt="next", cwd=self.ws)
        self.assertIn("-r", cmd_resume)
        self.assertIn("gemini-4-carbon", cmd_resume)

        # Fork from coder + verifier read-only restrictions
        m_fork, _ = board.add_member(
            name="verifier",
            brief="Verify",
            role="verifier",
            fork_from="coder",
            model="gpt-5.4",
        )
        cmd_fork = build_grok_command(grok_bin="grok", member=m_fork, prompt="check", cwd=self.ws)
        self.assertIn("--fork-session", cmd_fork)
        self.assertIn(m_w["session_id"], cmd_fork)
        self.assertIn("--disallowed-tools", cmd_fork)
        self.assertIn("StrReplace,write", cmd_fork)

    def test_end_to_end_dispatch_single_flight_and_coordinator_wake(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="E2E")
        board.add_member(name="author", brief="Implement feature then ping @verifier", role="worker")
        board.add_member(name="verifier", brief="Wait for @author then report to @coordinator", role="verifier")

        calls: List[tuple[str, List[str]]] = []
        active_per_member: Dict[str, int] = {}
        max_concurrent_same_member = 0
        lock = threading.Lock()
        done_event = threading.Event()

        def fake_runner(cmd, env, cwd, on_activity):
            nonlocal max_concurrent_same_member
            member = env["GROK_SWARM_MEMBER"]
            with lock:
                active_per_member[member] = active_per_member.get(member, 0) + 1
                max_concurrent_same_member = max(max_concurrent_same_member, active_per_member[member])
                calls.append((member, list(cmd)))
            on_activity("Reading files")
            time.sleep(0.05)
            try:
                if member == "author":
                    board.post(agent="author", text="Done implementing. @verifier please check.")
                    board.mark_wait(member="author", since=board.latest_seq())
                elif member == "verifier":
                    posts = board.read_entries(since=0, include_control=False)
                    if any(p["agent"] == "author" for p in posts):
                        board.post(agent="verifier", text="@coordinator all tests pass!")
                        board.mark_wait(member="verifier", since=board.latest_seq())
                        done_event.set()
            finally:
                with lock:
                    active_per_member[member] -= 1
            return TurnOutcome(ok=True, returncode=0, text="ok")

        disp = SwarmDispatcher(board, poll_interval_sec=0.05, runner_fn=fake_runner)
        disp.start()
        try:
            self.assertTrue(done_event.wait(timeout=5.0), "verifier never reached coordinator")
            time.sleep(0.15)
        finally:
            disp.stop()

        self.assertEqual(max_concurrent_same_member, 1)
        events_log = board.events_log_path.read_text(encoding="utf-8")
        self.assertIn("WAKE @coordinator", events_log)
        roster = board.read_members()
        self.assertTrue(roster["author"]["session_started"])
        self.assertEqual(roster["author"]["applied_model"], roster["author"]["desired_model"])

    def test_quota_exhaustion_auto_fallback_and_resume(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="Quota Fallback", preset="balanced", auto_fallback=True)
        m, _ = board.add_member(name="w1", brief="Do heavy task", model="gemini-4-neon")
        seen_models: List[str] = []
        succeeded = threading.Event()

        def fake_runner(cmd, env, cwd, on_activity):
            m_idx = cmd.index("-m") + 1
            model_used = cmd[m_idx]
            seen_models.append(model_used)
            if len(seen_models) == 1:
                return TurnOutcome(ok=False, returncode=1, error="429 rate_limit exceeded", rate_limited=True)
            succeeded.set()
            return TurnOutcome(ok=True, returncode=0, text="recovered")

        disp = SwarmDispatcher(board, poll_interval_sec=0.05, runner_fn=fake_runner)
        disp.start()
        try:
            self.assertTrue(succeeded.wait(timeout=5.0), "auto-fallback did not recover")
            time.sleep(0.1)
        finally:
            disp.stop()

        self.assertEqual(len(seen_models), 2)
        self.assertEqual(seen_models[0], "gemini-4-neon")
        self.assertNotEqual(seen_models[1], "gemini-4-neon")
        roster = board.read_members()
        self.assertEqual(roster["w1"]["applied_model"], seen_models[1])
        self.assertIn("AUTO_FALLBACK @w1", board.events_log_path.read_text(encoding="utf-8"))

    def test_stall_monitor_nudge_cap_and_hibernation(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="Stall Test")
        board.add_member(name="silent", brief="Please reply")
        # Mark silent as waiting without posting anything (last_post_seq == 0 < brief_seq == 1)
        disp = SwarmDispatcher(board, runner_fn=lambda *a: TurnOutcome(ok=True, returncode=0))
        # Test deterministic check_stalls directly (prevent background run from changing state)
        disp._in_flight["silent"] = True  # block actual thread launch so status stays waiting
        n1 = disp.check_stalls()
        n2 = disp.check_stalls()
        n3 = disp.check_stalls()
        n4 = disp.check_stalls()
        self.assertEqual(len(n1), 1)
        self.assertEqual(len(n2), 1)
        self.assertEqual(len(n3), 1)
        self.assertEqual(len(n4), 0)  # capped at 3 nudges
        # 2 more quiet ticks -> hits 5 quiet ticks and hibernates
        disp.check_stalls()
        disp.check_stalls()
        self.assertTrue(disp._monitor_hibernated)

    def test_git_worktree_create_and_cleanup(self) -> None:
        subprocess.run(["git", "-C", str(self.ws), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.ws), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.ws), "config", "user.name", "Test"], check=True)
        (self.ws / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.ws), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(self.ws), "commit", "-m", "init"], check=True, capture_output=True)

        board = SwarmBoard.init_swarm(workspace=self.ws, title="WT")
        wt_path, branch = create_member_worktree(self.ws, board.dir, "wt-1", "fixer")
        self.assertTrue(wt_path.exists())
        self.assertTrue((wt_path / "README.md").exists())
        self.assertEqual(branch, "swarm/wt-1/fixer")

        remove_member_worktree(self.ws, str(wt_path), branch)
        self.assertFalse(wt_path.exists())

    def test_auto_escalate_on_worker_tag_and_verifier_rejects_plus_effort_downgrade(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="Auto Escalate", auto_escalate=True)
        board.add_member(name="coder", brief="Fix concurrency bug", difficulty="L2")
        board.add_member(name="verifier", brief="Verify coder", role="verifier", difficulty="L3")

        seen_runs: List[tuple[str, str, str]] = []
        done_ev = threading.Event()
        stage = {"step": 0}

        def fake_runner(cmd, env, cwd, on_activity):
            member = env["GROK_SWARM_MEMBER"]
            model = cmd[cmd.index("-m") + 1]
            effort = cmd[cmd.index("--effort") + 1] if "--effort" in cmd else ""
            seen_runs.append((member, model, effort))
            if member == "coder" and effort == "xhigh":
                # L2 starts at grok-4.6 [xhigh]; simulate model rejecting xhigh -> safe downgrade to high
                return TurnOutcome(ok=False, returncode=1, error="unsupported reasoning_effort xhigh")
            if member == "coder" and stage["step"] == 0:
                stage["step"] = 1
                # Worker requests escalation L2 -> L3 (gemini-4-neon [high])
                board.post(agent="coder", text="[escalate] Found deep deadlock beyond L2")
                return TurnOutcome(ok=True, returncode=0, text="escalating")
            if member == "coder" and stage["step"] == 1 and model == "gemini-4-neon":
                stage["step"] = 2
                # Now running at L3; simulate verifier rejecting twice to trigger L3 -> L4
                board.post(agent="verifier", text="[reject] @coder first bug")
                board.post(agent="verifier", text="[reject] @coder second bug")
                return TurnOutcome(ok=True, returncode=0, text="waiting")
            if member == "coder" and stage["step"] == 2 and board.read_members()["coder"]["difficulty"] == "L4":
                done_ev.set()
            return TurnOutcome(ok=True, returncode=0, text="ok")

        disp = SwarmDispatcher(board, poll_interval_sec=0.05, runner_fn=fake_runner)
        disp.start()
        try:
            self.assertTrue(done_ev.wait(timeout=5.0), f"expected L4 recovery, got runs={seen_runs}")
            time.sleep(0.1)
        finally:
            disp.stop()

        roster = board.read_members()
        self.assertEqual(roster["coder"]["difficulty"], "L4")
        self.assertEqual(roster["coder"]["desired_model"], "gemini-4-neon")
        self.assertEqual(roster["coder"]["applied_effort"], "high")
        ev_log = board.events_log_path.read_text(encoding="utf-8")
        self.assertIn("AUTO_ESCALATE @coder: L2->L3", ev_log)
        self.assertIn("AUTO_ESCALATE @coder: L3->L4", ev_log)

    def test_max_turns_preserves_session_started_and_auto_continues_with_resume(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="MaxTurns Resume", auto_continue_on_max_turns=2)
        m, _ = board.add_member(name="rust-worker", brief="Build and bench", difficulty="L3")
        sid = m["session_id"]

        seen_cmds: List[List[str]] = []
        finished = threading.Event()

        def fake_runner(cmd, env, cwd, on_activity):
            seen_cmds.append(list(cmd))
            if len(seen_cmds) == 1:
                # First run uses -s <sid> and hits max turns
                return TurnOutcome(
                    ok=False,
                    returncode=1,
                    error="Error: max turns reached",
                    session_created=True,
                    max_turns_reached=True,
                )
            # Second run MUST use -r <sid> (auto-continue) and succeed
            finished.set()
            return TurnOutcome(ok=True, returncode=0, text="done", session_created=True)

        disp = SwarmDispatcher(board, poll_interval_sec=0.05, runner_fn=fake_runner)
        disp.start()
        try:
            self.assertTrue(finished.wait(timeout=5.0), f"auto-continue never ran; cmds={seen_cmds}")
            time.sleep(0.1)
        finally:
            disp.stop()

        self.assertEqual(len(seen_cmds), 2)
        self.assertIn("-s", seen_cmds[0])
        self.assertNotIn("-r", seen_cmds[0])
        self.assertIn("160", seen_cmds[0])  # L3 tier max_turns=160
        self.assertIn("-r", seen_cmds[1])
        self.assertIn(sid, seen_cmds[1])
        self.assertNotIn("-s", seen_cmds[1])
        roster = board.read_members()
        self.assertTrue(roster["rust-worker"]["session_started"])
        self.assertEqual(roster["rust-worker"]["max_turns_continuations"], 0)
        self.assertIn("AUTO_CONTINUE @rust-worker", board.events_log_path.read_text(encoding="utf-8"))

    def test_session_id_already_in_use_self_heals_to_resume(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="SelfHeal")
        m, _ = board.add_member(name="w1", brief="Do work", difficulty="L2")
        sid = m["session_id"]

        seen_cmds: List[List[str]] = []
        healed = threading.Event()

        def fake_runner(cmd, env, cwd, on_activity):
            seen_cmds.append(list(cmd))
            if "-s" in cmd:
                return TurnOutcome(ok=False, returncode=1, error=f"Session ID {sid} is already in use.")
            healed.set()
            return TurnOutcome(ok=True, returncode=0, text="resumed ok", session_created=True)

        disp = SwarmDispatcher(board, poll_interval_sec=0.05, runner_fn=fake_runner)
        disp.start()
        try:
            self.assertTrue(healed.wait(timeout=5.0), f"self-heal never switched to -r; cmds={seen_cmds}")
            time.sleep(0.1)
        finally:
            disp.stop()

        self.assertEqual(len(seen_cmds), 2)
        self.assertIn("-s", seen_cmds[0])
        self.assertIn("-r", seen_cmds[1])
        self.assertNotIn("-s", seen_cmds[1])
        self.assertTrue(board.read_members()["w1"]["session_started"])


if __name__ == "__main__":
    unittest.main()
