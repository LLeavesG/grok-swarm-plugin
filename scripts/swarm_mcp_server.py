#!/usr/bin/env python3
"""Pure-stdlib MCP (JSON-RPC 2.0 over stdio) server for Grok Build `/swarm`.

Exposes blackboard, multi-model routing & hot switching, event-sourced channels,
zero-token wait, worktree/fork worker management, and starts the background
SwarmDispatcher + deterministic Live UI HTTP server on demand.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from swarm_core.board import BoardError, SwarmBoard
from swarm_core.dispatcher import (
    SwarmDispatcher,
    create_member_worktree,
    remove_member_worktree,
)
from swarm_core.models import (
    discover_available_models,
    save_user_models_config,
)
from swarm_core.paths import detect_workspace_root, resolve_swarm_dir
from swarm_core.ui_server import SwarmUIServer
from swarm_core.view import build_view, format_cli_summary

SERVER_INFO = {"name": "swarm-board", "version": "1.0.0"}
PROTOCOL_VERSION = "2024-11-05"


class SwarmRuntimeManager:
    """Keeps active SwarmDispatcher and SwarmUIServer instances per swarm_dir."""

    def __init__(self) -> None:
        self._dispatchers: Dict[str, SwarmDispatcher] = {}
        self._ui_servers: Dict[str, SwarmUIServer] = {}

    def ensure_running(
        self,
        board: SwarmBoard,
        *,
        start_dispatcher: bool = True,
        start_ui: bool = True,
        max_parallel: int = 6,
    ) -> Dict[str, Any]:
        key = str(board.dir)
        disp = self._dispatchers.get(key)
        if start_dispatcher and disp is None:
            disp = SwarmDispatcher(board, max_parallel=max_parallel)
            disp.start()
            self._dispatchers[key] = disp

        ui = self._ui_servers.get(key)
        if start_ui and ui is None:
            ui = SwarmUIServer(
                board,
                on_wake_member=(lambda m: disp.enqueue_member(m, [])) if disp else None,
            )
            ui.start()
            self._ui_servers[key] = ui

        return {
            "dispatcher_running": disp is not None,
            "ui_url": ui.url if ui else board.read_swarm().get("ui_url"),
        }

    def get_dispatcher(self, board: SwarmBoard) -> Optional[SwarmDispatcher]:
        return self._dispatchers.get(str(board.dir))

    def shutdown_all(self) -> None:
        for disp in self._dispatchers.values():
            disp.stop()
        for ui in self._ui_servers.values():
            ui.stop()
        self._dispatchers.clear()
        self._ui_servers.clear()


TOOLS: List[Dict[str, Any]] = [
    {
        "name": "swarm_init",
        "description": "Initialize a new Antigravity-style swarm blackboard in the workspace, apply a multi-model preset, and start the event-driven worker dispatcher + live deterministic dashboard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Human-readable title for this swarm"},
                "workspace": {"type": "string", "description": "Workspace/git repo root (auto-detected if omitted)"},
                "preset": {"type": "string", "description": "Multi-model preset name (balanced, flagship, economy, grok-only, cross-vendor, or custom)"},
                "difficulty": {"type": "string", "description": "Optional default task difficulty tier for the swarm (L1/L2/L3/L4 or trivial/standard/complex/hardcore)"},
                "coordinator_model": {"type": "string", "description": "Optional coordinator model override or alias"},
                "coordinator_effort": {"type": "string", "description": "Optional reasoning effort (none/minimal/low/medium/high/xhigh/max)"},
                "auto_fallback": {"type": "boolean", "description": "Automatically switch to fallback model on rate_limit/quota exhaustion (default true)"},
                "auto_escalate": {"type": "boolean", "description": "Automatically escalate a worker to the next difficulty tier on [escalate] or repeated verifier [reject] (default true)"},
                "max_turns": {"type": "integer", "description": "Optional default --max-turns per worker invocation (otherwise tier-scaled: L1=60, L2=100, L3=160, L4=240)"},
                "auto_continue_on_max_turns": {"type": "integer", "description": "Max automatic warm `-r` continuations when a worker hits max_turns (default 2)"},
                "max_parallel": {"type": "integer", "description": "Maximum concurrent workers (default 6)"},
                "start_ui": {"type": "boolean", "description": "Start loopback live dashboard HTTP server (default true)"},
                "start_dispatcher": {"type": "boolean", "description": "Start background worker dispatcher (default true)"},
                "swarm_id": {"type": "string", "description": "Optional explicit swarm slug"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "swarm_add",
        "description": "Add one named member (or a numbered pool via `tasks` or `count`) to the swarm, post public brief(s), optionally create isolated git worktree(s) or fork an existing member's session, and assign role/model/effort.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Member name (or group prefix when `tasks`/`count` is set, e.g. 'fix' -> fix-1..N)"},
                "brief": {"type": "string", "description": "Public task brief posted to the board (ownership, boundaries, done criteria)"},
                "tasks": {"type": "array", "items": {"type": "string"}, "description": "Optional list of briefs to spawn numbered pool name-1..N"},
                "count": {"type": "integer", "description": "Optional pool size when spawning identical workers name-1..N"},
                "role": {"type": "string", "enum": ["worker", "verifier", "monitor"], "description": "Member role (default: worker)"},
                "difficulty": {"type": "string", "description": "Subtask difficulty tier: L1 (trivial), L2 (standard), L3 (complex), L4 (hardcore). Routes role to tier-specific model/effort/fallback. For verifier, defaults to max(active workers' difficulty)."},
                "model": {"type": "string", "description": "Explicit model ID or alias (flagship/coder/reviewer/fast/cheap). Overrides difficulty/preset."},
                "effort": {"type": "string", "description": "Reasoning effort override (none/minimal/low/medium/high/xhigh/max)"},
                "workspace_mode": {"type": "string", "enum": ["inherit", "worktree"], "description": "inherit (shared workspace, default) or worktree (isolated git worktree)"},
                "cwd": {"type": "string", "description": "Optional custom working directory for the worker (useful for nested sub-repos or pre-created worktrees when workspace_mode='inherit')"},
                "max_turns": {"type": "integer", "description": "Optional --max-turns override for this member (default tier-scaled: L1=60, L2=100, L3=160, L4=240)"},
                "tool_profile": {"type": "string", "enum": ["full", "readonly", "verifier"], "description": "Tool capability boundary (defaults to full for worker, verifier for verifier, readonly for monitor)"},
                "channels": {"type": "array", "items": {"type": "string"}, "description": "Optional extra channels to subscribe to"},
                "fork_from": {"type": "string", "description": "Optional existing member name to hot-fork conversation context from"},
                "parent_member": {"type": "string", "description": "Spawning member (default: coordinator)"},
                "swarm_dir": {"type": "string", "description": "Optional explicit swarm directory"},
                "workspace": {"type": "string", "description": "Optional workspace path"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "swarm_post",
        "description": "Post a message to the shared append-only blackboard. Supports @name, @group, @#channel, @all mentions (rejects @#main), #seq references, and `Screenshot: <path> | <caption>` frames.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "description": "Posting member name (e.g. coordinator, parser, verifier)"},
                "text": {"type": "string", "description": "Post body"},
                "channel": {"type": "string", "description": "Channel name (default: main)"},
                "refs": {"type": "array", "items": {"type": "integer"}, "description": "Optional extra #seq numbers referenced"},
                "swarm_dir": {"type": "string"},
                "workspace": {"type": "string"},
            },
            "required": ["agent", "text"],
        },
    },
    {
        "name": "swarm_read",
        "description": "Read board posts visible to a member since its last_read_seq (or explicit `since`), advancing its `last_read_seq` cursor.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "member": {"type": "string", "description": "Reading member name (default: coordinator)"},
                "since": {"type": "integer", "description": "Optional explicit seq cursor override"},
                "channel": {"type": "string", "description": "Optional channel filter"},
                "limit": {"type": "integer", "description": "Max posts to return (default 100)"},
                "swarm_dir": {"type": "string"},
                "workspace": {"type": "string"},
            },
        },
    },
    {
        "name": "swarm_get",
        "description": "Fetch exact posts by #seq numbers (pointer reference lookup without re-reading the entire board).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "seqs": {"type": "array", "items": {"type": "integer"}, "description": "List of post sequence numbers"},
                "swarm_dir": {"type": "string"},
                "workspace": {"type": "string"},
            },
            "required": ["seqs"],
        },
    },
    {
        "name": "swarm_wait",
        "description": "Park a member on the board at 0 token cost until mentioned. Returns DONE (end turn immediately) or NEW_MESSAGES if posts landed after `since`.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "member": {"type": "string", "description": "Member entering wait state"},
                "since": {"type": "integer", "description": "Exact last_read_seq actually read by this member"},
                "mentions_only": {"type": "boolean", "description": "Wake only on @name/@group/@#channel/@all (default true)"},
                "swarm_dir": {"type": "string"},
                "workspace": {"type": "string"},
            },
            "required": ["member"],
        },
    },
    {
        "name": "swarm_kill",
        "description": "Permanently retire a member (killed names cannot be reused). Optionally cleans up its isolated git worktree.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Member name to kill"},
                "actor": {"type": "string", "description": "Caller member name (default: coordinator)"},
                "reason": {"type": "string", "description": "Optional reason logged to board"},
                "cleanup_worktree": {"type": "boolean", "description": "Remove member's git worktree & branch if isolated (default true)"},
                "swarm_dir": {"type": "string"},
                "workspace": {"type": "string"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "swarm_channel",
        "description": "Manage event-sourced channels via control frames in board.jsonl (channel_create, channel_subscribe, channel_unsubscribe, channel_archive).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["channel_create", "channel_subscribe", "channel_unsubscribe", "channel_archive"]},
                "channel": {"type": "string", "description": "Channel name (without #)"},
                "members": {"type": "array", "items": {"type": "string"}, "description": "Member names to subscribe/unsubscribe"},
                "actor": {"type": "string", "description": "Actor performing channel op (default: coordinator)"},
                "swarm_dir": {"type": "string"},
                "workspace": {"type": "string"},
            },
            "required": ["action", "channel"],
        },
    },
    {
        "name": "swarm_plan",
        "description": "Write/update static plan.json (objectives, threads, per-member tasks) used by the deterministic zero-token Overview dashboard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "objectives": {"type": "array", "items": {"type": "string"}},
                "threads": {"type": "array", "items": {"type": "object"}},
                "tasks": {"type": "object", "description": "Map of member_name -> short task summary"},
                "swarm_dir": {"type": "string"},
                "workspace": {"type": "string"},
            },
        },
    },
    {
        "name": "swarm_status",
        "description": "Return deterministic swarm status: roster, 4 cursors, model assignments, recent posts, graph summary, and Live UI URL.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "format": {"type": "string", "enum": ["text", "json"], "description": "Output format (default: text)"},
                "swarm_dir": {"type": "string"},
                "workspace": {"type": "string"},
            },
        },
    },
    {
        "name": "swarm_models",
        "description": "Discover all available Grok Build models (`grok models` + custom `[model.*]` in config.toml), presets, aliases, and current swarm member model routing.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh": {"type": "boolean", "description": "Bypass 60s cache and re-query `grok models`"},
                "workspace": {"type": "string"},
            },
        },
    },
    {
        "name": "swarm_model",
        "description": "Hot-switch model/effort for a member, @group, role:<role>, or @all (preserving full conversation history on next turn), switch the swarm preset, or persist a custom preset/alias.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Target member name, @group, role:worker/verifier/monitor, or @all (default: @all when switching preset)"},
                "difficulty": {"type": "string", "description": "Switch target to a difficulty tier (L1/L2/L3/L4 or trivial/standard/complex/hardcore)"},
                "escalate": {"type": "boolean", "description": "Upgrade target member up one difficulty tier in place (L1->L2->L3->L4)"},
                "model": {"type": "string", "description": "New model ID or alias (e.g. grok-4.7, gemini-4-carbon, gpt-5.4, flagship, fast)"},
                "effort": {"type": "string", "description": "New reasoning effort (none/minimal/low/medium/high/xhigh/max)"},
                "preset": {"type": "string", "description": "Switch swarm to a named multi-model preset (balanced, flagship, economy, grok-only, cross-vendor, or custom)"},
                "resume_paused": {"type": "boolean", "description": "Wake member immediately if it was paused_quota (default true)"},
                "save_preset": {"type": "object", "description": "Optional custom preset definition to persist: {name, description, roles: {...}, scope?: 'user'|'project'}"},
                "save_alias": {"type": "object", "description": "Optional custom alias to persist: {alias, model, scope?: 'user'|'project'}"},
                "save_difficulty_tier": {"type": "object", "description": "Optional difficulty tier override to persist: {tier: 'L1'|'L2'|'L3'|'L4', roles: {...}, description?: '...', scope?: 'user'|'project'}"},
                "swarm_dir": {"type": "string"},
                "workspace": {"type": "string"},
            },
        },
    },
]


def _resolve_board(args: Dict[str, Any]) -> SwarmBoard:
    sdir = resolve_swarm_dir(
        workspace=args.get("workspace"),
        swarm_id=args.get("swarm_id"),
        swarm_dir=args.get("swarm_dir"),
    )
    if not sdir:
        raise BoardError("no active swarm found for this workspace; call swarm_init first")
    return SwarmBoard(sdir)


def handle_tool_call(mgr: SwarmRuntimeManager, name: str, args: Dict[str, Any]) -> Any:
    if name == "swarm_models":
        ws = detect_workspace_root(args.get("workspace"))
        return discover_available_models(ws, force_refresh=bool(args.get("refresh", False)))

    if name == "swarm_init":
        ws = detect_workspace_root(args.get("workspace"))
        catalog = discover_available_models(ws)
        board = SwarmBoard.init_swarm(
            workspace=ws,
            title=str(args["title"]),
            preset=args.get("preset"),
            difficulty=args.get("difficulty"),
            coordinator_model=args.get("coordinator_model"),
            coordinator_effort=args.get("coordinator_effort"),
            auto_fallback=bool(args.get("auto_fallback", True)),
            auto_escalate=args.get("auto_escalate"),
            max_turns=args.get("max_turns"),
            auto_continue_on_max_turns=args.get("auto_continue_on_max_turns"),
            swarm_id=args.get("swarm_id"),
            available_models=catalog.get("all_models") or None,
        )
        rt = mgr.ensure_running(
            board,
            start_dispatcher=bool(args.get("start_dispatcher", True)),
            start_ui=bool(args.get("start_ui", True)),
            max_parallel=int(args.get("max_parallel", 6)),
        )
        meta = board.read_swarm()
        return {
            "swarm_id": meta["swarm_id"],
            "swarm_dir": str(board.dir),
            "workspace": meta["workspace"],
            "preset": meta["preset"],
            "default_difficulty": meta.get("default_difficulty"),
            "auto_fallback": meta["auto_fallback"],
            "auto_escalate": meta.get("auto_escalate", True),
            "ui_url": rt["ui_url"],
            "dispatcher_running": rt["dispatcher_running"],
            "coordinator_events_log": str(board.events_log_path),
            "monitor_command_hint": f"tail -n 0 -f {board.events_log_path}",
        }

    if name == "swarm_model":
        ws = detect_workspace_root(args.get("workspace"))
        saved_paths: List[str] = []
        if args.get("save_preset"):
            sp = args["save_preset"]
            pname = str(sp["name"]).strip()
            scope = str(sp.get("scope", "user"))
            p = save_user_models_config(
                {"presets": {pname: {"description": sp.get("description", ""), "roles": sp["roles"]}}},
                scope=scope,
                workspace=ws,
            )
            saved_paths.append(str(p))
        if args.get("save_alias"):
            sa = args["save_alias"]
            p = save_user_models_config(
                {"aliases": {str(sa["alias"]).strip(): str(sa["model"]).strip()}},
                scope=str(sa.get("scope", "user")),
                workspace=ws,
            )
            saved_paths.append(str(p))
        if args.get("save_difficulty_tier"):
            sdt = args["save_difficulty_tier"]
            tier_key = str(sdt["tier"]).strip().upper()
            tier_body: Dict[str, Any] = {"roles": sdt["roles"]}
            if sdt.get("description"):
                tier_body["description"] = str(sdt["description"])
            p = save_user_models_config(
                {"difficulty_routing": {"tiers": {tier_key: tier_body}}},
                scope=str(sdt.get("scope", "user")),
                workspace=ws,
            )
            saved_paths.append(str(p))

        if (
            not args.get("target")
            and not args.get("model")
            and not args.get("preset")
            and not args.get("effort")
            and not args.get("difficulty")
            and not args.get("escalate")
        ):
            return {"saved_config": saved_paths}

        board = _resolve_board(args)
        catalog = discover_available_models(board.read_swarm().get("workspace"))
        if args.get("escalate"):
            target_member = str(args.get("target") or "").strip().lstrip("@")
            if not target_member:
                raise BoardError("target member is required when escalate=true")
            esc = board.escalate_member(
                target_member,
                to_difficulty=args.get("difficulty"),
                reason="mcp-swarm_model-escalate",
                available_models=catalog.get("all_models") or None,
            )
            res: Dict[str, Any] = {"escalated": esc}
        else:
            res = board.switch_model(
                target=str(args.get("target") or "@all"),
                model=args.get("model"),
                effort=args.get("effort"),
                preset=args.get("preset"),
                difficulty=args.get("difficulty"),
                reason="mcp-swarm_model",
                resume_paused=bool(args.get("resume_paused", True)),
                available_models=catalog.get("all_models") or None,
            )
            disp = mgr.get_dispatcher(board)
            if disp:
                for item in res.get("changed", []):
                    if item.get("resumed_from_quota"):
                        disp.enqueue_member(item["member"], [])
        if saved_paths:
            res["saved_config"] = saved_paths
        return res

    board = _resolve_board(args)

    if name == "swarm_add":
        meta = board.read_swarm()
        ws = Path(meta["workspace"])
        catalog = discover_available_models(ws)
        base_name = str(args["name"]).strip().lower()
        tasks = args.get("tasks")
        count = args.get("count")
        workspace_mode = str(args.get("workspace_mode") or "inherit")
        added: List[Dict[str, Any]] = []

        if tasks and isinstance(tasks, list):
            items = [(f"{base_name}-{i + 1}", str(t), base_name) for i, t in enumerate(tasks)]
        elif count and int(count) > 1:
            brief = str(args.get("brief") or "")
            items = [(f"{base_name}-{i + 1}", brief, base_name) for i in range(int(count))]
        else:
            brief = str(args.get("brief") or "").strip()
            if not brief:
                raise BoardError("brief is required when adding a single member")
            items = [(base_name, brief, None)]

        for member_name, brief_text, group_name in items:
            wt_path: Optional[str] = None
            wt_branch: Optional[str] = None
            if workspace_mode == "worktree":
                p, br = create_member_worktree(ws, board.dir, meta["swarm_id"], member_name)
                wt_path, wt_branch = str(p), br
            member, post = board.add_member(
                name=member_name,
                brief=brief_text,
                role=str(args.get("role") or "worker"),
                group=group_name,
                parent_member=str(args.get("parent_member") or "coordinator"),
                difficulty=args.get("difficulty"),
                model=args.get("model"),
                effort=args.get("effort"),
                workspace_mode=workspace_mode,
                cwd=args.get("cwd"),
                worktree_path=wt_path,
                worktree_branch=wt_branch,
                max_turns=args.get("max_turns"),
                tool_profile=args.get("tool_profile"),
                channels=args.get("channels"),
                fork_from=args.get("fork_from"),
                available_models=catalog.get("all_models") or None,
            )
            added.append(
                {
                    "name": member["name"],
                    "role": member["role"],
                    "difficulty": member.get("difficulty"),
                    "max_turns": member.get("max_turns"),
                    "model": member["desired_model"],
                    "effort": member["desired_effort"],
                    "workspace_mode": member["workspace_mode"],
                    "worktree_path": member["worktree_path"],
                    "worktree_branch": member["worktree_branch"],
                    "brief_seq": post["seq"],
                }
            )
        disp = mgr.get_dispatcher(board)
        if disp:
            disp.tick()
        return {"added": added}

    if name == "swarm_post":
        entry = board.post(
            agent=str(args["agent"]),
            text=str(args["text"]),
            channel=str(args.get("channel") or "main"),
            refs=args.get("refs"),
        )
        disp = mgr.get_dispatcher(board)
        if disp:
            disp.tick()
        return entry

    if name == "swarm_read":
        return board.read_for_member(
            member=str(args.get("member") or "coordinator"),
            since=args.get("since"),
            channel=args.get("channel"),
            limit=int(args.get("limit", 100)),
        )

    if name == "swarm_get":
        return {"posts": board.get_posts(args.get("seqs") or [])}

    if name == "swarm_wait":
        return board.mark_wait(
            member=str(args["member"]),
            since=args.get("since"),
            mentions_only=bool(args.get("mentions_only", True)),
        )

    if name == "swarm_kill":
        target = board.kill_member(
            name=str(args["name"]),
            actor=str(args.get("actor") or "coordinator"),
            reason=str(args.get("reason") or ""),
        )
        if args.get("cleanup_worktree", True) and target.get("workspace_mode") == "worktree":
            meta = board.read_swarm()
            remove_member_worktree(
                Path(meta["workspace"]),
                target.get("worktree_path"),
                target.get("worktree_branch"),
            )
        return {"killed": target["name"], "status": target["status"]}

    if name == "swarm_channel":
        return board.channel_op(
            actor=str(args.get("actor") or "coordinator"),
            action=str(args["action"]),
            channel=str(args["channel"]),
            members_list=args.get("members"),
        )

    if name == "swarm_plan":
        return board.update_plan(args)

    if name == "swarm_status":
        view = build_view(board, include_catalog=False)
        if args.get("format") == "json":
            return view
        return {"summary": format_cli_summary(view), "ui_url": view["swarm"].get("ui_url"), "latest_seq": view["latest_seq"]}

    raise BoardError(f"unknown tool: {name}")


def _send_message(obj: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def process_rpc_request(mgr: SwarmRuntimeManager, req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        try:
            res = handle_tool_call(mgr, tool_name, arguments)
            text = json.dumps(res, indent=2, ensure_ascii=False) if not isinstance(res, str) else res
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "structuredContent": res if isinstance(res, dict) else {"value": res},
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }

    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    mgr = SwarmRuntimeManager()
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                _send_message({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
                continue
            resp = process_rpc_request(mgr, req)
            if resp is not None:
                _send_message(resp)
    finally:
        mgr.shutdown_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
