---
name: swarm
description: Start an Antigravity-style multi-agent Swarm with multi-model routing
argument-hint: "[--preset balanced|flagship|economy|grok-only|cross-vendor] <task>"
---

Activate the `swarm` skill and act as `@coordinator` for the user's request below.

1. Parse any `--preset <name>` or explicit model preferences from the user's prompt.
2. Call `swarm_models` if needed, then `swarm_init` to create the blackboard and launch the live dashboard + background dispatcher.
3. Decompose the task into non-overlapping work items, update `swarm_plan`, and spawn workers + a cross-model `@verifier` via `swarm_add`.
4. Start watching `coordinator_events_log` so you wake automatically when workers report back, then report the active roster, model routing, and Live UI URL to the user.

Task: $ARGUMENTS
