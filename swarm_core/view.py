"""Deterministic zero-token Swarm Overview/Board/Members/Graph projection."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional

from .board import SwarmBoard
from .models import discover_available_models


def build_view(board: SwarmBoard, *, include_catalog: bool = False) -> Dict[str, Any]:
    """Build an Antigravity-compatible deterministic snapshot from disk state (0 model tokens)."""
    meta = board.read_swarm()
    roster = board.read_members()
    plan = board.read_plan()
    all_entries = board.read_entries(since=0, include_control=True)
    posts = [e for e in all_entries if e.get("type") == "post"]
    channels = board.active_channels_at()

    latest_seq = int(all_entries[-1]["seq"]) if all_entries else 0
    post_count = len(posts)

    # Member summary grouped by state
    members_list: List[Dict[str, Any]] = []
    counts = {"working": 0, "waiting": 0, "paused_quota": 0, "killed": 0}
    for name, m in roster.items():
        status = "killed" if m.get("killed") else str(m.get("status") or "waiting")
        if status in counts:
            counts[status] += 1
        members_list.append(
            {
                "name": name,
                "role": m.get("role", "worker"),
                "group": m.get("group"),
                "status": status,
                "killed": bool(m.get("killed")),
                "difficulty": m.get("difficulty"),
                "reject_count": int(m.get("reject_count", 0)),
                "escalation_history": m.get("escalation_history", []),
                "desired_model": m.get("desired_model"),
                "applied_model": m.get("applied_model"),
                "desired_effort": m.get("desired_effort"),
                "applied_effort": m.get("applied_effort"),
                "fallback_chain": m.get("fallback_chain", []),
                "model_history": m.get("model_history", []),
                "workspace_mode": m.get("workspace_mode", "inherit"),
                "worktree_path": m.get("worktree_path"),
                "worktree_branch": m.get("worktree_branch"),
                "tool_profile": m.get("tool_profile", "full"),
                "channels": m.get("channels_cache", ["main"]),
                "brief_seq": m.get("brief_seq", 0),
                "last_read_seq": m.get("last_read_seq", 0),
                "wait_since": m.get("wait_since", 0),
                "last_nudged_seq": m.get("last_nudged_seq", 0),
                "last_park_blocked_seq": m.get("last_park_blocked_seq", 0),
                "last_post_seq": m.get("last_post_seq", 0),
                "current_tool": m.get("current_tool"),
                "last_activity": m.get("last_activity"),
                "last_error": m.get("last_error"),
                "fork_from": m.get("fork_from"),
                "parent_member": m.get("parent_member"),
            }
        )

    # Mention topology graph (weighted directed edges: sender -> mentioned)
    edge_weights: Dict[tuple[str, str], Dict[str, Any]] = {}
    for p in posts:
        src = str(p.get("agent") or "")
        for dst in p.get("mentions") or []:
            key = (src, str(dst))
            if key not in edge_weights:
                edge_weights[key] = {"from": src, "to": str(dst), "count": 0, "seqs": []}
            edge_weights[key]["count"] += 1
            edge_weights[key]["seqs"].append(int(p["seq"]))

    graph_nodes = [
        {
            "id": m["name"],
            "role": m["role"],
            "status": m["status"],
            "model": m["desired_model"],
            "group": m["group"],
        }
        for m in members_list
    ]
    graph_edges = sorted(edge_weights.values(), key=lambda e: (-e["count"], e["from"], e["to"]))

    # Screenshot progress reel (extracted deterministically from `Screenshot: path | caption`)
    reel_frames: List[Dict[str, Any]] = []
    for p in posts:
        for sc in p.get("screenshots") or []:
            reel_frames.append(
                {
                    "seq": p["seq"],
                    "agent": p["agent"],
                    "time": p.get("time"),
                    "path": sc["path"],
                    "caption": sc.get("caption", ""),
                }
            )

    # Objective/task progress stitched from plan.json + board posts
    posts_by_agent: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for p in posts:
        posts_by_agent[str(p.get("agent") or "")].append(p)

    member_progress: List[Dict[str, Any]] = []
    tasks_map = plan.get("tasks") or {}
    for m in members_list:
        agent_posts = posts_by_agent.get(m["name"], [])
        latest_post = agent_posts[-1] if agent_posts else None
        member_progress.append(
            {
                "name": m["name"],
                "role": m["role"],
                "difficulty": m.get("difficulty"),
                "status": m["status"],
                "model": m["desired_model"],
                "effort": m["desired_effort"],
                "task": tasks_map.get(m["name"], ""),
                "current_tool": m["current_tool"],
                "post_count": len(agent_posts),
                "latest_post_seq": latest_post["seq"] if latest_post else 0,
                "latest_excerpt": (latest_post["text"][:140] if latest_post else ""),
            }
        )

    view: Dict[str, Any] = {
        "swarm": meta,
        "latest_seq": latest_seq,
        "post_count": post_count,
        "counts": counts,
        "plan": plan,
        "channels": channels,
        "members": members_list,
        "overview": {
            "objectives": plan.get("objectives", []),
            "threads": plan.get("threads", []),
            "member_progress": member_progress,
            "reel": {"frames": reel_frames},
        },
        "posts": posts,
        "graph": {
            "nodes": graph_nodes,
            "edges": graph_edges,
        },
    }
    if include_catalog:
        view["catalog"] = discover_available_models(meta.get("workspace"))
    return view


def format_cli_summary(view: Dict[str, Any]) -> str:
    sw = view["swarm"]
    c = view["counts"]
    lines = [
        f"Swarm: {sw.get('title')} ({sw.get('swarm_id')})  [{sw.get('status')}]",
        f"Preset: {sw.get('preset')} | Auto-Fallback: {'on' if sw.get('auto_fallback') else 'off'} | Posts: {view['post_count']} (latest #{view['latest_seq']})",
        f"Members: {c['working']} working, {c['waiting']} waiting, {c['paused_quota']} paused_quota, {c['killed']} killed",
    ]
    if sw.get("ui_url"):
        lines.append(f"Live UI: {sw['ui_url']}")
    lines.append("")
    lines.append("Roster:")
    for m in view["members"]:
        model_info = m["desired_model"] or "-"
        if m["applied_model"] and m["applied_model"] != m["desired_model"]:
            model_info = f"{m['applied_model']} -> {m['desired_model']}"
        effort = f"[{m['desired_effort']}]" if m.get("desired_effort") else ""
        diff = f"({m['difficulty']}) " if m.get("difficulty") else ""
        tool = f" | {m['current_tool']}" if m.get("current_tool") else ""
        wt = f" | wt:{m['worktree_branch']}" if m.get("workspace_mode") == "worktree" else ""
        lines.append(
            f"  @{m['name']:<16} {m['role']:<11} {m['status']:<12} {diff}{model_info}{effort}  (read:#{m['last_read_seq']} post:#{m['last_post_seq']}){wt}{tool}"
        )
    if view["posts"]:
        lines.append("")
        lines.append("Recent posts:")
        for p in view["posts"][-8:]:
            ch = f"#{p.get('channel', 'main')}"
            excerpt = " ".join(str(p.get("text", "")).splitlines())[:110]
            lines.append(f"  #{p['seq']:<3} [{ch}] @{p['agent']}: {excerpt}")
    return "\n".join(lines)
