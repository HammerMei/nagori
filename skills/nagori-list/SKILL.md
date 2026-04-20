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

1. Check if the archive exists:
   ```bash
   ls .claude/context/archive/sessions/ 2>/dev/null | sort -r | head -20
   ```

2. If no archive or empty:
   > No session archives found in `.claude/context/archive/sessions/`. Run `/handoff` to create one.

3. If archives exist, read each one and extract the header line (first line after `# Nagori`).
   Parse: **Session**, **Ended**, **Type**, **Label** from the header.

4. Display as a numbered list:

   ```
   Recent handoffs:
   [1] 2026-04-19 16:32 UTC  abc-123  auth-refactor done    (on-demand)
   [2] 2026-04-19 14:10 UTC  def-456  ui-redesign           (auto)
   [3] 2026-04-18 09:00 UTC  xyz-789  api-cleanup           (auto)
   
   Run `nagori load [n]` to resume a session, or `nagori load` for the latest.
   ```

5. Also show the current `SHORT_TERM.md` status if it exists:
   Parse the **Ended** field and compute age. Example:
   > Current handoff: auth-refactor done (2h ago)
