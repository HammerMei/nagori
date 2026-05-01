---
name: nagori-name-session
description: >
  Set a custom label for the current session. Use when the user wants the
  handoff summary to be filed under a specific name instead of the
  auto-generated label. Triggered by "name this session", "label this session",
  or `/nagori name`.
---

# Skill: nagori-name-session

Set a custom label for the current session so the handoff summary is easy to
find later.

## When to use

Load this skill when the user says any of:
- "name this session X"
- "label this session X"
- "call this session X"
- `/nagori name <label>`
- "save this handoff as X"

## What to do

Extract the label from the user's message, then run:

```bash
nagori name-session <label words here> --cwd .
```

Example: if the user says "name this session auth refactor", run:

```bash
nagori name-session auth refactor --cwd .
```

The CLI acquires the registry lock and sets `custom_label` for the active session.
The daemon will use this label verbatim when generating the handoff summary.

## Handle the output

- **Success** (exit 0): Confirm with the label shown in the output.
  > ✅ Session labelled: "[label]". The handoff will be saved under this name.

- **Not found** (exit 1): Tell the user nagori may not be watching this project.
  > ⚠️ Couldn't find an active nagori session for this directory.
  > Is nagori installed? Run `nagori status` to check.

## Note

The label is passed as positional arguments — no quotes needed. Multi-word labels
work fine: `nagori name-session fix auth bug` sets the label to `fix auth bug`.
