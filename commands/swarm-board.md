---
name: swarm-board
description: Show active Swarm blackboard status, member cursors, model routing, and Live UI URL
---

Call `swarm_status` (from the `swarm-board` MCP server) and present:
1. Active swarm title, status, preset, and clickable Live Dashboard `ui_url`
2. Member roster with state (`working` / `waiting` / `paused_quota` / `killed`), applied → desired model & effort, and board cursors
3. Latest board posts (with `#seq` numbers)

Extra filter/request: $ARGUMENTS
