"""Tests for multi-model discovery, config layering, presets, aliases, and hot switching."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from swarm_core.board import SwarmBoard
from swarm_core.models import (
    load_models_config,
    parse_grok_models_output,
    pick_next_fallback,
    read_custom_models_from_toml,
    resolve_model_for_role,
    save_user_models_config,
)


SAMPLE_GROK_MODELS = """
You are logged in with cursor.com.

Default model: gemini-4-neon

Available models:
  - grok-4.7
  - grok-4.6
  * gemini-4-neon (default)
  - gemini-4-carbon
  - gpt-5.4
  - gemini-3.8-flash
"""


class TestModels(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "grok_home"
        self.ws = Path(self.tmp.name) / "repo"
        self.home.mkdir()
        self.ws.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse_grok_models_output(self) -> None:
        models, default_m = parse_grok_models_output(SAMPLE_GROK_MODELS)
        self.assertEqual(default_m, "gemini-4-neon")
        self.assertIn("grok-4.7", models)
        self.assertIn("gpt-5.4", models)
        self.assertEqual(len(models), 6)

    def test_read_custom_models_from_toml(self) -> None:
        (self.home / "config.toml").write_text(
            """
[model.local-qwen]
model = "qwen3-coder-480b"
base_url = "http://127.0.0.1:8000/v1"
name = "Local Qwen Coder"
api_backend = "chat_completions"
""",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"GROK_HOME": str(self.home)}):
            custom = read_custom_models_from_toml(self.ws)
        self.assertIn("local-qwen", custom)
        self.assertEqual(custom["local-qwen"]["model"], "qwen3-coder-480b")

    def test_layered_presets_aliases_and_fallback(self) -> None:
        with mock.patch.dict(os.environ, {"GROK_HOME": str(self.home)}):
            save_user_models_config(
                {
                    "aliases": {"ultra": "gpt-5.6-sol"},
                    "presets": {
                        "custom-fast": {
                            "description": "Custom fast preset",
                            "roles": {
                                "worker": {"model": "nonexistent-model", "effort": "medium", "fallback": ["grok-4.6", "gpt-5.4"]}
                            },
                        }
                    },
                },
                scope="user",
            )
            cfg = load_models_config(self.ws)
            self.assertEqual(cfg["aliases"]["ultra"], "gpt-5.6-sol")

            # Alias resolution
            sel_alias = resolve_model_for_role("worker", explicit_model="@ultra", workspace=self.ws)
            self.assertEqual(sel_alias.model, "gpt-5.6-sol")
            self.assertEqual(sel_alias.source, "alias:ultra")

            # Unavailable preset model falls back cleanly to first available model in chain
            sel_fb = resolve_model_for_role(
                "worker",
                preset="custom-fast",
                workspace=self.ws,
                available_models=["grok-4.6", "gpt-5.4"],
            )
            self.assertEqual(sel_fb.model, "grok-4.6")
            self.assertEqual(sel_fb.fallback, ["gpt-5.4"])

            nxt = pick_next_fallback("grok-4.6", ["grok-4.6", "gpt-5.4", "grok-4.7"], tried_models=["grok-4.6"])
            self.assertEqual(nxt, "gpt-5.4")

    def test_hot_switch_member_group_role_and_preset(self) -> None:
        with mock.patch.dict(os.environ, {"GROK_HOME": str(self.home)}):
            board = SwarmBoard.init_swarm(workspace=self.ws, title="Multi-Model", preset="balanced")
            board.add_member(name="fix-1", group="fix", brief="Fix pkg A", role="worker")
            board.add_member(name="fix-2", group="fix", brief="Fix pkg B", role="worker")
            board.add_member(name="verifier", brief="Verify fixes", role="verifier")

            # Switch whole @fix group to grok-4.7 with xhigh effort
            res_grp = board.switch_model(target="@fix", model="grok-4.7", effort="xhigh")
            self.assertEqual([c["member"] for c in res_grp["changed"]], ["fix-1", "fix-2"])
            roster = board.read_members()
            self.assertEqual(roster["fix-1"]["desired_model"], "grok-4.7")
            self.assertEqual(roster["fix-2"]["desired_effort"], "xhigh")
            self.assertNotEqual(roster["verifier"]["desired_model"], "grok-4.7")

            # Switch by role
            res_role = board.switch_model(target="role:verifier", model="gemini-4-carbon", effort="high")
            self.assertEqual([c["member"] for c in res_role["changed"]], ["verifier"])
            self.assertEqual(board.read_members()["verifier"]["desired_model"], "gemini-4-carbon")

            # Switch whole swarm preset to economy
            res_pre = board.switch_model(target="@all", preset="economy")
            self.assertEqual(res_pre["preset"], "economy")
            self.assertEqual(board.read_members()["verifier"]["desired_model"], "deepseek-v41-flash-1017")

    def test_difficulty_tier_routing_verifier_ceiling_and_escalation(self) -> None:
        with mock.patch.dict(os.environ, {"GROK_HOME": str(self.home)}):
            board = SwarmBoard.init_swarm(workspace=self.ws, title="Diff Tiers", preset="balanced", difficulty="L3")
            self.assertEqual(board.read_members()["coordinator"]["desired_model"], "gemini-4-neon")
            self.assertEqual(board.read_members()["coordinator"]["desired_effort"], "high")

            m_docs, _ = board.add_member(name="docs", brief="Fix README typos", difficulty="trivial")
            m_api, _ = board.add_member(name="api", brief="Refactor auth + DB pool", difficulty="L3")
            # Verifier omits difficulty -> inherits max(L1, L3) == L3 automatically (gpt-5.6-sol)
            m_ver, _ = board.add_member(name="verifier", brief="Verify all changes", role="verifier")
            m_ver_l1, _ = board.add_member(name="verifier-l1", brief="Verify L1", role="verifier", difficulty="L1")
            m_ver_l2, _ = board.add_member(name="verifier-l2", brief="Verify L2", role="verifier", difficulty="L2")
            m_mon_l1, _ = board.add_member(name="monitor-l1", brief="Watch", role="monitor", difficulty="L1")

            self.assertEqual(m_docs["difficulty"], "L1")
            self.assertEqual(m_docs["desired_model"], "grok-4.6")
            self.assertEqual(m_docs["desired_effort"], "high")

            self.assertEqual(m_api["difficulty"], "L3")
            self.assertEqual(m_api["desired_model"], "gemini-4-neon")
            self.assertEqual(m_api["desired_effort"], "high")

            self.assertEqual(m_ver["difficulty"], "L3")
            self.assertEqual(m_ver["desired_model"], "gpt-5.6-sol")
            self.assertEqual(m_ver_l1["desired_model"], "deepseek-v41-flash-1017")
            self.assertEqual(m_ver_l2["desired_model"], "gemini-4-neon")
            self.assertEqual(m_ver_l2["desired_effort"], "medium")
            self.assertEqual(m_mon_l1["desired_model"], "grok-4.6")
            self.assertEqual(m_mon_l1["desired_effort"], "low")

            # Escalate docs L1 -> L2 (grok-4.6 [xhigh]) -> L3 (gemini-4-neon [high])
            e1 = board.escalate_member("docs", reason="harder than expected")
            self.assertIsNotNone(e1)
            assert e1 is not None
            self.assertEqual((e1["from_difficulty"], e1["to_difficulty"]), ("L1", "L2"))
            self.assertEqual(e1["to_model"], "grok-4.6")
            self.assertEqual(e1["to_effort"], "xhigh")

            e_l4 = board.escalate_member("api", reason="race condition found")
            self.assertIsNotNone(e_l4)
            assert e_l4 is not None
            self.assertEqual(e_l4["to_difficulty"], "L4")
            self.assertEqual(e_l4["to_model"], "gemini-4-neon")
            self.assertEqual(e_l4["to_effort"], "high")

            # Already at L4 -> returns None
            self.assertIsNone(board.escalate_member("api"))


if __name__ == "__main__":
    unittest.main()
