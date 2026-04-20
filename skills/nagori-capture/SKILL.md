---
name: nagori-capture
description: >
  Re-enable auto-capture for the current session after it was disabled with
  `/nagori skip`. Triggered by "resume handoff", "enable handoff", or
  `/nagori capture`.
---

# Skill: nagori-capture

Re-enable auto-capture for the current session.

## When to use

Load this skill when the user says any of:
- "resume handoff"
- "enable handoff"
- `/nagori capture`
- "actually, save the handoff"
- "re-enable capture"

## What to do

Run the nagori CLI to update the registry atomically:

```bash
nagori capture-session --cwd .
```

The CLI acquires the registry lock and sets `skip_capture = false` for the active session.

## Handle the output

- **Success** (exit 0): Confirm to the user.
  > ✅ Auto-capture re-enabled for session [session_id]. Nagori will save a handoff when this session ends.

- **Not found** (exit 1): Tell the user.
  > ⚠️ Couldn't find an active nagori session for this directory. Is nagori installed?
