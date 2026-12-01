"""End-to-end tests for MCP stdio JSON-RPC server, HTTP Live Dashboard, and statusline."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from swarm_core.board import SwarmBoard
from swarm_core.ui_server import SwarmUIServer

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


class TestMcpAndUi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name) / "repo"
        self.ws.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_mcp_stdio_full_protocol_flow(self) -> None:
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "swarm_init",
                    "arguments": {
                        "title": "MCP Flow",
                        "workspace": str(self.ws),
                        "preset": "balanced",
                        "start_dispatcher": False,
                        "start_ui": False,
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "swarm_add",
                    "arguments": {
                        "name": "fix",
                        "tasks": ["Fix auth", "Fix billing"],
                        "workspace": str(self.ws),
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "swarm_model",
                    "arguments": {
                        "target": "@fix",
                        "model": "grok-4.7",
                        "effort": "high",
                        "workspace": str(self.ws),
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 55,
                "method": "tools/call",
                "params": {
                    "name": "swarm_model",
                    "arguments": {
                        "target": "fix-1",
                        "difficulty": "L4",
                        "workspace": str(self.ws),
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "swarm_status",
                    "arguments": {"format": "json", "workspace": str(self.ws)},
                },
            },
        ]
        stdin_blob = "\n".join(json.dumps(r) for r in requests) + "\n"
        proc = subprocess.run(
            [sys.executable, str(PLUGIN_ROOT / "scripts" / "swarm_mcp_server.py")],
            input=stdin_blob,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        by_id = {r["id"]: r for r in responses}

        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "swarm-board")
        tool_names = {t["name"] for t in by_id[2]["result"]["tools"]}
        self.assertTrue({"swarm_init", "swarm_add", "swarm_post", "swarm_read", "swarm_wait", "swarm_model", "swarm_models"}.issubset(tool_names))
        self.assertFalse(by_id[3]["result"]["isError"])
        self.assertFalse(by_id[4]["result"]["isError"])
        added = by_id[4]["result"]["structuredContent"]["added"]
        self.assertEqual([a["name"] for a in added], ["fix-1", "fix-2"])

        switched = by_id[5]["result"]["structuredContent"]["changed"]
        self.assertEqual(len(switched), 2)
        self.assertTrue(all(c["to_model"] == "grok-4.7" for c in switched))

        tier_sw = by_id[55]["result"]["structuredContent"]["changed"]
        self.assertEqual(tier_sw[0]["to_difficulty"], "L4")
        self.assertEqual(tier_sw[0]["to_model"], "gemini-4-neon")

        status = by_id[6]["result"]["structuredContent"]
        self.assertEqual(status["post_count"], 2)

    def test_ui_server_and_statusline(self) -> None:
        board = SwarmBoard.init_swarm(workspace=self.ws, title="Dashboard Test", preset="balanced")
        board.add_member(name="worker1", brief="Build API")
        server = SwarmUIServer(board, port=0)
        url = server.start()
        try:
            with urlopen(url + "/") as resp:
                html = resp.read().decode("utf-8")
                self.assertIn("Grok Swarm", html)
                self.assertIn("Members & Models", html)

            with urlopen(url + "/api/view") as resp:
                view = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(view["swarm"]["title"], "Dashboard Test")
                self.assertEqual(len(view["members"]), 2)

            req = Request(
                url + "/api/switch-model",
                data=json.dumps({"target": "worker1", "model": "gpt-5.4", "effort": "high"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req) as resp:
                sw_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(sw_res["changed"][0]["to_model"], "gpt-5.4")

            # Verify statusline script prints compact summary with OSC 8 link
            sl = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "scripts" / "statusline.py")],
                input=json.dumps({"cwd": str(self.ws)}),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sl.returncode, 0)
            self.assertIn("Dashboard Test", sl.stdout)
            self.assertIn(url, sl.stdout)
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main()
