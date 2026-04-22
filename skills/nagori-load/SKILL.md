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
- `/nagori load abc-123` — load by session ID (prefix match)
- `/nagori load auth-refactor` — load by label (substring match)
- "load handoff" / "resume session"
- "load the auth session"

## What to do

Run:
```bash
nagori show-session <selector> --cwd .
```

Where `<selector>` is:
- omitted or `latest` → loads the current SHORT_TERM.md
- a number like `2` → loads the 2nd most recent session
- a session ID prefix → loads matching session
- a label substring → loads matching session (case-insensitive)

Examples:
```bash
nagori show-session --cwd .           # latest handoff
nagori show-session 2 --cwd .         # 2nd in list
nagori show-session auth --cwd .      # label match
nagori show-session 96ccd0cf --cwd .  # session ID prefix
```

If multiple sessions match a label, the most recent is returned.
If nothing matches, the command prints a helpful error — relay it to the user.

## What to do with the loaded content

After the command outputs the session content, **internalize it**:
- Read Recent Conversation, Tools Used, Git Changes, and Next Steps
- You now have full context to resume the work
- If Next Steps is actionable, offer to start on the first item
- Confirm: ✅ Loaded session: [label]. Ready to continue.
