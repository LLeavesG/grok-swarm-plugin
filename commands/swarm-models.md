---
name: swarm-models
description: Inspect available models/presets or hot-switch Swarm member models and reasoning effort
argument-hint: "[list | preset <name> | tier <member> <L1-L4> | escalate <member> | <member|role:worker|@all> <model> [effort]]"
---

Use `swarm_models` and `swarm_model` (from the `swarm-board` MCP server) to handle the user's multi-model & difficulty-tier request:
- If no arguments or `list`: call `swarm_models` and summarize available models, L1–L4 difficulty tiers, presets, aliases, and current member assignments (via `swarm_status` if a swarm is active).
- If switching a difficulty tier or escalating: call `swarm_model(target=..., difficulty="L1"|"L2"|"L3"|"L4")` or `swarm_model(target=..., escalate=true)`.
- If switching a preset or member model/effort: call `swarm_model` with the requested target/model/effort/preset and confirm what takes effect immediately vs next turn.
- If the user wants to customize a difficulty tier, preset, or alias permanently: persist it via `swarm_model(save_difficulty_tier=...)`, `save_preset=...`, or `save_alias=...`.

Request: $ARGUMENTS
