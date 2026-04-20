---
name: nagori-skip
description: >
  Disable auto-capture for the current session. Use when the session is a
  one-off investigation or throwaway experiment that doesn't need a handoff.
  Triggered by "skip handoff", "no handoff", or `/nagori skip`.
---

# Skill: nagori-skip

Mark the current session as skip_capture — nagori won't auto-generate a
handoff summary when this session ends.

## When to use

Load this skill when the user says any of:
- "skip handoff"
- "no handoff for this session"
- `/nagori skip`
- "this is a one-off, no capture needed"
- "don't save handoff"

## What to do

Run the nagori CLI to update the registry atomically (do NOT write registry.json directly):

```bash
nagori skip-session --cwd .
```

The CLI acquires the registry lock and sets `skip_capture = true` for the active session
in this directory.

## Handle the output

- **Success** (exit 0): Confirm to the user with the session ID shown in the output.
  > ✅ Got it — this session won't be auto-captured. Session: [session_id].
  > You can still run `/handoff` manually at any point.

- **Not found** (exit 1): Tell the user nagori may not be watching this project.
  > ⚠️ Couldn't find an active nagori session for this directory.
  > Is nagori installed? Run `nagori status` to check.

## Note

`/nagori skip` only suppresses **auto-capture** (daemon-triggered).
Manual `/handoff` still works at any point regardless of this flag.

To re-enable auto-capture, use `/nagori capture`.
