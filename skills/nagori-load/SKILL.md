---
name: nagori-load
description: >
  Load a specific session handoff into context. Triggered by "nagori load",
  "load handoff", "resume session", or `/nagori load [n|session-id|label]`.
---

# Skill: nagori-load

Load a session handoff into context so you can resume where that session left off.

## When to use

Load this skill when the user says any of:
- `/nagori load` — load the latest (SHORT_TERM.md)
- `/nagori load 2` — load item #2 from the list
- `/nagori load abc-123` — load by session ID
- `/nagori load auth-refactor` — load by label (partial match)
- "load handoff" / "resume session"
- "load the auth session"

## What to do

### Case 1: No argument (or `latest`)

Read `.claude/context/SHORT_TERM.md` and display it in full. Then confirm:
> ✅ Loaded current handoff: [label]. Ready to continue.

### Case 2: Numeric argument (e.g., `nagori load 2`)

1. List the archive: `ls .claude/context/archive/sessions/ | sort -r`
2. Pick the Nth item (1-indexed)
3. Read and display the file in full
4. Confirm: > ✅ Loaded session [n]: [label]. Ready to continue.

### Case 3: Session ID or label (partial match)

1. List archive files
2. Match by session ID substring or label substring (case-insensitive)
3. If multiple matches, show them and ask the user to disambiguate
4. Read and display the matched file
5. Confirm: > ✅ Loaded session [session_id]: [label].

### What to do with the loaded content

After loading, **internalize the context**:
- Read the Recent Conversation, Tools Used, Git Changes, and Next Steps sections
- You now have full context to resume the work
- If "Next Steps" is actionable, offer to start on the first item
- Do NOT re-read the file unless asked — you've already loaded it

### When nothing is found

> ⚠️ No handoff found matching "[query]". Run `/nagori list` to see available sessions.
