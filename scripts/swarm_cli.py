#!/usr/bin/env python3
"""Standalone CLI for inspecting, steering, hot-switching models, and viewing Grok Swarm."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from swarm_core.board import BoardError, SwarmBoard
from swarm_core.models import discover_available_models
from swarm_core.paths import detect_workspace_root, resolve_swarm_dir
from swarm_core.ui_server import SwarmUIServer
from swarm_core.view import build_view, format_cli_summary


def _load_board(args: argparse.Namespace) -> SwarmBoard:
    sdir = resolve_swarm_dir(workspace=args.workspace, swarm_id=args.swarm_id, swarm_dir=args.swarm_dir)
    if not sdir:
        raise BoardError("no active swarm found for this workspace")
    return SwarmBoard(sdir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swarm-cli", description="Grok Build /swarm CLI")
    parser.add_argument("--workspace", default=None, help="Workspace root directory")
    parser.add_argument("--swarm-id", default=None, help="Specific swarm ID")
    parser.add_argument("--swarm-dir", default=None, help="Explicit swarm directory")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="Show swarm summary")
    p_status.add_argument("--json", action="store_true")

    p_models = sub.add_parser("models", help="List available models & presets")
    p_models.add_argument("--json", action="store_true")

    p_model = sub.add_parser("model", help="Hot-switch model, effort, difficulty tier, or preset")
    p_model.add_argument("--target", default="@all", help="Member name, @group, role:<role>, or @all")
    p_model.add_argument("--model", default=None, help="Model ID or alias")
    p_model.add_argument("--effort", default=None, help="Reasoning effort")
    p_model.add_argument("--difficulty", default=None, help="Difficulty tier (L1/L2/L3/L4 or trivial/standard/complex/hardcore)")
    p_model.add_argument("--escalate", action="store_true", help="Escalate target member up one difficulty tier")
    p_model.add_argument("--preset", default=None, help="Swarm preset name")

    p_post = sub.add_parser("post", help="Post to the board")
    p_post.add_argument("--agent", default="coordinator")
    p_post.add_argument("--channel", default="main")
    p_post.add_argument("text")

    p_ui = sub.add_parser("ui", help="Run deterministic HTTP Live Dashboard")
    p_ui.add_argument("--port", type=int, default=0)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "models":
            ws = detect_workspace_root(args.workspace)
            cat = discover_available_models(ws)
            if args.json:
                print(json.dumps(cat, indent=2, ensure_ascii=False))
            else:
                print(f"Default model: {cat['default_model']}")
                print(f"Default preset: {cat['default_preset']} (auto_fallback={cat['auto_fallback']})")
                print(f"Aliases: {json.dumps(cat['aliases'])}")
                print("\nDifficulty Tiers (L1-L4):")
                diff_cfg = cat.get("difficulty_routing") or {}
                print(
                    f"  auto_escalate={diff_cfg.get('auto_escalate', True)}, "
                    f"escalate_after_rejects={diff_cfg.get('escalate_after_rejects', 2)}"
                )
                for tkey, tdef in (diff_cfg.get("tiers") or {}).items():
                    roles_str = ", ".join(
                        f"{r}={rc.get('model')}[{rc.get('effort', 'default')}]"
                        for r, rc in (tdef.get("roles") or {}).items()
                        if r in ("worker", "verifier")
                    )
                    print(f"  - {tkey} ({tdef.get('name', '')}): {roles_str}")
                print("\nPresets:")
                for pname, pdef in cat["presets"].items():
                    roles_str = ", ".join(
                        f"{r}={rc.get('model')}[{rc.get('effort', 'default')}]"
                        for r, rc in (pdef.get("roles") or {}).items()
                    )
                    print(f"  - {pname}: {roles_str}")
                print(f"\nAvailable models ({len(cat['all_models'])}): {', '.join(cat['all_models'])}")
            return 0

        board = _load_board(args)
        if args.cmd == "status":
            view = build_view(board)
            if args.json:
                print(json.dumps(view, indent=2, ensure_ascii=False))
            else:
                print(format_cli_summary(view))
            return 0

        if args.cmd == "model":
            if args.escalate:
                res = board.escalate_member(args.target.lstrip("@"), to_difficulty=args.difficulty, reason="cli-escalate")
            else:
                res = board.switch_model(
                    target=args.target,
                    model=args.model,
                    effort=args.effort,
                    difficulty=args.difficulty,
                    preset=args.preset,
                    reason="cli",
                )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "post":
            entry = board.post(agent=args.agent, text=args.text, channel=args.channel)
            print(json.dumps(entry, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "ui":
            server = SwarmUIServer(board, port=args.port)
            url = server.start()
            print(f"Grok Swarm Live UI running at {url} (Ctrl+C to stop)")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                server.stop()
            return 0
    except (BoardError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
