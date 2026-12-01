"""Event-driven Swarm Dispatcher for Grok Build.

Watches `board.jsonl`, routes `@name` / `@group` / `@#channel` / `@all` wakeups,
manages git worktrees, drives headless `grok -p` worker turns with:
- strict single-flight per-member serialization (no concurrent session lock conflicts)
- warm `-r <session_id>` resume & hot `-m <model> --effort <effort>` model switching
- `--fork-session` context cloning when `fork_from` is specified
- real-time `streaming-json` tool-activity tracking
- automatic quota fallback (`paused_quota` -> next model in `fallback_chain`)
- built-in 3-minute deterministic stall detector (Antigravity `@monitor` contract)
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .board import BoardError, SwarmBoard, utcnow_iso
from .models import discover_available_models, pick_next_fallback

RATE_LIMIT_HINTS = (
    "rate_limit",
    "rate limit",
    "429",
    "quota",
    "capacity",
    "too many requests",
    "usage limit",
)


@dataclass
class TurnOutcome:
    ok: bool
    returncode: int
    text: str = ""
    error: str = ""
    rate_limited: bool = False
    session_id: Optional[str] = None
    model_used: Optional[str] = None
    session_created: bool = False
    max_turns_reached: bool = False


RunnerFn = Callable[[List[str], Dict[str, str], Path, Callable[[str], None]], TurnOutcome]


def create_member_worktree(workspace: Path, swarm_dir: Path, swarm_id: str, member_name: str, base_ref: str = "HEAD") -> Tuple[Path, str]:
    """Create an isolated git worktree for a swarm member."""
    wt_root = swarm_dir / "worktrees" / member_name
    branch = f"swarm/{swarm_id}/{member_name}"
    wt_root.parent.mkdir(parents=True, exist_ok=True)
    if wt_root.exists():
        return wt_root, branch
    proc = subprocess.run(
        ["git", "-C", str(workspace), "worktree", "add", "-b", branch, str(wt_root), base_ref],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        # Fallback to detached worktree if branch already exists
        proc2 = subprocess.run(
            ["git", "-C", str(workspace), "worktree", "add", "--detach", str(wt_root), base_ref],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc2.returncode != 0:
            raise BoardError(f"failed to create worktree for {member_name}: {proc.stderr.strip() or proc2.stderr.strip()}")
        branch = "HEAD(detached)"
    return wt_root, branch


def remove_member_worktree(workspace: Path, worktree_path: Optional[str], branch: Optional[str] = None) -> None:
    if not worktree_path:
        return
    wt = Path(worktree_path)
    if wt.resolve() == workspace.resolve():
        return
    if wt.exists():
        subprocess.run(
            ["git", "-C", str(workspace), "worktree", "remove", "--force", str(wt)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
    if branch and branch.startswith("swarm/"):
        subprocess.run(
            ["git", "-C", str(workspace), "branch", "-D", branch],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )


def build_worker_prompt(
    board: SwarmBoard,
    member: Dict[str, Any],
    trigger_posts: List[Dict[str, Any]],
    *,
    first_turn: bool,
    continuation_round: int = 0,
) -> str:
    name = member["name"]
    role = member["role"]
    sw = board.read_swarm()
    seq_lines = []
    for p in trigger_posts:
        ch = p.get("channel", "main")
        seq_lines.append(f"#{p['seq']} [#{ch}] @{p['agent']}: {p['text']}")
    posts_blob = "\n\n".join(seq_lines) if seq_lines else "(Call swarm_read to inspect the latest board posts.)"

    if continuation_round > 0 and not first_turn:
        return (
            f"[Auto-Continue #{continuation_round} for @{name}] Your previous turn hit `--max-turns` while working; "
            "your full session history is preserved via `-r`.\n"
            "Do NOT re-read files you already inspected unless needed. Move directly to finishing your remaining "
            "implementation, verification/tests, and commit, then post your summary via "
            f"`swarm_post(agent=\"{name}\", ...)` and call `swarm_wait(member=\"{name}\", since=<last_read_seq>)`."
        )

    if first_turn:
        profile_rule = (
            "You are READ-ONLY / VERIFIER: never edit source files; review diffs, run tests, and report findings on the board. "
            "When bouncing a defect back to an author, include `[reject]` in your post so auto-escalation can track repeated bounces."
            if member.get("tool_profile") in ("readonly", "verifier")
            else "Respect your file/module ownership boundaries in the brief; do not touch files owned by other workers. "
            "If this task turns out harder than your current model tier can solve cleanly, post `[escalate]` explaining why to be upgraded in place."
        )
        diff_label = member.get("difficulty") or "preset"
        return (
            f"You are @{name} (role: {role}, difficulty: {diff_label}) in Grok Swarm '{sw['title']}' (swarm_id: {sw['swarm_id']}).\n"
            f"Swarm dir: {board.dir}\n"
            f"Workspace: {member.get('worktree_path') or sw['workspace']} (mode: {member.get('workspace_mode')})\n"
            f"Model: {member.get('desired_model')} (effort: {member.get('desired_effort') or 'default'})\n\n"
            "## Swarm Protocol (MANDATORY)\n"
            f"1. Always pass `agent=\"{name}\"` (or `member=\"{name}\"`) when calling `swarm-board` MCP tools (`swarm_read`, `swarm_post`, `swarm_get`, `swarm_wait`).\n"
            "2. Coordinate ONLY on the shared board via `swarm_post`. Reference prior posts by `#seq` (`swarm_get`) instead of copy-pasting long reports.\n"
            "3. Every `@mention` wakes that member for a full model turn. Mention ONLY the exact peer(s) who need to act (e.g. `@verifier`, `@fixer-code`, `@coordinator`).\n"
            f"4. {profile_rule}\n"
            "5. When you finish your actionable work and have posted your result, call `swarm_wait(member=\""
            f"{name}\", since=<your_last_read_seq>)`. Once it returns `DONE`, end your turn immediately to sleep at 0 token cost.\n\n"
            "## Your Public Brief / Wake Message\n"
            f"{posts_blob}\n"
        )

    switch_note = ""
    if member.get("applied_model") and member.get("desired_model") and member.get("applied_model") != member.get("desired_model"):
        switch_note = (
            f"[Model Switch Notice] You were hot-switched/escalated from `{member['applied_model']}` to "
            f"`{member['desired_model']}` (tier: {member.get('difficulty') or 'custom'}, effort: {member.get('desired_effort') or 'default'}). "
            "Your full session history and tool outputs are preserved; review prior findings and continue seamlessly.\n\n"
        )

    return (
        f"{switch_note}[Swarm Wakeup for @{name}] New board posts require your attention:\n\n"
        f"{posts_blob}\n\n"
        f"Call `swarm_read(member=\"{name}\")` if you need full context or `swarm_get` for referenced `#seq` posts. "
        f"Post your update with `swarm_post(agent=\"{name}\", ...)` and call `swarm_wait(member=\"{name}\", since=<last_read_seq>)` before ending your turn."
    )


def build_grok_command(
    *,
    grok_bin: str,
    member: Dict[str, Any],
    prompt: str,
    cwd: Path,
    max_turns: Optional[int] = None,
) -> List[str]:
    eff_max_turns = int(max_turns or member.get("max_turns") or 120)
    cmd: List[str] = [grok_bin, "-p", prompt]
    session_started = bool(member.get("session_started"))
    session_id = str(member["session_id"])
    fork_source = member.get("fork_source_session_id")

    if session_started:
        cmd.extend(["-r", session_id])
    elif fork_source:
        cmd.extend(["-r", str(fork_source), "--fork-session", "-s", session_id])
    else:
        cmd.extend(["-s", session_id])

    if member.get("desired_model"):
        cmd.extend(["-m", str(member["desired_model"])])
    if member.get("desired_effort"):
        cmd.extend(["--effort", str(member["desired_effort"])])

    cmd.extend(
        [
            "--cwd",
            str(cwd),
            "--output-format",
            "streaming-json",
            "--always-approve",
            "--no-subagents",
            "--max-turns",
            str(eff_max_turns),
        ]
    )

    if member.get("tool_profile") in ("readonly", "verifier"):
        cmd.extend(["--disallowed-tools", "StrReplace,write"])

    return cmd


def default_grok_runner(
    cmd: List[str],
    env: Dict[str, str],
    cwd: Path,
    on_activity: Callable[[str], None],
) -> TurnOutcome:
    """Execute `grok -p --output-format streaming-json` and parse live activity + errors."""
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        return TurnOutcome(ok=False, returncode=127, error=str(exc))

    text_chunks: List[str] = []
    err_msg = ""
    session_id: Optional[str] = None
    rate_limited = False
    saw_activity = False
    max_turns_reached = False

    assert proc.stdout is not None
    for raw_line in proc.stdout:
        line = raw_line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = ev.get("type")
        if etype == "text":
            saw_activity = True
            text_chunks.append(str(ev.get("data", "")))
        elif etype == "tool_call":
            saw_activity = True
            tname = ev.get("toolName") or ev.get("title") or "tool"
            raw_in = ev.get("rawInput") or {}
            hint = ""
            if isinstance(raw_in, dict):
                for k in ("path", "file_path", "command", "pattern", "channel", "agent"):
                    if k in raw_in and raw_in[k]:
                        hint = f" {str(raw_in[k])[:60]}"
                        break
            on_activity(f"{tname}{hint}")
        elif etype in ("tool_call_update", "usage"):
            saw_activity = True
        elif etype == "thought":
            saw_activity = True
            on_activity("Thinking...")
        elif etype == "max_turns_reached":
            saw_activity = True
            max_turns_reached = True
        elif etype == "error":
            err_msg = str(ev.get("message") or "unknown error")
            low = err_msg.lower()
            if any(h in low for h in RATE_LIMIT_HINTS):
                rate_limited = True
            if "max turns" in low or "max_turns" in low:
                max_turns_reached = True
        elif etype == "end":
            saw_activity = True
            session_id = ev.get("sessionId") or session_id
            if ev.get("error"):
                err_msg = str(ev["error"])
            if str(ev.get("stopReason") or "").lower() in ("max_turns", "max_turn_requests"):
                max_turns_reached = True

    stderr_text = proc.stderr.read() if proc.stderr else ""
    rc = proc.wait()
    if stderr_text and not err_msg and rc != 0:
        err_msg = stderr_text.strip()[:500]
    combined_low = (err_msg + "\n" + stderr_text).lower()
    if any(h in combined_low for h in RATE_LIMIT_HINTS):
        rate_limited = True
    if "max turns" in combined_low or "max_turns" in combined_low:
        max_turns_reached = True
    session_created = saw_activity or bool(session_id) or max_turns_reached or ("already in use" in combined_low)

    return TurnOutcome(
        ok=(rc == 0 and not rate_limited and not max_turns_reached),
        returncode=rc,
        text="".join(text_chunks),
        error=err_msg,
        rate_limited=rate_limited,
        session_id=session_id,
        session_created=session_created,
        max_turns_reached=max_turns_reached,
    )


class SwarmDispatcher:
    """Background event-driven dispatcher for a single SwarmBoard."""

    def __init__(
        self,
        board: SwarmBoard,
        *,
        grok_bin: Optional[str] = None,
        max_parallel: int = 6,
        poll_interval_sec: float = 0.5,
        stall_interval_sec: float = 180.0,
        runner_fn: Optional[RunnerFn] = None,
    ) -> None:
        self.board = board
        self.grok_bin = grok_bin or os.environ.get("GROK_SWARM_GROK_BIN") or "grok"
        self.max_parallel = max(1, int(max_parallel))
        self.poll_interval_sec = poll_interval_sec
        self.stall_interval_sec = stall_interval_sec
        self.runner_fn: RunnerFn = runner_fn or default_grok_runner

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._executor = ThreadPoolExecutor(max_workers=self.max_parallel, thread_name_prefix="swarm-worker")
        self._lock = threading.Lock()
        self._in_flight: Dict[str, bool] = {}
        self._pending_wake: Dict[str, List[Dict[str, Any]]] = {}
        self._pending_rerun: set[str] = set()
        self._pending_continuation: Dict[str, int] = {}
        self._last_dispatched_seq = 0

        # Deterministic Stall Monitor state
        self._last_stall_check = time.monotonic()
        self._quiet_ticks = 0
        self._last_seen_seq_at_stall = 0
        self._stall_nudges: Dict[str, int] = {}
        self._monitor_hibernated = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.board.update_swarm(dispatcher_pid=os.getpid())
        self._thread = threading.Thread(target=self._loop, name=f"swarm-dispatcher-{self.board.dir.name}", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as exc:
                self.board.emit_coordinator_event(f"[dispatcher-error] {exc}")
            self._stop_event.wait(self.poll_interval_sec)

    def tick(self) -> None:
        """One deterministic poll cycle: dispatch new board posts + check stall monitor."""
        meta = self.board.read_swarm()
        if meta.get("status") == "completed":
            self._monitor_hibernated = True
            return

        new_posts = self.board.read_entries(since=self._last_dispatched_seq, include_control=False)
        if new_posts:
            self._last_dispatched_seq = int(new_posts[-1]["seq"])
            self._monitor_hibernated = False
            self._quiet_ticks = 0
            roster = self.board.read_members()
            for post in new_posts:
                self._route_post(post, roster)

        now = time.monotonic()
        if not self._monitor_hibernated and (now - self._last_stall_check) >= self.stall_interval_sec:
            self._last_stall_check = now
            self.check_stalls()

    def _route_post(self, post: Dict[str, Any], roster: Dict[str, Dict[str, Any]]) -> None:
        seq = int(post["seq"])
        sender = str(post.get("agent") or "")
        mentions = list(post.get("mentions") or [])
        meta = self.board.read_swarm()
        auto_escalate = bool(meta.get("auto_escalate", True))
        escalate_after = max(1, int(meta.get("escalate_after_rejects", 2)))

        # Auto-escalation Trigger A: worker explicitly requests `[escalate]`
        if auto_escalate and post.get("escalate") and sender and sender != "coordinator":
            sender_rec = roster.get(sender)
            if sender_rec and not sender_rec.get("killed"):
                catalog = discover_available_models(meta.get("workspace"))
                esc = self.board.escalate_member(
                    sender,
                    reason=f"worker requested [escalate] in #{seq}",
                    available_models=catalog.get("all_models") or None,
                )
                if esc:
                    self.board.emit_coordinator_event(
                        f"AUTO_ESCALATE @{sender}: {esc['from_difficulty']}->{esc['to_difficulty']} "
                        f"({esc['from_model']} -> {esc['to_model']}) via [escalate] #{seq}"
                    )
                    self.enqueue_member(sender, [post])

        # Auto-escalation Trigger B: verifier posts `[reject]` mentioning an author >= escalate_after times
        sender_role = (roster.get(sender) or {}).get("role")
        if auto_escalate and post.get("reject") and sender_role == "verifier":
            catalog = discover_available_models(meta.get("workspace"))
            for target in mentions:
                t_rec = roster.get(target)
                if not t_rec or t_rec.get("killed") or t_rec.get("role") != "worker":
                    continue
                cnt = self.board.record_reject(target)
                if cnt >= escalate_after:
                    esc = self.board.escalate_member(
                        target,
                        reason=f"verifier [reject] x{cnt} (latest #{seq})",
                        available_models=catalog.get("all_models") or None,
                    )
                    if esc:
                        self.board.emit_coordinator_event(
                            f"AUTO_ESCALATE @{target}: {esc['from_difficulty']}->{esc['to_difficulty']} "
                            f"({esc['from_model']} -> {esc['to_model']}) after {cnt} verifier rejects"
                        )

        # Wake Coordinator via native Grok `monitor` event log when mentioned or @all
        if "coordinator" in mentions or (post.get("has_all") and sender != "coordinator"):
            excerpt = " ".join(str(post.get("text", "")).splitlines())[:160]
            self.board.emit_coordinator_event(f"WAKE @coordinator post #{seq} from @{sender}: {excerpt}")

        # Re-read roster in case escalation updated fields
        roster_now = self.board.read_members()
        # Route to non-coordinator members
        for name, m in roster_now.items():
            if name == "coordinator" or name == sender or m.get("killed"):
                continue
            if m.get("status") == "paused_quota":
                continue
            wake_mode = m.get("wake_mode", "mentions")
            should_wake = (name in mentions) or (wake_mode == "anything")
            if should_wake:
                self.enqueue_member(name, [post])

    def enqueue_member(self, member_name: str, trigger_posts: Optional[List[Dict[str, Any]]] = None) -> None:
        """Single-flight scheduling: queue wakeups if member is already running, else launch."""
        key = member_name.strip().lower()
        with self._lock:
            q = self._pending_wake.setdefault(key, [])
            if trigger_posts:
                seen = {p["seq"] for p in q}
                for p in trigger_posts:
                    if p["seq"] not in seen:
                        q.append(p)
                        seen.add(p["seq"])
            if self._in_flight.get(key):
                self._pending_rerun.add(key)
                return
            self._in_flight[key] = True
            self._pending_rerun.discard(key)
            batch = list(self._pending_wake.pop(key, []))
        self._executor.submit(self._run_member_turn, key, batch)

    def _run_member_turn(self, member_name: str, trigger_posts: List[Dict[str, Any]]) -> None:
        try:
            roster = self.board.read_members()
            m = roster.get(member_name)
            if not m or m.get("killed"):
                return
            meta = self.board.read_swarm()
            cwd = Path(m.get("worktree_path") or meta["workspace"])
            first_turn = not bool(m.get("session_started"))
            with self._lock:
                cont_round = self._pending_continuation.pop(member_name, 0)
            prompt = build_worker_prompt(
                self.board,
                m,
                trigger_posts,
                first_turn=first_turn,
                continuation_round=cont_round,
            )
            cmd = build_grok_command(
                grok_bin=self.grok_bin,
                member=m,
                prompt=prompt,
                cwd=cwd,
            )

            desired_model = m.get("desired_model")
            desired_effort = m.get("desired_effort")
            self.board.update_member_runtime(
                member_name,
                status="working",
                current_tool=f"Running ({desired_model})",
                last_error=None,
            )

            env = dict(os.environ)
            env["GROK_SWARM_DIR"] = str(self.board.dir)
            env["GROK_SWARM_MEMBER"] = member_name
            env["GROK_SWARM_ROLE"] = str(m.get("role", "worker"))

            def on_activity(desc: str) -> None:
                self.board.update_member_runtime(member_name, current_tool=desc)

            outcome = self.runner_fn(cmd, env, cwd, on_activity)

            # Self-heal: if `-s <uuid>` collided with an already-persisted session, flip to `-r <uuid>` and retry once
            if (
                not outcome.ok
                and first_turn
                and "already in use" in (outcome.error or "").lower()
            ):
                m["session_started"] = True
                first_turn = False
                self.board.update_member_runtime(member_name, session_started=True)
                prompt = build_worker_prompt(self.board, m, trigger_posts, first_turn=False, continuation_round=cont_round)
                cmd_heal = build_grok_command(grok_bin=self.grok_bin, member=m, prompt=prompt, cwd=cwd)
                outcome = self.runner_fn(cmd_heal, env, cwd, on_activity)

            # Safe effort downgrade: if a model rejects `xhigh` or `max`, retry cleanly with `high`
            if (
                not outcome.ok
                and not outcome.rate_limited
                and desired_effort in ("xhigh", "max")
                and any(k in (outcome.error or "").lower() for k in ("effort", "reasoning_effort", "xhigh", "unsupported"))
            ):
                desired_effort = "high"
                if outcome.session_created or outcome.max_turns_reached:
                    m["session_started"] = True
                self.board.update_member_runtime(member_name, desired_effort="high", session_started=bool(m.get("session_started")))
                m["desired_effort"] = "high"
                cmd_retry = build_grok_command(grok_bin=self.grok_bin, member=m, prompt=prompt, cwd=cwd)
                outcome = self.runner_fn(cmd_retry, env, cwd, on_activity)

            is_max_turns = bool(outcome.max_turns_reached) or any(
                k in (outcome.error or "").lower() for k in ("max turns", "max_turns")
            )
            session_persisted = bool(
                m.get("session_started")
                or outcome.ok
                or outcome.session_created
                or is_max_turns
                or outcome.session_id
            )

            if outcome.rate_limited:
                if session_persisted:
                    self.board.update_member_runtime(
                        member_name,
                        session_started=True,
                        applied_model=desired_model,
                        applied_effort=desired_effort,
                    )
                self._handle_quota_failure(member_name, desired_model or "", outcome.error or "rate_limit")
                return

            if outcome.ok:
                updates: Dict[str, Any] = {
                    "session_started": True,
                    "applied_model": desired_model,
                    "applied_effort": desired_effort,
                    "max_turns_continuations": 0,
                    "status": "waiting",
                    "current_tool": None,
                    "last_error": None,
                }
                if outcome.session_id:
                    updates["session_id"] = outcome.session_id
                self.board.update_member_runtime(member_name, **updates)
                self._stall_nudges.pop(member_name, None)
            elif is_max_turns:
                # Always mark session_started=True so `-r <session_id>` warm-resume works!
                prev_cont = int(m.get("max_turns_continuations") or 0)
                max_auto_cont = max(0, int(meta.get("auto_continue_on_max_turns", 2)))
                updates = {
                    "session_started": True,
                    "applied_model": desired_model,
                    "applied_effort": desired_effort,
                    "status": "waiting",
                    "current_tool": None,
                }
                if outcome.session_id:
                    updates["session_id"] = outcome.session_id
                if prev_cont < max_auto_cont:
                    next_round = prev_cont + 1
                    updates["max_turns_continuations"] = next_round
                    updates["last_error"] = None
                    self.board.update_member_runtime(member_name, **updates)
                    self.board.emit_coordinator_event(
                        f"AUTO_CONTINUE @{member_name}: hit max_turns ({m.get('max_turns')}); warm-resuming with -r (round {next_round}/{max_auto_cont})"
                    )
                    with self._lock:
                        self._pending_continuation[member_name] = next_round
                    self.enqueue_member(member_name, [])
                else:
                    updates["last_error"] = f"max_turns reached after {prev_cont} auto-continuations (session preserved; mention @{member_name} to resume with -r)"
                    self.board.update_member_runtime(member_name, **updates)
                    self.board.emit_coordinator_event(
                        f"MAX_TURNS @{member_name}: reached limit after {prev_cont} auto-continuations; session preserved — post @{member_name} to resume cleanly with -r"
                    )
            else:
                updates = {
                    "status": "waiting",
                    "current_tool": None,
                    "last_error": outcome.error[:300] if outcome.error else f"exit {outcome.returncode}",
                }
                if session_persisted:
                    updates["session_started"] = True
                    updates["applied_model"] = desired_model
                    updates["applied_effort"] = desired_effort
                if outcome.session_id:
                    updates["session_id"] = outcome.session_id
                self.board.update_member_runtime(member_name, **updates)
                self.board.emit_coordinator_event(
                    f"ERROR @{member_name} exited {outcome.returncode}: {(outcome.error or '')[:140]}"
                )
        finally:
            next_batch: Optional[List[Dict[str, Any]]] = None
            with self._lock:
                queued = self._pending_wake.pop(member_name, [])
                should_rerun = member_name in self._pending_rerun
                self._pending_rerun.discard(member_name)
                if queued or should_rerun:
                    roster_now = self.board.read_members()
                    m_now = roster_now.get(member_name)
                    if m_now and not m_now.get("killed") and m_now.get("status") != "paused_quota":
                        next_batch = queued
                    else:
                        self._in_flight[member_name] = False
                else:
                    self._in_flight[member_name] = False
            if next_batch is not None:
                self._executor.submit(self._run_member_turn, member_name, next_batch)

    def _handle_quota_failure(self, member_name: str, failed_model: str, error_msg: str) -> None:
        meta = self.board.read_swarm()
        roster = self.board.read_members()
        m = roster.get(member_name)
        if not m or m.get("killed"):
            return

        tried = list(m.get("tried_models") or [])
        if failed_model and failed_model not in tried:
            tried.append(failed_model)

        self.board.update_member_runtime(
            member_name,
            status="paused_quota",
            current_tool=None,
            tried_models=tried,
            last_error=f"quota/rate_limit on {failed_model}: {error_msg[:200]}",
        )

        if meta.get("auto_fallback"):
            catalog = discover_available_models(meta.get("workspace"))
            avail = catalog.get("all_models") or None
            next_model = pick_next_fallback(
                failed_model,
                list(m.get("fallback_chain") or []),
                tried_models=tried,
                available_models=avail,
            )
            if next_model:
                self.board.switch_model(
                    target=member_name,
                    model=next_model,
                    reason=f"auto_fallback from {failed_model}",
                    resume_paused=True,
                )
                self.board.emit_coordinator_event(
                    f"AUTO_FALLBACK @{member_name}: {failed_model} -> {next_model} (quota exhausted)"
                )
                # Wake member immediately on the new model (retains full session history)
                self.enqueue_member(member_name, [])
                return

        self.board.emit_coordinator_event(
            f"PAUSED_QUOTA @{member_name} on {failed_model}; switch model via swarm_model(target='{member_name}', model='...')"
        )

    def check_stalls(self) -> List[str]:
        """Antigravity-inspired deterministic stall monitor (tracks last_post_seq, max 3 nudges, auto-hibernates)."""
        meta = self.board.read_swarm()
        if meta.get("status") != "active":
            self._monitor_hibernated = True
            return []

        posts = self.board.read_entries(since=0, include_control=False)
        latest_seq = int(posts[-1]["seq"]) if posts else 0
        if latest_seq == self._last_seen_seq_at_stall:
            self._quiet_ticks += 1
        else:
            self._quiet_ticks = 0
            self._last_seen_seq_at_stall = latest_seq

        if self._quiet_ticks >= 5:
            self._monitor_hibernated = True
            self.board.emit_coordinator_event(
                f"MONITOR hibernated after 5 quiet intervals at #{latest_seq}; any new post will wake it."
            )
            return []

        roster = self.board.read_members()
        working_workers = [
            k for k, v in roster.items() if k != "coordinator" and not v.get("killed") and v.get("status") == "working"
        ]
        if working_workers:
            return []

        nudges: List[str] = []
        # 1. Check members mentioned in a post newer than their `last_post_seq` who went silent
        for p in reversed(posts[-20:]):
            p_seq = int(p["seq"])
            for target in p.get("mentions") or []:
                m = roster.get(target)
                if not m or m.get("killed") or m.get("status") == "paused_quota":
                    continue
                if int(m.get("last_post_seq", 0)) < p_seq and self._stall_nudges.get(target, 0) < 3:
                    self._stall_nudges[target] = self._stall_nudges.get(target, 0) + 1
                    msg = f"@{target} [stall] mentioned in #{p_seq} with no follow-up post (nudge {self._stall_nudges[target]}/3)."
                    nudges.append(msg)
                    if target == "coordinator":
                        self.board.emit_coordinator_event(f"STALL {msg}")
                    else:
                        self.enqueue_member(target, [p])
                    break
            if nudges:
                break

        return nudges
