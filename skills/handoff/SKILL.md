---
name: handoff
description: >
  Save a handoff summary of the current session to SHORT_TERM.md so the next
  session starts with full context. Triggered by "save handoff", "checkpoint",
  "handoff", or `/handoff`.
---

# Skill: handoff

Write a session handoff summary directly to nagori's session storage so the next
session can pick up with full context.

## When to use

Load this skill when the user says any of:
- "save handoff" / "save a handoff"
- "checkpoint" / "save checkpoint"
- `/handoff`
- "save context for next session"
- "I'm done for now, save state"

Also accept an optional label: `"save handoff: auth-refactor done"` — use it in the Label field.

## Step 1 — resolve the session storage path

```bash
SESSIONS_DIR=$(nagori project-id --sessions-dir --cwd .)
```

This gives you e.g. `/Users/alice/.nagori/sessions/nagori`. All files go under this directory.

## Step 2 — write SHORT_TERM.md

Write the file **directly** — you are the LLM, you have full context, this is the
highest-quality capture path. No daemon, no resume needed.

**File:** `$SESSIONS_DIR/SHORT_TERM.md`

**Format (fill in all bracketed sections):**

```
# Nagori — Short-Term Memory
**Session:** <session_id> | **Ended:** <current UTC time, ISO-8601> | **Type:** on-demand | **Label:** <label or 3-5 word description>

---

## Recent Conversation
<3-5 bullets of key decisions, findings, or context from the most recent work>

---

## Tools Used
<key tool invocations, one per line, e.g. "[Edit] src/auth/callback.ts">

---

## Git Changes
<run: git diff HEAD --stat — paste the output here>

---

## Next Steps
<what needs to happen next to continue this work; be specific>
```

**How to get the data:**
1. `session_id` — use the current session ID (from context, or write `<session>`)
2. `Ended` — current UTC time in ISO-8601 format
3. Git changes — run `git diff HEAD --stat` and paste the output
4. Everything else — synthesize from your current context window

## Step 3 — create an archive copy

After writing `SHORT_TERM.md`, create a timestamped archive copy:

```bash
mkdir -p "$SESSIONS_DIR/archive"
# Filename format: <ISO-timestamp>-<session-id-short>-<label-slug>.md
# Example: 2026-04-19T1632-abc123-auth-done.md
```

Copy the file there with the timestamped name.

## Step 4 — confirm to the user

After writing both files, confirm briefly:

> ✅ Handoff saved — [label]. Next session will pick up with context from this point.
