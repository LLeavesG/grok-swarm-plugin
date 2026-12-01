"""Antigravity-compatible blackboard store: board.jsonl, members.json, swarm.json, plan.json.

Implements:
- Append-only board.jsonl protected by fcntl.flock with dense monotonic seq.
- Event-sourced channels via `type: "control"` frames in board.jsonl (`channels_at` / `active_channels_at`).
- Mentions parsing (`@name`, `@group`, `@#channel`, `@all`), rejecting `@#main`.
- `#seq` reference parsing and `Screenshot: <path> | <caption>` extraction.
- Member roster with 4 cursors (`last_read_seq`, `wait_since`, `last_nudged_seq`, `last_park_blocked_seq`),
  `desired_model`/`applied_model`, `desired_effort`/`applied_effort`, fallback chains, and permanent kill lock.
- Atomic Stop Hook race-lock check (`check_park_race`).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from .models import (
    ModelSelection,
    load_models_config,
    max_difficulty_tier,
    next_difficulty_tier,
    normalize_difficulty,
    normalize_effort,
    resolve_max_turns,
    resolve_model_for_role,
)
from .paths import sanitize_slug, swarms_root, write_active_pointer

MENTION_RE = re.compile(r"(?<![a-zA-Z0-9_.-])@(#?[a-zA-Z0-9][a-zA-Z0-9_-]*)")
SEQ_REF_RE = re.compile(r"(?<![a-zA-Z0-9_/@])#(\d+)\b")
SCREENSHOT_RE = re.compile(r"^\s*Screenshot:\s*([^|\n]+?)(?:\s*\|\s*(.*))?$", re.IGNORECASE | re.MULTILINE)
VALID_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
VALID_CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
VALID_ROLES = ("coordinator", "worker", "verifier", "monitor")
VALID_WORKSPACE_MODES = ("inherit", "worktree")
VALID_TOOL_PROFILES = ("full", "readonly", "verifier")


class BoardError(RuntimeError):
    """Raised on invalid board or roster operations."""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def parse_mentions(text: str) -> Tuple[List[str], List[str], bool]:
    """Return (member_or_group_mentions, channel_mentions, has_all)."""
    members: List[str] = []
    channels: List[str] = []
    has_all = False
    for raw in MENTION_RE.findall(text or ""):
        token = raw.lower()
        if token == "all":
            has_all = True
        elif token.startswith("#"):
            ch = token[1:]
            if ch not in channels:
                channels.append(ch)
        else:
            if token not in members:
                members.append(token)
    return members, channels, has_all


def parse_refs(text: str) -> List[int]:
    seen: List[int] = []
    for m in SEQ_REF_RE.findall(text or ""):
        val = int(m)
        if val > 0 and val not in seen:
            seen.append(val)
    return seen


def parse_screenshots(text: str) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for path_part, caption_part in SCREENSHOT_RE.findall(text or ""):
        p = path_part.strip()
        if p:
            out.append({"path": p, "caption": (caption_part or "").strip()})
    return out


def is_done_marker(text: str) -> bool:
    return bool(re.search(r"(?:^|\s)\[done\](?:\s|$|:)", text or "", re.IGNORECASE))


def is_escalate_marker(text: str) -> bool:
    return bool(re.search(r"(?:^|\s)\[escalate\](?:\s|$|:)", text or "", re.IGNORECASE))


def is_reject_marker(text: str) -> bool:
    return bool(re.search(r"(?:^|\s)\[reject\](?:\s|$|:)", text or "", re.IGNORECASE))


class SwarmBoard:
    """Thread- and process-safe accessor for a single swarm directory."""

    def __init__(self, swarm_dir: str | Path) -> None:
        self.dir = Path(swarm_dir).expanduser().resolve()
        self.lock_path = self.dir / ".board.lock"
        self.swarm_path = self.dir / "swarm.json"
        self.board_path = self.dir / "board.jsonl"
        self.members_path = self.dir / "members.json"
        self.plan_path = self.dir / "plan.json"
        self.events_log_path = self.dir / "coordinator_events.log"

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    @classmethod
    def init_swarm(
        cls,
        *,
        workspace: str | Path,
        title: str,
        preset: Optional[str] = None,
        difficulty: Optional[str] = None,
        coordinator_model: Optional[str] = None,
        coordinator_effort: Optional[str] = None,
        coordinator_session_id: Optional[str] = None,
        auto_fallback: bool = True,
        auto_escalate: Optional[bool] = None,
        max_turns: Optional[int] = None,
        auto_continue_on_max_turns: Optional[int] = None,
        swarm_id: Optional[str] = None,
        available_models: Optional[List[str]] = None,
    ) -> "SwarmBoard":
        ws = Path(workspace).expanduser().resolve()
        sid = sanitize_slug(swarm_id or f"{title}-{int(time.time()) % 100000}", default="swarm")
        sdir = swarms_root(ws) / sid
        if (sdir / "swarm.json").exists():
            sid = f"{sid}-{uuid.uuid4().hex[:4]}"
            sdir = swarms_root(ws) / sid
        board = cls(sdir)

        cfg = load_models_config(ws)
        diff_cfg = cfg.get("difficulty_routing") or {}
        eff_auto_escalate = bool(diff_cfg.get("auto_escalate", True)) if auto_escalate is None else bool(auto_escalate)
        escalate_after_rejects = max(1, int(diff_cfg.get("escalate_after_rejects", 2)))
        eff_auto_continue = (
            max(0, int(cfg.get("auto_continue_on_max_turns", 2)))
            if auto_continue_on_max_turns is None
            else max(0, int(auto_continue_on_max_turns))
        )
        eff_max_turns = int(max_turns) if (max_turns is not None and int(max_turns) > 0) else None
        norm_diff = normalize_difficulty(difficulty)

        coord_sel = resolve_model_for_role(
            "coordinator",
            preset=preset,
            difficulty=norm_diff,
            explicit_model=coordinator_model,
            explicit_effort=coordinator_effort,
            workspace=ws,
            available_models=available_models,
        )
        now = utcnow_iso()
        with board.locked():
            swarm_meta = {
                "version": 1,
                "backend": "local",
                "swarm_id": sid,
                "title": title.strip() or sid,
                "workspace": str(ws),
                "created_at": now,
                "updated_at": now,
                "status": "active",
                "preset": preset or "balanced",
                "default_difficulty": norm_diff,
                "max_turns": eff_max_turns,
                "auto_continue_on_max_turns": eff_auto_continue,
                "auto_fallback": bool(auto_fallback),
                "auto_escalate": eff_auto_escalate,
                "escalate_after_rejects": escalate_after_rejects,
                "ui_url": None,
                "ui_port": None,
                "dispatcher_pid": None,
            }
            _atomic_write_json(board.swarm_path, swarm_meta)
            board.board_path.touch(exist_ok=True)
            board.events_log_path.touch(exist_ok=True)
            members = {
                "coordinator": {
                    "name": "coordinator",
                    "role": "coordinator",
                    "group": None,
                    "session_id": coordinator_session_id or "",
                    "parent_member": None,
                    "desired_state": "RUNNING",
                    "status": "working",
                    "killed": False,
                    "difficulty": norm_diff or "L2",
                    "reject_count": 0,
                    "escalation_history": [],
                    "desired_model": coord_sel.model,
                    "applied_model": coord_sel.model,
                    "desired_effort": coord_sel.effort,
                    "applied_effort": coord_sel.effort,
                    "fallback_chain": coord_sel.fallback,
                    "tried_models": [],
                    "model_history": [
                        {
                            "time": now,
                            "model": coord_sel.model,
                            "effort": coord_sel.effort,
                            "difficulty": norm_diff or "L2",
                            "reason": "init",
                        }
                    ],
                    "workspace_mode": "inherit",
                    "worktree_path": str(ws),
                    "worktree_branch": None,
                    "tool_profile": "full",
                    "wake_mode": "mentions",
                    "brief_seq": 0,
                    "channels_cache": ["main"],
                    "last_read_seq": 0,
                    "wait_since": 0,
                    "last_nudged_seq": 0,
                    "last_park_blocked_seq": 0,
                    "last_post_seq": 0,
                    "last_activity": now,
                    "current_tool": None,
                    "last_error": None,
                    "created_at": now,
                    "session_started": True,
                    "fork_from": None,
                }
            }
            _atomic_write_json(board.members_path, members)
            _atomic_write_json(
                board.plan_path,
                {
                    "title": swarm_meta["title"],
                    "updated_at": now,
                    "objectives": [],
                    "threads": [],
                    "tasks": {},
                },
            )
            write_active_pointer(ws, sid, sdir)
        return board

    # --- Low-level readers (caller may or may not hold lock) ---

    def read_swarm(self) -> Dict[str, Any]:
        data = _read_json(self.swarm_path, None)
        if not isinstance(data, dict):
            raise BoardError(f"swarm.json missing or corrupted in {self.dir}")
        return data

    def update_swarm(self, **updates: Any) -> Dict[str, Any]:
        with self.locked():
            meta = self.read_swarm()
            meta.update(updates)
            meta["updated_at"] = utcnow_iso()
            _atomic_write_json(self.swarm_path, meta)
            return meta

    def read_members(self) -> Dict[str, Dict[str, Any]]:
        data = _read_json(self.members_path, {})
        return data if isinstance(data, dict) else {}

    def read_plan(self) -> Dict[str, Any]:
        return _read_json(self.plan_path, {"title": "", "objectives": [], "threads": [], "tasks": {}})

    def update_plan(self, plan: Dict[str, Any]) -> Dict[str, Any]:
        with self.locked():
            current = self.read_plan()
            if "title" in plan:
                current["title"] = str(plan["title"])
            if "objectives" in plan and isinstance(plan["objectives"], list):
                current["objectives"] = plan["objectives"]
            if "threads" in plan and isinstance(plan["threads"], list):
                current["threads"] = plan["threads"]
            if "tasks" in plan and isinstance(plan["tasks"], dict):
                current["tasks"] = plan["tasks"]
            current["updated_at"] = utcnow_iso()
            _atomic_write_json(self.plan_path, current)
            return current

    def read_entries(self, *, since: int = 0, include_control: bool = False) -> List[Dict[str, Any]]:
        if not self.board_path.exists():
            return []
        out: List[Dict[str, Any]] = []
        with open(self.board_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                seq = int(entry.get("seq", 0))
                if seq <= since:
                    continue
                if not include_control and entry.get("type") == "control":
                    continue
                out.append(entry)
        return out

    def latest_seq(self) -> int:
        entries = self.read_entries(since=0, include_control=True)
        return int(entries[-1]["seq"]) if entries else 0

    def _append_entry_unlocked(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        entries = self.read_entries(since=0, include_control=True)
        next_seq = (int(entries[-1]["seq"]) + 1) if entries else 1
        entry["seq"] = next_seq
        entry.setdefault("time", utcnow_iso())
        with open(self.board_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return entry

    def emit_coordinator_event(self, line: str) -> None:
        cleaned = " ".join((line or "").splitlines()).strip()
        if not cleaned:
            return
        with open(self.events_log_path, "a", encoding="utf-8") as fh:
            fh.write(f"[{utcnow_iso()}] {cleaned}\n")
            fh.flush()

    # --- Event-sourced channel replay (Antigravity channels.mjs contract) ---

    @staticmethod
    def replay_channels(entries: List[Dict[str, Any]], *, up_to_seq: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
        """Replay `control` frames in board.jsonl up to `up_to_seq`.

        Returns map: channel_name -> {"archived": bool, "members": set[str], "created_seq": int}.
        """
        state: Dict[str, Dict[str, Any]] = {
            "main": {"archived": False, "members": set(), "created_seq": 0}
        }
        for e in entries:
            seq = int(e.get("seq", 0))
            if up_to_seq is not None and seq > up_to_seq:
                break
            if e.get("type") != "control":
                continue
            action = e.get("action")
            ch = str(e.get("channel") or "").lower()
            if not ch:
                continue
            if action == "channel_create":
                if ch not in state:
                    state[ch] = {"archived": False, "members": set(), "created_seq": seq}
                for m in e.get("members") or []:
                    state[ch]["members"].add(str(m).lower())
            elif action == "channel_subscribe":
                state.setdefault(ch, {"archived": False, "members": set(), "created_seq": seq})
                for m in e.get("members") or []:
                    state[ch]["members"].add(str(m).lower())
            elif action == "channel_unsubscribe":
                if ch in state:
                    for m in e.get("members") or []:
                        state[ch]["members"].discard(str(m).lower())
            elif action == "channel_archive":
                if ch in state and ch != "main":
                    state[ch]["archived"] = True
        return state

    def channels_at(self, member_name: str, seq: Optional[int] = None) -> Set[str]:
        entries = self.read_entries(since=0, include_control=True)
        ch_state = self.replay_channels(entries, up_to_seq=seq)
        m = member_name.lower()
        visible = {"main"}
        for ch, info in ch_state.items():
            if m in info["members"]:
                visible.add(ch)
        return visible

    def active_channels_at(self, seq: Optional[int] = None) -> List[Dict[str, Any]]:
        entries = self.read_entries(since=0, include_control=True)
        ch_state = self.replay_channels(entries, up_to_seq=seq)
        return [
            {"channel": ch, "archived": info["archived"], "members": sorted(info["members"]), "created_seq": info["created_seq"]}
            for ch, info in sorted(ch_state.items())
        ]

    def _sync_member_channel_caches_unlocked(self, members: Dict[str, Dict[str, Any]]) -> None:
        entries = self.read_entries(since=0, include_control=True)
        ch_state = self.replay_channels(entries)
        for name, m in members.items():
            subs = ["main"] + sorted(
                ch for ch, info in ch_state.items() if ch != "main" and not info["archived"] and name in info["members"]
            )
            m["channels_cache"] = subs

    # --- Channel control operations ---

    def channel_op(
        self,
        *,
        actor: str,
        action: str,
        channel: str,
        members_list: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        ch = channel.strip().lstrip("#").lower()
        if not VALID_CHANNEL_RE.match(ch):
            raise BoardError(f"invalid channel name: {channel!r}")
        if action not in ("channel_create", "channel_subscribe", "channel_unsubscribe", "channel_archive"):
            raise BoardError(f"unsupported channel action: {action!r}")
        if ch == "main" and action in ("channel_create", "channel_archive", "channel_unsubscribe"):
            raise BoardError("cannot create, unsubscribe from, or archive #main")
        with self.locked():
            roster = self.read_members()
            actor_key = actor.lower()
            if actor_key not in roster or roster[actor_key].get("killed"):
                raise BoardError(f"unknown or killed actor: {actor}")
            clean_members = [m.lower() for m in (members_list or []) if m.lower() in roster]
            if action == "channel_create" and actor_key not in clean_members:
                clean_members.append(actor_key)
            entry = self._append_entry_unlocked(
                {
                    "type": "control",
                    "action": action,
                    "agent": actor_key,
                    "channel": ch,
                    "members": clean_members,
                }
            )
            self._sync_member_channel_caches_unlocked(roster)
            _atomic_write_json(self.members_path, roster)
            return entry

    # --- Member management ---

    def add_member(
        self,
        *,
        name: str,
        brief: str,
        role: str = "worker",
        group: Optional[str] = None,
        parent_member: str = "coordinator",
        difficulty: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        workspace_mode: str = "inherit",
        cwd: Optional[str | Path] = None,
        worktree_path: Optional[str] = None,
        worktree_branch: Optional[str] = None,
        max_turns: Optional[int] = None,
        tool_profile: Optional[str] = None,
        channels: Optional[List[str]] = None,
        fork_from: Optional[str] = None,
        available_models: Optional[List[str]] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Add a named member and post its public brief to the board.

        Returns (member_record, brief_post_entry).
        """
        key = name.strip().lower()
        if not VALID_NAME_RE.match(key):
            raise BoardError(f"invalid member name {name!r}; use lowercase letters, digits, hyphens, underscores")
        if key in ("all", "coordinator", "main"):
            raise BoardError(f"reserved member name: {key!r}")
        if role not in VALID_ROLES or role == "coordinator":
            raise BoardError(f"invalid worker role: {role!r}")
        if workspace_mode not in VALID_WORKSPACE_MODES:
            raise BoardError(f"invalid workspace_mode: {workspace_mode!r}")

        resolved_profile = tool_profile or ("verifier" if role == "verifier" else ("readonly" if role == "monitor" else "full"))
        if resolved_profile not in VALID_TOOL_PROFILES:
            raise BoardError(f"invalid tool_profile: {resolved_profile!r}")

        norm_diff = normalize_difficulty(difficulty)

        with self.locked():
            meta = self.read_swarm()
            roster = self.read_members()
            if key in roster:
                if roster[key].get("killed"):
                    raise BoardError(f"member {key!r} was previously killed; killed names cannot be reused (pick a new name like {key}-2)")
                raise BoardError(f"member {key!r} already exists")

            parent_key = parent_member.lower()
            if parent_key not in roster or roster[parent_key].get("killed"):
                raise BoardError(f"unknown or killed parent_member: {parent_member!r}")

            fork_source_session: Optional[str] = None
            if fork_from:
                fk = fork_from.strip().lower()
                if fk not in roster:
                    raise BoardError(f"fork_from member {fork_from!r} not found")
                if not roster[fk].get("session_id"):
                    raise BoardError(f"fork_from member {fork_from!r} has no session_id yet")
                fork_source_session = roster[fk]["session_id"]

            # Effective difficulty:
            # - For verifier without explicit difficulty/model: inherit max difficulty among active workers
            #   (asymmetry rule: verifier should never be weaker than the authors it reviews)
            eff_diff = norm_diff
            if eff_diff is None and role == "verifier" and not model:
                worker_diffs = [
                    v.get("difficulty")
                    for v in roster.values()
                    if not v.get("killed") and v.get("role") == "worker" and v.get("difficulty")
                ]
                eff_diff = max_difficulty_tier(worker_diffs)
            if eff_diff is None:
                eff_diff = meta.get("default_difficulty")

            sel: ModelSelection = resolve_model_for_role(
                role,
                preset=meta.get("preset"),
                difficulty=eff_diff,
                explicit_model=model,
                explicit_effort=effort,
                workspace=meta.get("workspace"),
                available_models=available_models,
            )

            eff_max_turns = resolve_max_turns(
                difficulty=eff_diff,
                explicit_max_turns=max_turns,
                swarm_max_turns=meta.get("max_turns"),
                workspace=meta.get("workspace"),
            )
            resolved_cwd = worktree_path or (str(Path(cwd).expanduser().resolve()) if cwd else meta.get("workspace"))

            now = utcnow_iso()
            session_id = str(uuid.uuid4())
            member: Dict[str, Any] = {
                "name": key,
                "role": role,
                "group": group.strip().lower() if group else None,
                "session_id": session_id,
                "parent_member": parent_key,
                "desired_state": "RUNNING",
                "status": "waiting",
                "killed": False,
                "difficulty": eff_diff,
                "max_turns": eff_max_turns,
                "max_turns_continuations": 0,
                "reject_count": 0,
                "escalation_history": [],
                "desired_model": sel.model,
                "applied_model": None,
                "desired_effort": sel.effort,
                "applied_effort": None,
                "fallback_chain": sel.fallback,
                "tried_models": [],
                "model_history": [
                    {
                        "time": now,
                        "model": sel.model,
                        "effort": sel.effort,
                        "difficulty": eff_diff,
                        "reason": f"spawn ({sel.source})",
                    }
                ],
                "workspace_mode": workspace_mode,
                "worktree_path": resolved_cwd,
                "worktree_branch": worktree_branch,
                "tool_profile": resolved_profile,
                "wake_mode": "mentions",
                "brief_seq": 0,
                "channels_cache": ["main"],
                "last_read_seq": 0,
                "wait_since": 0,
                "last_nudged_seq": 0,
                "last_park_blocked_seq": 0,
                "last_post_seq": 0,
                "last_activity": now,
                "current_tool": None,
                "last_error": None,
                "created_at": now,
                "session_started": False,
                "fork_from": fork_from.lower() if fork_from else None,
                "fork_source_session_id": fork_source_session,
            }
            roster[key] = member
            _atomic_write_json(self.members_path, roster)

            # Subscribe to requested channels via event-sourced control frames
            for raw_ch in channels or []:
                ch = raw_ch.strip().lstrip("#").lower()
                if ch and ch != "main" and VALID_CHANNEL_RE.match(ch):
                    self._append_entry_unlocked(
                        {
                            "type": "control",
                            "action": "channel_subscribe",
                            "agent": parent_key,
                            "channel": ch,
                            "members": [key],
                        }
                    )

            # Post public brief mentioning @key (anti-context-bloat: member starts right before its own brief!)
            post_channel = "main"
            if channels:
                first_ch = channels[0].strip().lstrip("#").lower()
                if first_ch and VALID_CHANNEL_RE.match(first_ch):
                    post_channel = first_ch
            brief_text = brief.strip()
            if f"@{key}" not in brief_text.lower():
                brief_text = f"@{key} {brief_text}"

            # Skip opening noise before this member's brief
            pre_seq = self.latest_seq()
            post = self._append_post_unlocked(
                roster=roster,
                agent=parent_key,
                text=brief_text,
                channel=post_channel,
                kind="brief",
            )
            member["brief_seq"] = post["seq"]
            member["last_read_seq"] = pre_seq
            member["wait_since"] = pre_seq
            self._sync_member_channel_caches_unlocked(roster)
            _atomic_write_json(self.members_path, roster)
            return member, post

    def kill_member(self, *, name: str, actor: str = "coordinator", reason: str = "") -> Dict[str, Any]:
        key = name.strip().lower()
        actor_key = actor.strip().lower()
        with self.locked():
            roster = self.read_members()
            if key not in roster:
                raise BoardError(f"member {name!r} not found")
            if key == "coordinator":
                raise BoardError("cannot kill coordinator")
            target = roster[key]
            # Antigravity rule: workers can only kill helpers they spawned themselves
            if actor_key != "coordinator" and target.get("parent_member") != actor_key:
                raise BoardError(f"permission denied: {actor_key!r} may only kill members it spawned")
            target["killed"] = True
            target["desired_state"] = "KILLED"
            target["status"] = "killed"
            target["current_tool"] = None
            target["last_activity"] = utcnow_iso()
            _atomic_write_json(self.members_path, roster)
            if reason:
                self._append_post_unlocked(
                    roster=roster,
                    agent=actor_key if actor_key in roster else "coordinator",
                    text=f"[killed @{key}] {reason}",
                    channel="main",
                    kind="system",
                )
            return target

    # --- Multi-model hot switching ---

    def switch_model(
        self,
        *,
        target: str,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        preset: Optional[str] = None,
        difficulty: Optional[str] = None,
        reason: str = "manual",
        resume_paused: bool = True,
        available_models: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Hot-switch model/effort/difficulty for a member, @group, role:<role>, or @all (or switch preset)."""
        norm_diff = normalize_difficulty(difficulty)
        with self.locked():
            meta = self.read_swarm()
            roster = self.read_members()
            changed: List[Dict[str, Any]] = []

            if preset:
                meta["preset"] = preset
                meta["updated_at"] = utcnow_iso()
                _atomic_write_json(self.swarm_path, meta)

            targets = self._resolve_member_targets(roster, target)
            if not targets:
                raise BoardError(f"no active members match target {target!r}")

            now = utcnow_iso()
            for m_key in targets:
                m = roster[m_key]
                sel = resolve_model_for_role(
                    m["role"],
                    preset=preset or meta.get("preset"),
                    difficulty=norm_diff,
                    explicit_model=model,
                    explicit_effort=effort,
                    workspace=meta.get("workspace"),
                    available_models=available_models,
                )
                prev_model = m.get("desired_model")
                prev_effort = m.get("desired_effort")
                prev_diff = m.get("difficulty")
                m["desired_model"] = sel.model
                if norm_diff is not None:
                    m["difficulty"] = norm_diff
                if effort is not None or preset is not None or norm_diff is not None:
                    m["desired_effort"] = sel.effort
                if (preset is not None or norm_diff is not None) and sel.fallback:
                    m["fallback_chain"] = sel.fallback
                m.setdefault("model_history", []).append(
                    {
                        "time": now,
                        "from_model": prev_model,
                        "model": m["desired_model"],
                        "effort": m["desired_effort"],
                        "from_difficulty": prev_diff,
                        "difficulty": m.get("difficulty"),
                        "reason": reason,
                    }
                )
                resumed = False
                if resume_paused and m.get("status") == "paused_quota":
                    m["status"] = "waiting"
                    m["last_error"] = None
                    resumed = True
                changed.append(
                    {
                        "member": m_key,
                        "from_difficulty": prev_diff,
                        "to_difficulty": m.get("difficulty"),
                        "from_model": prev_model,
                        "to_model": m["desired_model"],
                        "from_effort": prev_effort,
                        "to_effort": m["desired_effort"],
                        "status": m["status"],
                        "resumed_from_quota": resumed,
                        "effective": "next_turn" if m.get("status") == "working" else "immediate",
                    }
                )

            _atomic_write_json(self.members_path, roster)
            return {
                "preset": meta.get("preset"),
                "changed": changed,
            }

    def escalate_member(
        self,
        member: str,
        *,
        to_difficulty: Optional[str] = None,
        reason: str = "escalate",
        available_models: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Upgrade a member to the next difficulty tier (preserving session history).

        Returns change dict or None if already at maximum tier (L4).
        """
        key = member.strip().lower()
        with self.locked():
            meta = self.read_swarm()
            roster = self.read_members()
            m = roster.get(key)
            if not m or m.get("killed"):
                raise BoardError(f"member {member!r} not found or killed")
            cur_diff = m.get("difficulty") or "L2"
            new_diff = normalize_difficulty(to_difficulty) if to_difficulty else next_difficulty_tier(cur_diff)
            if not new_diff or new_diff == cur_diff:
                return None
            sel = resolve_model_for_role(
                m["role"],
                preset=meta.get("preset"),
                difficulty=new_diff,
                workspace=meta.get("workspace"),
                available_models=available_models,
            )
            now = utcnow_iso()
            prev_model = m.get("desired_model")
            prev_effort = m.get("desired_effort")
            m["difficulty"] = new_diff
            m["desired_model"] = sel.model
            m["desired_effort"] = sel.effort
            tier_turns = resolve_max_turns(difficulty=new_diff, workspace=meta.get("workspace"))
            m["max_turns"] = max(int(m.get("max_turns") or 0), tier_turns)
            if sel.fallback:
                m["fallback_chain"] = sel.fallback
            m["reject_count"] = 0
            m.setdefault("escalation_history", []).append(
                {
                    "time": now,
                    "from_difficulty": cur_diff,
                    "to_difficulty": new_diff,
                    "from_model": prev_model,
                    "to_model": sel.model,
                    "reason": reason,
                }
            )
            m.setdefault("model_history", []).append(
                {
                    "time": now,
                    "from_model": prev_model,
                    "model": sel.model,
                    "effort": sel.effort,
                    "from_difficulty": cur_diff,
                    "difficulty": new_diff,
                    "reason": f"escalate: {reason}",
                }
            )
            if m.get("status") == "paused_quota":
                m["status"] = "waiting"
                m["last_error"] = None
            _atomic_write_json(self.members_path, roster)
            return {
                "member": key,
                "from_difficulty": cur_diff,
                "to_difficulty": new_diff,
                "from_model": prev_model,
                "to_model": sel.model,
                "from_effort": prev_effort,
                "to_effort": sel.effort,
                "reason": reason,
            }

    def record_reject(self, member: str) -> int:
        key = member.strip().lower()
        with self.locked():
            roster = self.read_members()
            m = roster.get(key)
            if not m or m.get("killed"):
                return 0
            m["reject_count"] = int(m.get("reject_count", 0)) + 1
            _atomic_write_json(self.members_path, roster)
            return int(m["reject_count"])

    @staticmethod
    def _resolve_member_targets(roster: Dict[str, Dict[str, Any]], target: str) -> List[str]:
        t = target.strip().lower()
        active = {k: v for k, v in roster.items() if not v.get("killed")}
        if t in ("all", "@all", "*"):
            return [k for k in active if k != "coordinator"]
        if t.startswith("role:"):
            role = t.split(":", 1)[1].strip()
            return [k for k, v in active.items() if v.get("role") == role]
        cleaned = t.lstrip("@")
        if cleaned in active:
            return [cleaned]
        # Match group or prefix-N pool (e.g. "fix" -> fix-1, fix-2)
        grouped = [
            k
            for k, v in active.items()
            if v.get("group") == cleaned or k.startswith(cleaned + "-")
        ]
        return sorted(grouped)

    # --- Posting, reading, waiting, and Stop Hook race-lock ---

    def _resolve_mentioned_members_unlocked(
        self,
        roster: Dict[str, Dict[str, Any]],
        channel: str,
        raw_mentions: List[str],
        channel_mentions: List[str],
        has_all: bool,
        sender: str,
    ) -> List[str]:
        entries = self.read_entries(since=0, include_control=True)
        ch_state = self.replay_channels(entries)
        resolved: Set[str] = set()
        active = {k: v for k, v in roster.items() if not v.get("killed")}

        if has_all:
            for k in active:
                if k != sender:
                    resolved.add(k)

        for ch_m in channel_mentions:
            if ch_m == "main":
                raise BoardError("@#main is forbidden to prevent accidental @all broadcasts; use @all explicitly")
            info = ch_state.get(ch_m)
            if info and not info["archived"]:
                for k in info["members"]:
                    if k in active and k != sender:
                        resolved.add(k)

        for tok in raw_mentions:
            if tok in active:
                if tok != sender:
                    resolved.add(tok)
            else:
                for k, v in active.items():
                    if k != sender and (v.get("group") == tok or k.startswith(tok + "-")):
                        resolved.add(k)

        return sorted(resolved)

    def _append_post_unlocked(
        self,
        *,
        roster: Dict[str, Dict[str, Any]],
        agent: str,
        text: str,
        channel: str = "main",
        kind: str = "post",
        extra_refs: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        ch = (channel or "main").strip().lstrip("#").lower()
        if not VALID_CHANNEL_RE.match(ch):
            raise BoardError(f"invalid channel: {channel!r}")
        raw_mentions, ch_mentions, has_all = parse_mentions(text)
        targets = self._resolve_mentioned_members_unlocked(roster, ch, raw_mentions, ch_mentions, has_all, agent)
        refs = parse_refs(text)
        for r in extra_refs or []:
            if int(r) > 0 and int(r) not in refs:
                refs.append(int(r))
        screenshots = parse_screenshots(text)
        done = is_done_marker(text)
        escalate = is_escalate_marker(text)
        reject = is_reject_marker(text)

        entry = self._append_entry_unlocked(
            {
                "type": "post",
                "kind": kind,
                "agent": agent,
                "channel": ch,
                "text": text,
                "mentions": targets,
                "channel_mentions": ch_mentions,
                "has_all": has_all,
                "refs": refs,
                "screenshots": screenshots,
                "done": done,
                "escalate": escalate,
                "reject": reject,
            }
        )
        if agent in roster:
            roster[agent]["last_post_seq"] = entry["seq"]
            roster[agent]["last_activity"] = entry["time"]
        return entry

    def post(
        self,
        *,
        agent: str,
        text: str,
        channel: str = "main",
        refs: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        sender = agent.strip().lower()
        if not text or not text.strip():
            raise BoardError("post text cannot be empty")
        with self.locked():
            roster = self.read_members()
            if sender not in roster:
                raise BoardError(f"unknown agent {agent!r}")
            if roster[sender].get("killed"):
                raise BoardError(f"agent {agent!r} is killed and cannot post")
            entry = self._append_post_unlocked(
                roster=roster,
                agent=sender,
                text=text,
                channel=channel,
                kind="post",
                extra_refs=refs,
            )
            # If coordinator posts [done] without mentions, mark swarm completed
            if sender == "coordinator" and entry.get("done") and not entry.get("mentions"):
                meta = self.read_swarm()
                meta["status"] = "completed"
                meta["updated_at"] = entry["time"]
                _atomic_write_json(self.swarm_path, meta)
            _atomic_write_json(self.members_path, roster)
            return entry

    def read_for_member(
        self,
        *,
        member: str,
        since: Optional[int] = None,
        channel: Optional[str] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        key = member.strip().lower()
        with self.locked():
            roster = self.read_members()
            if key not in roster:
                raise BoardError(f"unknown member {member!r}")
            m = roster[key]
            start_seq = int(m["last_read_seq"]) if since is None else int(since)
            all_entries = self.read_entries(since=0, include_control=True)
            latest = int(all_entries[-1]["seq"]) if all_entries else 0

            posts: List[Dict[str, Any]] = []
            for e in all_entries:
                if e.get("type") != "post":
                    continue
                seq = int(e["seq"])
                if seq <= start_seq:
                    continue
                e_ch = str(e.get("channel") or "main")
                if channel and e_ch != channel.strip().lstrip("#").lower():
                    continue
                # Event-sourced visibility check at post seq (coordinator & monitor see everything)
                if key not in ("coordinator", "monitor") and e_ch != "main":
                    vis = self.replay_channels(all_entries, up_to_seq=seq)
                    ch_info = vis.get(e_ch)
                    if not ch_info or key not in ch_info["members"]:
                        if key not in (e.get("mentions") or []):
                            continue
                posts.append(e)
            if limit > 0:
                posts = posts[-limit:]
            if latest > int(m.get("last_read_seq", 0)):
                m["last_read_seq"] = latest
            _atomic_write_json(self.members_path, roster)
            return {
                "member": key,
                "since": start_seq,
                "latest_seq": latest,
                "posts": posts,
            }

    def get_posts(self, seqs: Iterable[int]) -> List[Dict[str, Any]]:
        wanted = {int(s) for s in seqs}
        out: List[Dict[str, Any]] = []
        for e in self.read_entries(since=0, include_control=False):
            if int(e.get("seq", 0)) in wanted:
                out.append(e)
        return out

    def mark_wait(
        self,
        *,
        member: str,
        since: Optional[int] = None,
        mentions_only: bool = True,
    ) -> Dict[str, Any]:
        """Antigravity `swarm_wait`: record wait_since and return DONE (or pending posts if already ahead)."""
        key = member.strip().lower()
        with self.locked():
            roster = self.read_members()
            if key not in roster:
                raise BoardError(f"unknown member {member!r}")
            m = roster[key]
            cursor = int(m["last_read_seq"]) if since is None else int(since)
            wake_mode = "mentions" if mentions_only else "anything"
            m["wait_since"] = cursor
            m["wake_mode"] = wake_mode
            # Check immediately if relevant messages already landed after `cursor`
            pending = self._pending_wake_posts_unlocked(key, m, cursor, wake_mode)
            if pending:
                latest = int(pending[-1]["seq"])
                m["last_nudged_seq"] = max(int(m.get("last_nudged_seq", 0)), latest)
                _atomic_write_json(self.members_path, roster)
                return {
                    "result": "NEW_MESSAGES",
                    "latest_seq": latest,
                    "pending_seqs": [p["seq"] for p in pending],
                    "message": f"[board] new messages arrived up to #{latest}; call swarm_read before waiting again",
                }
            m["status"] = "waiting"
            m["current_tool"] = None
            m["last_activity"] = utcnow_iso()
            _atomic_write_json(self.members_path, roster)
            return {
                "result": "DONE",
                "wait_since": cursor,
                "wake_mode": wake_mode,
                "message": "DONE — end your turn now to sleep at 0 token cost until woken.",
            }

    def _pending_wake_posts_unlocked(
        self,
        member_key: str,
        member_obj: Dict[str, Any],
        since_seq: int,
        wake_mode: str,
    ) -> List[Dict[str, Any]]:
        all_entries = self.read_entries(since=0, include_control=True)
        pending: List[Dict[str, Any]] = []
        for e in all_entries:
            if e.get("type") != "post":
                continue
            seq = int(e.get("seq", 0))
            if seq <= since_seq:
                continue
            if e.get("agent") == member_key:
                continue
            mentions = e.get("mentions") or []
            if wake_mode == "mentions":
                if member_key in mentions:
                    pending.append(e)
            else:
                e_ch = str(e.get("channel") or "main")
                if member_key in ("coordinator", "monitor") or e_ch == "main":
                    pending.append(e)
                else:
                    vis = self.replay_channels(all_entries, up_to_seq=seq)
                    ch_info = vis.get(e_ch)
                    if (ch_info and member_key in ch_info["members"]) or member_key in mentions:
                        pending.append(e)
        return pending

    def check_park_race(self, member: str) -> Optional[Dict[str, Any]]:
        """Atomic Stop Hook race-lock check.

        Returns block payload if a wake-eligible post landed after `wait_since` (or `last_read_seq`),
        updating `last_park_blocked_seq`; returns None if safe to end turn and sleep.
        """
        key = member.strip().lower()
        with self.locked():
            roster = self.read_members()
            m = roster.get(key)
            if not m or m.get("killed"):
                return None
            cursor = max(int(m.get("wait_since", 0)), int(m.get("last_read_seq", 0)))
            wake_mode = str(m.get("wake_mode") or "mentions")
            pending = self._pending_wake_posts_unlocked(key, m, cursor, wake_mode)
            if not pending:
                if m.get("status") == "working":
                    m["status"] = "waiting"
                    m["current_tool"] = None
                    m["last_activity"] = utcnow_iso()
                    _atomic_write_json(self.members_path, roster)
                return None
            latest = int(pending[-1]["seq"])
            # Prevent infinite re-block if Stop hook already blocked for this exact seq
            if int(m.get("last_park_blocked_seq", 0)) >= latest:
                return None
            m["last_park_blocked_seq"] = latest
            m["last_nudged_seq"] = max(int(m.get("last_nudged_seq", 0)), latest)
            _atomic_write_json(self.members_path, roster)
            seqs_str = ", ".join(f"#{p['seq']}" for p in pending[:5])
            return {
                "latest_seq": latest,
                "pending_seqs": [p["seq"] for p in pending],
                "reason": f"[board] new messages arrived ({seqs_str}); call swarm_read before waiting again",
            }

    def update_member_runtime(self, member: str, **fields: Any) -> Optional[Dict[str, Any]]:
        key = member.strip().lower()
        with self.locked():
            roster = self.read_members()
            if key not in roster:
                return None
            # Protect terminal killed state from late worker/hook writes
            if roster[key].get("killed"):
                fields = {k: v for k, v in fields.items() if k not in ("status", "current_tool", "desired_state")}
                roster[key].update(fields)
                roster[key]["status"] = "killed"
                roster[key]["current_tool"] = None
            else:
                roster[key].update(fields)
            roster[key]["last_activity"] = utcnow_iso()
            _atomic_write_json(self.members_path, roster)
            return roster[key]

    def find_member_by_session_id(self, session_id: str) -> Optional[str]:
        if not session_id:
            return None
        roster = self.read_members()
        for k, v in roster.items():
            if v.get("session_id") == session_id:
                return k
        return None
