"""Structural integrity tests for the Grok Build plugin bundle."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


class TestPluginLayout(unittest.TestCase):
    def test_manifest_mcp_hooks_and_skills_valid(self) -> None:
        manifest = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "grok-swarm")
        self.assertIn("version", manifest)

        mcp = json.loads((PLUGIN_ROOT / ".mcp.json").read_text(encoding="utf-8"))
        self.assertIn("swarm-board", mcp["mcpServers"])

        hooks = json.loads((PLUGIN_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        for ev in ("Stop", "SubagentStop", "StopFailure"):
            self.assertIn(ev, hooks["hooks"])

        skill_md = (PLUGIN_ROOT / "skills" / "swarm" / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(skill_md.startswith("---\n"))
        self.assertIn("name: swarm", skill_md)

        models_cfg = json.loads((PLUGIN_ROOT / "config" / "default-models.json").read_text(encoding="utf-8"))
        for preset in ("balanced", "flagship", "economy", "grok-only", "cross-vendor"):
            self.assertIn(preset, models_cfg["presets"])
            for role in ("coordinator", "worker", "verifier", "monitor"):
                self.assertIn(role, models_cfg["presets"][preset]["roles"])


if __name__ == "__main__":
    unittest.main()
