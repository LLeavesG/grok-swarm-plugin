"""Tests for SwarmBoard: append-only log, event-sourced channels, mentions, 4 cursors, concurrency."""

from __future__ import annotations

import threading
import tempfile
import unittest
from pathlib import Path

from swarm_core.board import BoardError, SwarmBoard


class TestSwarmBoard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name) / "repo"
        self.ws.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_init_add_mentions_refs_screenshots_and_done(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="PDF Fix", preset="balanced")
        m1, p1 = board.add_member(name="parser", brief="Investigate font table in src/pdf.py", role="worker")
        self.assertEqual(p1["seq"], 1)
        self.assertIn("parser", p1["mentions"])
        self.assertEqual(m1["brief_seq"], 1)
        self.assertEqual(m1["last_read_seq"], 0)

        # Second member skips opening noise (its last_read_seq is set right before its own brief)
        m2, p2 = board.add_member(name="verifier", brief="Cross-check findings from parser", role="verifier")
        self.assertEqual(p2["seq"], 2)
        self.assertEqual(m2["last_read_seq"], 1)
        self.assertEqual(m2["wait_since"], 1)

        # Post with #seq reference, mention, and Screenshot progress reel line
        p3 = board.post(
            agent="parser",
            text="Root cause found (see #1). Please verify @verifier\nScreenshot: artifacts/before.png | Broken CJK spacing",
        )
        self.assertEqual(p3["seq"], 3)
        self.assertEqual(p3["mentions"], ["verifier"])
        self.assertEqual(p3["refs"], [1])
        self.assertEqual(p3["screenshots"], [{"path": "artifacts/before.png", "caption": "Broken CJK spacing"}])

        # Coordinator [done] without mentions completes swarm
        p4 = board.post(agent="coordinator", text="[done] All verified and merged.")
        self.assertTrue(p4["done"])
        self.assertEqual(board.read_swarm()["status"], "completed")

    def test_event_sourced_channels_and_main_mention_forbidden(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="Channels Test")
        board.add_member(name="alice", brief="Own parser")
        board.add_member(name="bob", brief="Own ui")

        c_ev = board.channel_op(actor="coordinator", action="channel_create", channel="parser", members_list=["alice"])
        self.assertEqual(c_ev["type"], "control")

        # Post in #parser while only alice is subscribed
        p_early = board.post(agent="coordinator", channel="parser", text="Check @#parser edge cases")
        self.assertEqual(p_early["mentions"], ["alice"])

        # Reject @#main to avoid accidental broadcast
        with self.assertRaises(BoardError):
            board.post(agent="alice", text="Hey @#main wake up everyone")

        # Subscribe bob AFTER p_early, then post again
        board.channel_op(actor="coordinator", action="channel_subscribe", channel="parser", members_list=["bob"])
        p_late = board.post(agent="alice", channel="parser", text="Syncing @#parser now")
        self.assertEqual(p_late["mentions"], ["bob", "coordinator"])

        # Event-sourced visibility: bob reading from 0 sees p_late (in #parser after subscribe) but NOT p_early
        bob_read = board.read_for_member(member="bob", since=0)
        seqs = [p["seq"] for p in bob_read["posts"]]
        self.assertNotIn(p_early["seq"], seqs)
        self.assertIn(p_late["seq"], seqs)

    def test_kill_permanent_lock_and_parent_ownership(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="Kill Rules")
        board.add_member(name="lead", brief="Lead work")
        board.add_member(name="helper", brief="Assist lead", parent_member="lead")
        board.add_member(name="other", brief="Other task", parent_member="coordinator")

        # lead cannot kill other (not spawned by lead)
        with self.assertRaises(BoardError):
            board.kill_member(name="other", actor="lead")

        # lead CAN kill helper it spawned
        board.kill_member(name="helper", actor="lead", reason="done")
        # Killed name cannot be reused
        with self.assertRaises(BoardError):
            board.add_member(name="helper", brief="Revive attempt")

        # Late runtime update MUST NOT overwrite killed status back to waiting/working
        board.update_member_runtime("helper", status="waiting", current_tool="Read")
        h = board.read_members()["helper"]
        self.assertTrue(h["killed"])
        self.assertEqual(h["status"], "killed")
        self.assertIsNone(h["current_tool"])

    def test_custom_cwd_and_tier_scaled_max_turns(self) -> None:
        sub_dir = self.ws / "nested_wt"
        sub_dir.mkdir()
        board = SwarmBoard.init_swarm(workspace=self.ws, title="CWD & Turns")
        m_l1, _ = board.add_member(name="w-l1", brief="Docs", difficulty="L1")
        m_l3, _ = board.add_member(name="w-l3", brief="Feature", difficulty="L3", cwd=sub_dir)
        m_custom, _ = board.add_member(name="w-custom", brief="Custom", difficulty="L2", max_turns=250)

        self.assertEqual(m_l1["max_turns"], 60)
        self.assertEqual(m_l3["max_turns"], 160)
        self.assertEqual(m_l3["worktree_path"], str(sub_dir.resolve()))
        self.assertEqual(m_custom["max_turns"], 250)

    def test_wait_and_stop_hook_race_lock(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="Race Lock")
        board.add_member(name="worker1", brief="Do task")
        read_res = board.read_for_member(member="worker1")
        latest = read_res["latest_seq"]

        # Safe park -> DONE
        wait_res = board.mark_wait(member="worker1", since=latest)
        self.assertEqual(wait_res["result"], "DONE")
        self.assertIsNone(board.check_park_race("worker1"))

        # New post arrives right before Stop hook finishes
        p_race = board.post(agent="coordinator", text="@worker1 wait, one more edge case!")
        block = board.check_park_race("worker1")
        self.assertIsNotNone(block)
        assert block is not None
        self.assertEqual(block["latest_seq"], p_race["seq"])
        self.assertEqual(board.read_members()["worker1"]["last_park_blocked_seq"], p_race["seq"])

        # Does not infinitely re-block for the same seq
        self.assertIsNone(board.check_park_race("worker1"))

    def test_concurrent_posts_keep_dense_monotonic_seq(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="Concurrency")
        board.add_member(name="w1", brief="w1")
        board.add_member(name="w2", brief="w2")

        errors = []

        def spam(agent: str) -> None:
            try:
                for i in range(15):
                    board.post(agent=agent, text=f"msg {i} from {agent}")
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=spam, args=("w1",))
        t2 = threading.Thread(target=spam, args=("w2",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(errors, [])

        entries = board.read_entries(since=0, include_control=True)
        seqs = [e["seq"] for e in entries]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        self.assertEqual(len(seqs), 32)  # 2 briefs + 30 posts


if __name__ == "__main__":
    unittest.main()
