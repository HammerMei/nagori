---
name: nagori-list
description: >
  List recent session handoffs from the archive. Triggered by "nagori list",
  "list handoffs", "show recent sessions", or `/nagori list`.
---

# Skill: nagori-list

Show recent session handoffs from the archive so the user can pick one to resume.

## When to use

Load this skill when the user says any of:
- `/nagori list`
- "nagori list"
- "list handoffs" / "list recent sessions"
- "show me what sessions were saved"
- "what was I working on recently"

## What to do

1. Run:
   ```bash
   nagori list-sessions --cwd .
   ```

2. Present the output to the user as-is — the command formats it.

3. Ask if they want to load one:
   > Want to resume a session? Say `nagori load <n>` or `nagori load <label>`.
