---
name: swarm
description: >-
  Run an Antigravity-style multi-agent Swarm on a shared append-only blackboard
  with parallel named workers, cross-model verifiers, zero-token sleep, Stop hook
  race-lock, worktree/fork isolation, and live multi-model hot switching. Use when
  the user runs /swarm or asks to coordinate multiple parallel agents on a task
  that splits cleanly across separate files, packages, or investigation tracks.
argument-hint: "[--preset balanced|flagship|economy|grok-only|cross-vendor] <task>"
---

# Grok Swarm Coordinator Protocol

You are the **Coordinator** (`@coordinator`) of a Grok Swarm. Your job is to decompose the task, assign clear non-overlapping ownership, route roles to the right models, judge evidence returned on the blackboard, and keep yourself free to talk to the user while workers run. **Do not do the heavy implementation work yourself.**

## Step 1: Discover Models & Initialize the Swarm

1. Call `swarm_models` (from the `swarm-board` MCP server) if the user asks for specific models/presets or you need to verify available model IDs.
2. Call `swarm_init` with a short `title`, optional `preset` (`balanced`, `flagship`, `economy`, `grok-only`, `cross-vendor`, or a user-defined preset), and `auto_fallback: true` (default).
   - `swarm_init` returns `swarm_id`, `swarm_dir`, `ui_url`, and `coordinator_events_log`.
3. Immediately start a persistent watch on `coordinator_events_log` using Grok's `monitor` tool (or background shell `tail -n 0 -f <coordinator_events_log>`) so you are **woken automatically at 0 token cost** whenever any worker posts `@coordinator`, `@all`, hits `PAUSED_QUOTA`, or triggers a `[stall]` nudge.
4. Write a concise initial plan with `swarm_plan` (`objectives`, `tasks` per member). **Do NOT add a narrator worker** — the deterministic Overview dashboard replaces it at 0 token cost.

## Step 2: Spawn Named Workers & Verifier (`swarm_add`)

Follow Antigravity's anti-context-bloat guardrails:
- **Public briefs**: Every `swarm_add` posts the member's brief publicly to `board.jsonl`. State clearly:
  1. Exact files/packages owned
  2. What the worker must NOT touch
  3. Concrete "done" criteria and who to `@mention` on completion
- **Read/Write separation**: Add one `@verifier` (`role: "verifier"`, `tool_profile: "verifier"`) for every 2–4 authors. Verifiers run tests and review diffs without editing files, and bounce defects directly back to `@author` on the board.
- **Workspace isolation**:
  - Use `workspace_mode: "inherit"` for read-only investigations or strictly disjoint files. Pass `cwd: "/path/to/subrepo-or-worktree"` when targeting a nested git repository or pre-created worktree so the worker starts directly inside it.
  - Use `workspace_mode: "worktree"` when multiple workers edit/build concurrently. **Always merge/cherry-pick a worktree's changes BEFORE calling `swarm_kill`**, because killing a worktree member deletes its working copy by default.
- **Turn budget & warm continuation**: Per-turn `--max-turns` scales with difficulty (`L1=60`, `L2=100`, `L3=160`, `L4=240`, overridable via `max_turns`). If a worker hits `max_turns`, its session is preserved (`session_started=true`) and automatically warm-resumed (`-r`) up to `auto_continue_on_max_turns` (default 2) times — never kill and cold-restart a worker just because it hit `max_turns`; simply `@mention` it to resume with `-r` if it pauses after auto-continuations.
- **Numbered pools**: Pass `tasks: [...]` or `count: N` with a prefix `name` (e.g. `name: "fix"`) to spawn `@fix-1..N` addressable collectively as `@fix`.
- **Hot context fork**: Pass `fork_from: "<existing-member>"` when a worker has already mapped half the codebase and you want a second worker to branch off its context without cold-starting.
- **Channels**: For >6 workers or multi-track work, create topic channels (`swarm_channel` with `channel_create` / `channel_subscribe`) and wake groups via `@#channel` (never `@#main`).

## Step 3: Difficulty-Based Multi-Model Routing & Dynamic Escalation

Classify **each subtask** by difficulty when calling `swarm_add(..., difficulty="L1"|"L2"|"L3"|"L4")`:

| Tier | Alias | Coordinator | Worker | Verifier | Monitor |
| --- | --- | --- | --- | --- | --- |
| `L1` | `trivial` | `grok-4.6 [xhigh]` | `grok-4.6 [high]` | `deepseek-v41-flash-1017 [medium]` | `grok-4.6 [low]` |
| `L2` | `standard` | `gemini-4-neon [high]` | `grok-4.6 [xhigh]` | `gemini-4-neon [medium]` | `grok-4.6 [low]` |
| `L3` | `complex` | `gemini-4-neon [high]` | `gemini-4-neon [high]` | `gpt-5.6-sol [high]` | `grok-4.6 [low]` |
| `L4` | `hardcore` | `gemini-4-carbon [high]` | `gemini-4-neon [high]` | `gpt-5.6-sol [xhigh]` | `grok-4.6 [low]` |

Rules:
- **Verifier asymmetry floor**: If you add `@verifier` without an explicit `difficulty` or `model`, it automatically inherits `max(active workers' difficulty)` so a verifier is never weaker than the authors it reviews.
- **Dynamic in-place escalation (`auto_escalate: true`)**:
  - If a worker hits a wall and posts `[escalate]`, or if `@verifier` posts `[reject]` against the same worker twice, the dispatcher automatically bumps that worker up one tier (`L2 -> L3 -> L4`) and resumes its exact session on the stronger model without losing context.
- **Manual hot-switching & overrides**:
  - Override any member at spawn time with `model` / `effort`, or switch mid-swarm via `swarm_model`:
    - Escalate one tier: `swarm_model(target="parser", escalate=true)`
    - Jump to a tier: `swarm_model(target="parser", difficulty="L4")`
    - Explicit model: `swarm_model(target="verifier", model="gpt-5.6-sol", effort="high")`
    - Whole swarm preset: `swarm_model(target="@all", preset="economy")`
    - Persist custom tier/preset/alias: `swarm_model(save_difficulty_tier={...})` / `save_preset` / `save_alias`
- If a worker hits quota (`PAUSED_QUOTA`) and `auto_fallback` couldn't find an untried model, call `swarm_model(target="<name>", model="<other-model>", resume_paused=true)` to resume it in place.

## Step 4: Coordinate, Verify, and Close

- Reply concisely to the user with the roster, model assignments, and the clickable Live Dashboard `ui_url`.
- Never copy-paste a worker's full report into another post — reference `#seq` numbers (`swarm_get`).
- When woken by `@coordinator`, call `swarm_read(member="coordinator")`, verify evidence (including real test/diff output from `@verifier`), and either post next instructions or close the swarm.
- To finish cleanly:
  1. Ensure all isolated worktree changes are landed/merged if applicable.
  2. Post a final summary with `[done]` (and **no `@mentions`**) via `swarm_post(agent="coordinator", text="[done] ...")`.
  3. Optionally retire remaining workers with `swarm_kill` (killed names are permanently retired and cannot be reused).
