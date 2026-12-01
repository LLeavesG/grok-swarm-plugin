# grok-swarm

An Antigravity-style multi-agent `/swarm` plugin for **Grok Build** with first-class **multi-model configuration & hot switching**.

## Features

- **Append-Only Blackboard + Event-Sourced Channels**: `board.jsonl` (`flock`-protected, dense `#seq`), `members.json` (4 cursors: `last_read_seq`, `wait_since`, `last_nudged_seq`, `last_park_blocked_seq`), `swarm.json`, and `plan.json`. Channels (`#parser`, `#ui`, etc.) are replayed deterministically from `type: "control"` frames.
- **Zero-Token Sleep + Stop Hook Race-Lock**: Idle workers park via `swarm_wait` and exit at 0 token cost. `hooks/stop_guard.py` atomically checks `board.jsonl` on `Stop`/`SubagentStop` to prevent lost wakeups.
- **Multi-Model Configuration & Hot Switching**:
  - Auto-discovers hosted models (`grok models`) + custom `[model.*]` definitions from `~/.grok/config.toml` and `.grok/config.toml`.
  - **Difficulty-Tier Routing (`L1`–`L4`) & Auto-Escalation**:
    - `L1` (`trivial`): coord `grok-4.6 [xhigh]`, worker `grok-4.6 [high]`, verifier `deepseek-v41-flash-1017 [medium]`, monitor `grok-4.6 [low]`
    - `L2` (`standard`): coord `gemini-4-neon [high]`, worker `grok-4.6 [xhigh]`, verifier `gemini-4-neon [medium]`, monitor `grok-4.6 [low]`
    - `L3` (`complex`): coord `gemini-4-neon [high]`, worker `gemini-4-neon [high]`, verifier `gpt-5.6-sol [high]`, monitor `grok-4.6 [low]`
    - `L4` (`hardcore`): coord `gemini-4-carbon [high]`, worker `gemini-4-neon [high]`, verifier `gpt-5.6-sol [xhigh]`, monitor `grok-4.6 [low]` (safe `xhigh -> high` fallback if unsupported)
    - Verifiers automatically inherit `max(active workers' difficulty)` when unspecified.
    - Workers posting `[escalate]` or receiving repeated verifier `[reject]` automatically upgrade one tier in place without losing conversation history.
  - Built-in presets (`balanced`, `flagship`, `economy`, `grok-only`, `cross-vendor`), custom aliases (`flagship`, `coder`, `reviewer`, `fast`, `cheap`), and user/project overrides in `~/.grok/swarm-models.json` or `.grok/swarm-models.json`.
  - Hot-switch any member, `@group`, `role:<role>`, or `@all` mid-swarm without losing conversation history (`grok -p -r <session_id> -m <new_model> --effort <level>`).
  - Automatic quota fallback (`auto_fallback: true`): on `rate_limit` / quota exhaustion, automatically rolls over to the next available model in the role's fallback chain and resumes the session.
- **Worktree Isolation & Context Forking**: Supports `inherit` and isolated `worktree` modes plus `fork_from` (`--fork-session`) to clone an investigator's full conversation history.
- **Deterministic Zero-Token Live Dashboard**: Built-in loopback HTTP dashboard with **Overview** (including Screenshot Progress Reel), **Board** (`#seq` jump links), **Members & Models** (live hot-switcher), and **Graph** (mention topology + timeline replay), plus an optional Grok Build `[ui.status_line]` script.

## Installation

### From GitHub (Recommended)

```bash
grok plugin install LLeavesG/grok-swarm-plugin --trust
```

Update later on any machine:

```bash
grok plugin update grok-swarm
```

### From a Local Clone

```bash
grok plugin validate /path/to/grok-swarm-plugin
grok plugin install /path/to/grok-swarm-plugin --trust
```

### Optional Status Line Integration

Add to `~/.grok/config.toml`:

```toml
[ui.status_line]
type = "command"
command = "python3 ~/.grok/installed-plugins/<plugin-dir>/scripts/statusline.py"
refresh_interval = 5
```

## Quick Start

In Grok Build:

- `/swarm --preset balanced Add input validation to users, orders, and products handlers and verify with pytest`
- `/swarm-board` — view roster, cursors, recent posts, and Live UI URL
- `/swarm-models` — list models/presets or hot-switch models (e.g., `/swarm-models verifier gpt-5.6-sol high` or `/swarm-models preset economy`)

## Custom Multi-Model Config (`~/.grok/swarm-models.json` or `.grok/swarm-models.json`)

```json
{
  "default_preset": "my-team",
  "auto_fallback": true,
  "aliases": {
    "deep": "gemini-4-carbon"
  },
  "presets": {
    "my-team": {
      "description": "Custom team routing",
      "roles": {
        "coordinator": { "model": "grok-4.6", "effort": "medium", "fallback": ["gemini-4-neon"] },
        "worker": { "model": "grok-4.7", "effort": "high", "fallback": ["gemini-4-neon", "gpt-5.4"] },
        "verifier": { "model": "gpt-5.4", "effort": "high", "fallback": ["gemini-4-carbon"] },
        "monitor": { "model": "gemini-3.8-flash", "effort": "low", "fallback": ["gpt-5.4-mini"] }
      }
    }
  }
}
```
