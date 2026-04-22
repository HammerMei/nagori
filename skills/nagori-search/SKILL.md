---
name: nagori-search
description: >
  Search past session handoffs by keyword. Triggered by "search sessions",
  "find the session where we talked about X", or `/nagori search <query>`.
---

# Skill: nagori-search

Search the session archive for handoffs matching a keyword or phrase.

## When to use

Load this skill when the user says any of:
- `/nagori search <query>`
- "search sessions for ..."
- "find the session where we talked about X"
- "which session had the Y work?"
- "can you find when we worked on Z?"

## What to do

1. Run the search command with the user's query:
   ```bash
   nagori search <their query terms> --cwd .
   ```

   Example: if the user says "find the session about auth refactor":
   ```bash
   nagori search auth refactor --cwd .
   ```

2. Present the results to the user as-is — the command formats them.

3. If results are found, ask the user if they want to load one:
   > Found 2 sessions. Would you like to load one? Say `nagori load 1` or `nagori load 2`.

4. If the user confirms, load it using the nagori-load skill.

5. If no results, suggest a broader query:
   > No matches found. Try broader terms, or run `/nagori list` to browse all sessions.

## Notes

- Search is case-insensitive and matches across all text in the session file
  (conversation bullets, tools used, next steps, git changes)
- Multiple words are treated as AND — all terms must appear somewhere in the file
- Results are ranked by match count first, then recency
- Use `--max-results N` to get more than the default 10 results
