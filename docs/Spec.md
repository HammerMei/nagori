# Nagori — Spec

> **名残（なごり）** — the lingering traces left behind after something has passed.
>
> Where `tamago` hatches an agent into existence, `nagori` preserves the traces of its work —
> so the next session begins where the last one left off.

---

## 1. Problem

Agent sessions are isolated. When a session ends — whether cleanly or abruptly — everything the agent was actively working on disappears. The next session starts from zero.

Existing memory systems (e.g., tamago's `MEMORY.md`) solve **long-term memory**: who the user is, their preferences, past decisions. They do not solve **short-term memory**: what was being worked on _right now_, what was just done, what comes next.

This gap causes agents to:
- Re-investigate context that was already established
- Ask questions that were already answered in a prior session
- Lose track of mid-task decisions and pending work
- Require the user to re-explain what was happening before

---

## 2. Solution

Nagori automatically captures and preserves session context into a lightweight Markdown file (`SHORT_TERM.md`). Any subsequent session — on the same machine or a different one — reads this file and resumes with full awareness of where work left off.

**Design principles:**
- Zero LLM cost for automatic capture (no API key required)
- Zero friction for the user (fully automatic for the common case)
- On-demand capture available (agent writes it directly, highest quality)
- Plain files + git = portable across machines
- Composable with tamago's existing memory system

---

## 3. Architecture

Nagori is a **standalone project** integrated into tamago via `setup.py`.

```
nagori (standalone)                    tamago (integration)
──────────────────────────────         ────────────────────────────────
Session registry management            Stop hook → calls nagori registry
JSONL / SQLite extraction              UserPromptSubmit hook → injects SHORT_TERM.md
Context file generation                setup.py → installs nagori + wires hooks
Daemon / process monitoring            On-demand: agent calls nagori directly
Memory tiering (future)
```

**Tamago provides the hooks. Nagori generates the content.**

---

## 4. Components

### 4.1 Session Registry

A lightweight JSON file tracking the active session(s) and any sessions pending summarization.

**Path:** `.claude/context/registry.json` (project-scoped, **gitignored** — machine-local only)
**Lock file:** `.claude/context/registry.lock` (also **gitignored** — ephemeral)

> **Why gitignored:** Registry stores PIDs and machine-local state. A PID from Machine A is
> meaningless on Machine B and would cause false "process dead" detections. Only
> `SHORT_TERM.md` and `archive/` are git-tracked and synced.

> **PID keys are JSON strings:** JSON object keys are always strings. Store PID keys as
> `"38291"` (string), not `38291` (number). Implementations must stringify PIDs before
> keying into the map to avoid silent type-coercion bugs.

```json
{
  "active": {
    "38291": {
      "pid": 38291,
      "session_id": "abc-123",
      "transcript_path": "/Users/alice/.claude/projects/.../abc-123.jsonl",
      "project": "/Users/alice/workspace/myproject",
      "tool": "claude-code",
      "started_at": "2026-04-19T09:00:00Z",
      "last_seen": "2026-04-19T14:30:00Z"
    },
    "38305": {
      "pid": 38305,
      "session_id": "def-456",
      "transcript_path": "/Users/alice/.claude/projects/.../def-456.jsonl",
      "project": "/Users/alice/workspace/myproject",
      "tool": "claude-code",
      "started_at": "2026-04-19T10:00:00Z",
      "last_seen": "2026-04-19T14:35:00Z"
    }
  },
  "pending_summary": [
    {
      "session_id": "xyz-789",
      "transcript_path": "/Users/alice/.claude/projects/.../xyz-789.jsonl",
      "tool": "claude-code",
      "ended_at": "2026-04-19T13:00:00Z"
    }
  ]
}
```

**`active` is a map keyed by PID**, not a single entry. This supports concurrent sessions
(e.g., two terminal windows running Claude Code simultaneously on the same project).

**Concurrent write safety:** The Stop hook and the daemon both do read-modify-write on
`registry.json`. To prevent races:
- All writes use write-to-tmpfile + `os.rename` (atomic on POSIX — no partial reads possible)
- Writers acquire an advisory `flock(LOCK_EX)` on `registry.lock` before reading;
  release after `os.rename`
- `registry.lock` is created if absent; never deleted (simplifies lifecycle)
- Max lock hold time: 500 ms; if lock not acquired within 1 s, log a warning and skip
  (prefer occasional missed update over blocking the agent response)

### 4.2 Stop Hook (Registry Updater)

Runs after every agent response. Lightweight — no LLM, no extraction, just JSON writes.

**Hook input** (received via stdin as JSON):
```json
{
  "session_id": "abc-123",
  "transcript_path": "/Users/alice/.claude/projects/.../abc-123.jsonl",
  "cwd": "/Users/alice/workspace/myproject",
  "hook_event_name": "Stop"
}
```

Both `session_id` and `transcript_path` are provided directly — no environment variable
parsing or path derivation needed.

**Logic:**

```
1. Read registry.json → active[<current-pid>]
2. Compare active[pid].session_id with stdin.session_id
3a. Same session  → update active[pid].last_seen only  (few milliseconds)
3b. Different session_id → move active[pid] → pending_summary
                         → write new active[pid] with session_id + transcript_path from stdin
```

**Cost:** Near-zero. File read + file write per agent response.

**What step 3b actually catches:**
When `/clear` or `/new` is used within a running Claude Code process, the behavior
depends on whether Claude Code generates a new `session_id` for the continuation:
- If yes: the next Stop hook fires with a new `session_id` → 3b fires, old session
  summarized immediately, new session registered.
- If no (session_id unchanged): 3b never fires; the session is summarized only on
  process death (§4.3). This is still correct — the last 30 turns captured will be
  post-clear content, which is exactly what the user wants.

> **Unverified:** Whether Claude Code creates a new session_id on `/clear` within the same
> process. Empirically, every JSONL file contains exactly one session_id — consistent
> with both scenarios (new file per /clear, or /clear keeping same session_id). Verification
> requires running `/clear` and checking whether a second JSONL file appears.
>
> **Practical impact:** Low. In the "same session_id" case, session summarization
> still happens on process exit — 30–60 s later at most. The "immediate on /clear"
> trigger is a nice-to-have, not a correctness requirement.

**Note on `claude -c` / `claude -r` (session resume) — empirically verified:**
When a user resumes a previous session with `claude -c` or `claude -r`, Claude Code
**appends to the same JSONL file** and **reuses the same session_id**. Verified by
inspecting JSONL files with 13–33 `agent-setting` entries, all carrying the same
`sessionId` field across multiple resume invocations. The Stop hook will see the same
session_id as before — the registry entry simply persists with an updated `last_seen`.
No special handling needed. Session resume is transparent to nagori.

### 4.3 Process Monitor (Daemon)

A long-running background process. Started once by `setup.py install`, managed by `launchd` (macOS) or `systemd` (Linux).

**Singleton enforcement:** The daemon writes `~/.nagori/daemon.pid` on startup and removes it on clean exit. Before starting, it checks whether a process with the existing PID is still running (`kill -0`) — if so, it exits immediately (already running). This prevents duplicate daemons if `launchd`/`systemd` restarts the service while a previous instance is still alive.

**Project discovery:**
The daemon is a single global process. Since `registry.json` is project-scoped,
the daemon needs to know which projects to poll. The Stop hook maintains a global
index at `~/.nagori/projects.json`:

```json
[
  "/Users/alice/workspace/myproject",
  "/Users/alice/workspace/nagori"
]
```

On every Stop hook run, the Stop hook appends the current project path to the index
(deduplicated, atomic write). The daemon reads this index at startup and on each poll
cycle to discover all active projects. If a project directory no longer exists, the
daemon removes it from the index.

**Responsibilities:**
- Poll every 30 seconds: iterate `active` map → for each entry:
  1. `kill -0 <pid>` — if it fails, process is gone → dead
  2. If `kill -0` succeeds, verify the process is actually Claude Code:
     `ps -p <pid> -o command= | grep -qi 'claude'`
     If the name doesn't match, the PID was recycled by the OS → treat as dead
  3. If dead:
     - If `active[pid].skip_capture == true`: remove from `active`, done (no summary)
     - Otherwise: move `active[pid]` → `pending_summary`, remove from `active`

  > **Why the name check:** macOS recycles PIDs aggressively. A new process can occupy
  > the same PID within seconds of the original dying. `kill -0` alone would report the
  > recycled process as alive, preventing the session from ever being summarized.

- Process all items in `pending_summary` → summarize per tool (see below) → write files
- **Failure policy:** If summarization fails, increment `retry_count`. After 3 retries,
  move to `pending_summary_failed` (dead-letter queue). Log the error and stop retrying.

**Summarization strategy — unified resume pattern:**

Both tools use the same approach: resume the session by ID and ask the LLM to write
the summary. The LLM has the full conversation history and writes directly — no
transcript parsing, no storage format dependency, always ⭐⭐⭐ quality.

*Claude Code:*
```bash
claude \
  --resume <session_id> \
  --print "<NAGORI_PROMPT>" \
  --permission-mode bypassPermissions \
  --no-session-persistence \
  --model haiku \
  --max-budget-usd 0.30
```
- `--bare` is **not used**: empirically verified to block OAuth authentication
  ("Not logged in · Please run /login"). Users with Pro subscription use OAuth,
  not ANTHROPIC_API_KEY; `--bare` makes the session unusable.
- **Recursion prevention** (replaces `--bare` hook-skipping): before calling
  `claude --resume`, the daemon marks the session_id in registry `summarizing[]`.
  The Stop hook's `upsert_active` skips registration when session_id is in
  `summarizing[]`. After the call (success or failure), daemon unmarks it.
- `--no-session-persistence`: summary request not written to session history
- `--model haiku`: cheap and fast; summary doesn't need frontier quality
- `--max-budget-usd 0.30`: hard cap; if exceeded, falls back to template extraction (§4.5)
- Daemon must `cd <project_dir>` before invoking so JSONL path resolves correctly

*OpenCode:*
```bash
opencode run --session <session_id> "<NAGORI_PROMPT>"
```

**`<NAGORI_PROMPT>` — the full format template must be embedded inline:**

The resumed LLM has no knowledge of the expected output format. The prompt carries
the full template. The LLM **outputs** the markdown to stdout; the daemon writes it to
disk. This avoids the `.claude/` write-protection restriction (Claude Code blocks
Write tool calls targeting its own config directory).

```
Output a handoff summary in the EXACT format below — nothing else, no preamble, no closing remarks.
Your entire response will be saved verbatim as .claude/context/SHORT_TERM.md.

# Nagori — Short-Term Memory
**Session:** <session_id> | **Ended:** <current UTC time, ISO-8601> | **Type:** auto | **Label:** <3-5 word description of what this session was about>

---

## Recent Conversation
<3-5 bullets of key decisions, findings, or context from the most recent work>

---

## Tools Used
<key tool invocations, one per line, e.g. "[Edit] src/auth/callback.ts">

---

## Git Changes
<output of: git -C <project_dir> diff HEAD --stat>

---

## Next Steps
<what needs to happen next to continue this work; be specific>

Be concise. Focus on what a future agent needs to resume — not what's already done.
```

The `**Label:**` field is used by `nagori list` and notice mode to identify sessions.
For on-demand captures, the user can specify a label: `"save handoff: auth-refactor done"`.
Auto-captures use the LLM-generated label from the prompt above.

Session ID lookup (both tools use SQLite for OpenCode; Claude Code uses the registry):
- **Claude Code**: session_id is in `registry.json` (recorded by Stop hook) — no SQLite needed
- **OpenCode**: query SQLite: `SELECT id FROM session WHERE directory = '<cwd>' ORDER BY time_updated DESC LIMIT 1`

If the session no longer exists (JSONL deleted for Claude Code, SQLite row deleted for OpenCode),
the entry is removed from `pending_summary` with a warning log. The user would have lost the
context regardless.

**Why daemon over cron:**
- Daemon loads API key at startup — no env-inheritance issues
- 30-second polling vs 5-minute cron delay
- Cleaner lifecycle management via launchd/systemd

### 4.4 Session File Readers

Nagori reads session data directly from the tool's native storage — no intermediate logging required.

#### Claude Code (JSONL)

Path is provided directly via `transcript_path` in the Stop hook stdin. No derivation needed.

Each line is a JSON event. Relevant types: `user`, `assistant`.

#### OpenCode (SQLite)

```
~/Library/Application Support/opencode/opencode.db  (macOS)
~/.local/share/opencode/opencode.db                  (Linux)
```

Nagori reads only the `session` table to look up session IDs — **not** message content.
Message retrieval is handled by `opencode run --session <id>` (the LLM reads its own
history). Schema reference:

```sql
SELECT id FROM session
WHERE directory = '<project_cwd>'
ORDER BY time_updated DESC
LIMIT 1;
```

The `directory` column maps to the project working directory (cwd).

### 4.5 Context Extraction

> **Fallback only for Claude Code.** The primary path is the resume-based LLM summarization
> described in §4.3. Template extraction is invoked only when the `--max-budget-usd` cap is
> exceeded or the `claude --resume` command fails entirely. For OpenCode, the `opencode run
> --session` approach has no budget cap and no fallback path is defined in Phase 1.

Extracts three categories from the session file. No LLM required.

#### Conversation Turns (last N, default 30)

- Filter to `type: "user"` and `type: "assistant"` entries only
- For assistant messages: extract `type: "text"` blocks only
- Skip: `type: "thinking"`, `type: "tool_use"`, `type: "tool_result"`, metadata
- Typical size: ~5–20 KB for last 30 turns

**JSONL compaction:** Claude Code compacts the JSONL mid-session when context overflows,
inserting a `type: "system"` / `subtype: "compact"` entry that summarizes earlier turns.
When extracting "last 30 turns":
- Count only `user` and `assistant` entries toward the turn limit (skip `system` entries)
- If a compact entry precedes the extracted window, earlier history is summarized there —
  this is acceptable; the compaction provides enough context for pre-window turns
- Do not try to parse or expand compact entries; treat them as opaque summaries

#### Tool Usage Summary

- Extract tool name + primary parameter only (no inputs, no outputs)
- File operations: `[Read|Edit|Write] <file_path>`
- Bash commands: `[Bash] <first 80 chars of command>`
- Deduplicate consecutive identical entries
- Skip all tool outputs (reproducible, high noise-to-signal)

#### Git Changes

```bash
git -C <project_dir> diff HEAD --stat
```

Captures which files actually changed this session regardless of what tools were used.

#### Secret Scanning

Before writing any conversation text to SHORT_TERM.md or archive, nagori scans for
common secret patterns and redacts them:

- API keys matching common patterns (e.g., `sk-...`, `AKIA...`)
- Tokens matching `Bearer <...>` in conversation text
- `.env` file contents if pasted directly into conversation

Redacted values are replaced with `[REDACTED]`. This is best-effort — nagori is not
a secrets scanner. Sensitive projects should configure `nagori.exclude_patterns` to
add project-specific patterns.

### 4.6 SHORT_TERM.md

The output file. Always reflects the most recently completed session.

**Path:** `.claude/context/SHORT_TERM.md` (project-scoped, git-tracked)

**Format:**

```markdown
# Nagori — Short-Term Memory
**Session:** abc-123 | **Ended:** 2026-04-19 16:32 UTC | **Type:** auto

---

## Recent Conversation
[last 30 turns of user + assistant text]

---

## Tools Used
[Read]  src/auth/callback.ts
[Read]  src/api/social-login.ts
[Edit]  src/auth/callback.ts
[Bash]  npm test -- auth.test.ts
[Write] src/auth/auth.test.ts

---

## Git Changes
src/auth/callback.ts     | 15 ++++++++---
src/auth/auth.test.ts    | 23 ++++++++++++++++
2 files changed, 35 insertions(+), 3 deletions(-)
```

**Cross-machine write conflicts:** When two machines work on the same project and both
generate a SHORT_TERM.md, git push/pull may produce conflicts. Nagori uses last-writer-wins
semantics: `git pull --rebase` followed by overwriting. The file is regenerated from
the session transcript, so conflicts carry no meaningful information. If conflicts are
a real concern for a team, enable per-machine SHORT_TERM files via config (see §11).

### 4.7 On-Demand Capture

Triggered by the user at any point during a session:

```
"save a handoff"  /  "checkpoint"  /  `/handoff`
```

When triggered, **the agent writes SHORT_TERM.md directly** — no daemon, no LLM call. The agent is already the LLM, already in context, so quality is highest and cost is zero.

A timestamped copy is also saved to archive (see §4.8).

Multiple on-demand captures within the same session are supported. Each creates its own archive entry; `SHORT_TERM.md` reflects the latest.

### 4.7.1 Skip Capture (One-Off Sessions)

Some sessions are intentional one-offs — a quick investigation, a throwaway experiment —
where the user knows upfront they will never need to resume. Auto-capture for these
sessions wastes resources and pollutes the archive.

**Trigger:**
```
"skip handoff"  /  "no handoff"  /  `/nagori skip`
```

**What happens:**
1. The agent shells out to the nagori CLI:
   ```bash
   nagori skip-session --cwd .
   ```
   The CLI finds the active registry entry for the current working directory (scans
   `active` map for a matching `project_dir`), acquires `registry.lock` flock, updates the
   entry atomically (tmpfile + `os.rename`), then releases the lock. The agent never touches
   `registry.json` directly.
2. The agent confirms: *"Got it — this session won't be captured. Session: abc-123."*
3. When the process dies, the daemon sees `skip_capture = true` → removes the entry
   from `active` without moving it to `pending_summary`. No summarization, no archive entry.

> **Why `--cwd`, not `--pid $$`:** When a skill shells out to bash, `$$` is the subshell's
> PID — not the Claude Code process PID. The agent cannot access its own process PID.
> `--cwd .` is unambiguous: there is typically one active session per project directory.
> In the rare case of multiple concurrent sessions in the same directory, the most recently
> registered entry is affected (documented limitation).
>
> **Why CLI, not direct write:** The agent writing `registry.json` directly would bypass the
> `registry.lock` flock protocol defined in §4.1, risking torn writes. All registry mutations
> must go through the nagori CLI.

**Re-enabling:**
If the user changes their mind mid-session:
```
"resume handoff"  /  `/nagori capture`
```
The agent shells out to:
```bash
nagori capture-session --cwd .
```
The CLI acquires flock, sets `skip_capture = false`, writes atomically. Auto-capture resumes
normally.

**Interaction with on-demand capture:**
`/nagori skip` only suppresses *auto-capture* (daemon-triggered). The user can still
run `/handoff` manually at any point — that always works regardless of the skip flag.

**Registry entry when skip is set:**
```json
{
  "pid": 38291,
  "session_id": "abc-123",
  "skip_capture": true,
  ...
}
```

### 4.8 Archive

Historical snapshots of completed sessions and checkpoints.

**Structure:**

```
.claude/context/
  SHORT_TERM.md                              ← latest (always current)
  registry.json                              ← daemon state (gitignored)
  registry.lock                              ← concurrency lock (gitignored)
  archive/
    sessions/
      2026-04-19T1130-abc123-auth-done.md    ← on-demand checkpoint
      2026-04-19T1400-abc123-pre-ui.md       ← on-demand checkpoint
      2026-04-19T1632-abc123.md              ← auto (session end)
      2026-04-20T1205-def456.md              ← auto (session end)
    weekly/                                  ← future: weekly rollup
    monthly/                                 ← future: monthly rollup
    historical/                              ← future: long-term distillation
```

**Naming convention:**
- Auto (session end): `<ISO-timestamp>-<session-id-short>.md`
- On-demand with label: `<ISO-timestamp>-<session-id-short>-<label>.md`

### 4.9 Context Injection

#### Injection modes

The default injection mode is `"notice"` — a lightweight one-liner instead of the full
file. This is the right default because:

- **Multi-session workflows:** When multiple sessions run concurrently, SHORT_TERM.md
  reflects only the *last completed session*. Blindly injecting it into a new session
  could load the wrong context (e.g., starting a new auth session that gets injected with
  UI session context). The notice mode informs without assuming.
- **Unrelated new sessions:** Users who start a session for a different task don't want
  stale context from the last session filling their context window.

The three modes (configured via `auto_inject_mode`):

| Mode | Behavior |
|---|---|
| `"notice"` | **Default.** Injects one line: `📌 Handoff available: <label> (<age>). Run 'nagori load' to resume, or 'nagori list' for recent sessions.` |
| `"full"` | Injects entire SHORT_TERM.md content. Good for single sequential session workflows. |
| `"off"` | No injection. User loads context entirely manually. |

#### Hook logic (all modes)

```
SHORT_TERM.md exists?
  → parse **Ended:** field from header
  → age = now - ended_at
  → age >= ttl? → skip (stale, no injection)
  → mode == "notice"? → inject one-line notice
  → mode == "full"?   → inject full file content
  → mode == "off"?    → skip
```

**Why parse `Ended:` instead of filesystem mtime:**
`git pull`, `git checkout`, and `git rebase` all update mtime on touched files.
A 3-day-old `SHORT_TERM.md` just synced from another machine would have a fresh mtime
and be injected as "recent" when it isn't. The `**Ended:** 2026-04-19 16:32 UTC` header
field is written by nagori at generation time and is reliable regardless of how the
file arrived on disk.

#### `nagori list` and `nagori load`

For explicit context loading, two commands are available (as a skill and/or CLI):

**`nagori list`** — shows recent sessions from archive with summaries:
```
[1] 2026-04-19 16:32  abc-123  auth-refactor   — Edit src/auth/callback.ts (+35 lines)
[2] 2026-04-19 14:10  def-456  ui-redesign     — Edit src/components/Nav.tsx (+120 lines)
[3] 2026-04-18 09:00  xyz-789  api-cleanup     — Bash: npm test
```

**`nagori load [n|session-id|label]`** — reads the specified archive entry into context.
If no argument is given, loads SHORT_TERM.md (latest). The agent confirms what was loaded.

This workflow works regardless of how many concurrent sessions were running — the user
picks exactly the session they want to resume.

---

## 5. Trigger Summary

### Claude Code (Phase 1 — full support)

| Trigger | Executed By | LLM Cost | Quality |
|---|---|---|---|
| User says "save handoff" / `/handoff` | Agent writes directly | Zero | ⭐⭐⭐ |
| `/clear` or `/new` within session | Stop hook detects session change → daemon resumes + summarizes | One call (`haiku` recommended) | ⭐⭐⭐ |
| Session ends (process death) | Daemon detects via `kill -0` → resumes session + summarizes | One call (`haiku` recommended) | ⭐⭐⭐ |
| User says `/nagori skip` | Agent sets `skip_capture = true` in registry | Zero | — (no capture) |
| Next session starts | UserPromptSubmit hook injects SHORT_TERM.md notice (if fresh) | Zero | Uses previous capture |

### OpenCode (Phase 1 — full support)

| Trigger | Executed By | LLM Cost | Quality |
|---|---|---|---|
| User says "save handoff" / `/handoff` | Agent writes directly | Zero | ⭐⭐⭐ |
| Session ends (process death) | Daemon: `kill -0` → SQLite lookup → `opencode run --session <id>` | One call (OpenCode's model) | ⭐⭐⭐ |
| User says `/nagori skip` | Agent sets `skip_capture = true` in registry | Zero | — (no capture) |
| Next session starts | `experimental.chat.system.transform` plugin injects notice | Zero | Uses previous capture |

> Both tools use the same "resume session → LLM writes summary" pattern. Claude Code uses
> `claude --resume <id> --print --bare --no-session-persistence --model haiku --max-budget-usd 0.30`.
> OpenCode uses `opencode run --session <id>`. Quality is always ⭐⭐⭐ with zero
> dependency on internal storage format.

---

## 6. LLM Summary vs Template Extraction

Nagori works in two modes depending on whether an API key is available at daemon startup:

| Mode | Trigger | Output Quality | API Key Required |
|---|---|---|---|
| **LLM mode** | Daemon has `ANTHROPIC_API_KEY` at startup | High — coherent summary with next steps | Yes |
| **Template mode** | No API key | Good — structured raw data | No |

Template mode is not a fallback — it is intentionally useful. Raw conversation + tool log + git stat gives the next agent enough to immediately understand context. The LLM mode adds concise synthesis and explicit next-step recommendations.

On-demand capture always uses LLM mode (the agent is the LLM).

---

## 7. Relationship to Tamago Memory

Nagori complements, not replaces, tamago's existing `MEMORY.md` system.

```
MEMORY.md (long-term)            SHORT_TERM.md (short-term)
────────────────────             ─────────────────────────────
Who the user is                  What's being worked on right now
User preferences                 Recent decisions and context
Feedback and patterns            Files touched, commands run
Cross-project                    Project-scoped
Written manually by agent        Generated automatically
Permanent                        Expires / gets archived
```

Information flows one way: if something in SHORT_TERM.md is worth preserving permanently (e.g., an architectural decision), the agent can manually promote it into a MEMORY.md topic file.

---

## 8. Cross-Machine Sync

`SHORT_TERM.md` and `archive/` are plain files inside the project directory. They are git-tracked and sync via the same mechanism as tamago's memory:

```
git pull --rebase   (before each session)
git push            (after SHORT_TERM.md changes)
```

`registry.json` and `registry.lock` are **gitignored** — machine-local state that must not sync.

No additional infrastructure needed. Machine A writes SHORT_TERM.md → git push → Machine B git pulls → next session has full context.

---

## 9. Supported Tools

| Tool | Session Storage | Phase 1 |
|---|---|---|
| Claude Code | `~/.claude/projects/*/*.jsonl` | Full (on-demand + auto-capture + injection) |
| OpenCode | `opencode.db` (SQLite) | Full (on-demand + auto-capture + injection) |

Additional tools can be supported by implementing the `SessionReader` interface.

### OpenCode — Phase 1 Design

**On-demand handoff (§4.7):** Identical to Claude Code. The agent writes `SHORT_TERM.md`
directly when the user says "save handoff" / `/handoff`.

**Auto-capture on session end:** When the OpenCode process dies, the daemon retrieves
the session ID from SQLite and resumes the session via `opencode run --session <id>` to
ask the LLM to write the summary. No transcript parsing needed — the LLM already has
the full conversation history. Quality is always ⭐⭐⭐. See §4.3 for the full flow.

```sql
-- Get session ID for the current project
SELECT id FROM session
WHERE directory = '<project_cwd>'
ORDER BY time_updated DESC
LIMIT 1;
```

If the session was deleted from SQLite, auto-capture is skipped gracefully. The
on-demand handoff is the safety net for this (unlikely) case.

**Context injection:** Via an OpenCode plugin using `experimental.chat.system.transform`,
which fires before every LLM call and pushes content into the system prompt array:

```typescript
// .opencode/plugins/nagori.ts  (installed by setup.py)
export default async () => ({
  "experimental.chat.system.transform": async (_input, output) => {
    const f = ".claude/context/SHORT_TERM.md"
    if (await fs.exists(f)) {
      const ended = parseEndedField(await fs.readFile(f, "utf8"))
      const age = Date.now() - ended.getTime()
      if (age < short_term_ttl_ms) output.system.push(content)
    }
  }
})
```

> ⚠️ `experimental.chat.system.transform` carries the `experimental.` prefix and
> may change without a semver bump. Nagori will pin to confirmed working versions.

---

## 10. Future: Memory Tiering

The archive structure is designed to support progressive consolidation:

```
sessions/  →  weekly/  →  monthly/  →  historical/
  (raw)         (digest)    (essence)    (distilled)
```

A weekly cron job consolidates the past week's session archives into a single `weekly/YYYY-WXX.md`. Monthly and historical tiers follow the same pattern, with each level using more aggressive LLM summarization.

This mirrors how human memory works: recent events are detailed, older events are abstracted into patterns and key decisions.

Implementation is deferred to a future version. The directory structure is reserved now.

---

## 11. Tamago Integration

`setup.py install` performs the following automatically:

1. Install nagori daemon and scripts to `~/.nagori/`
2. Register `launchd` plist (macOS) or `systemd` unit (Linux) for the daemon
3. Add Stop hook to `settings.json` (additive — preserves existing hooks):
   ```json
   { "type": "command", "command": "nagori update-registry" }
   ```
4. Add UserPromptSubmit hook to `settings.json` (additive):
   ```json
   { "type": "command", "command": "nagori inject-context" }
   ```
5. Initialize `.claude/context/` directory structure in the project
6. Add `.claude/context/registry.json` and `.claude/context/registry.lock` to `.gitignore`

**Hook installation is additive:** `setup.py` appends to existing hook arrays rather than
replacing them. This ensures nagori does not clobber tamago's existing memory-sync hooks
or any other hooks the user has configured.

No configuration required from the user. Nagori is active immediately after install.

**Optional config:**

| Path | Scope |
|---|---|
| `~/.nagori/config.json` | Per-user global defaults (installed by `setup.py`) |
| `<project>/.nagori/config.json` | Per-project overrides (takes precedence over global) |

```json
{
  "short_term_ttl_hours": 24,
  "conversation_turns": 30,
  "auto_inject_mode": "notice",
  "per_machine_short_term": false,
  "exclude_patterns": ["MY_SECRET_PREFIX_.*"]
}
```

`auto_inject_mode` controls how SHORT_TERM.md is surfaced at session start (see §4.9):
`"notice"` (default) / `"full"` (inject entire file) / `"off"` (disable).

`per_machine_short_term: true` writes `SHORT_TERM-<hostname>.md` instead of `SHORT_TERM.md`,
eliminating cross-machine write conflicts at the cost of requiring the user to specify which
machine's context to load when resuming.

---

## 12. Non-Goals

- Nagori does not replace long-term memory (MEMORY.md)
- Nagori does not store tool outputs or file contents (reproducible, high noise)
- Nagori does not provide cross-project memory (each project has its own context)
- Nagori does not require an LLM to function (template mode is a first-class option)
- Nagori does not replace version control (git is the source of truth for code)

---

## Appendix A: Empirical Verification (Claude Code)

Verified 2026-04-19 against Claude Code 2.1.114.

---

### A.1 Stop Hook Stdin Payload (source: official docs)

From `code.claude.com/docs/en/hooks`:
```json
{
  "session_id": "abc-123",
  "transcript_path": "/Users/.../.claude/projects/.../abc-123.jsonl",
  "cwd": "/Users/.../myproject",
  "permission_mode": "default",
  "hook_event_name": "Stop",
  "last_assistant_message": "..."
}
```

> ⚠️ **Docs-sourced, not directly probed.** The Stop hook probe script was written and
> confirmed functional (manual execution works), but `settings.json` is not hot-reloaded
> mid-session — the hook did not fire during the probe attempt. The payload structure
> matches the official documentation and is consistent with the `$CODEX_COMPANION_SESSION_ID`
> env var evidence below.

---

### A.2 Environment Variable (empirically verified)

`$CODEX_COMPANION_SESSION_ID` is set in all Claude Code shell environments (Bash tool +
hooks). Value matches the JSONL filename exactly. Verified by running `env | grep CODEX`
from a Bash tool invocation.

Available as a secondary source if stdin parsing fails.

---

### A.3 JSONL Path Derivation (empirically verified — backup only)

```
project_hash = project_path.replace('/', '-')   # leading / → leading -
jsonl_path   = ~/.claude/projects/<hash>/<session_id>.jsonl
```
Verified: `/Users/alice/workspace/assistant` → `-Users-alice-workspace-assistant` ✓

This derivation is a backup. Since `transcript_path` is provided directly in the Stop
hook stdin, path derivation is not needed in normal operation.

---

### A.4 Session Resume Behavior (empirically verified)

`claude -c` and `claude -r` **reuse the same session_id** and **append to the same JSONL
file**. Verified by inspecting JSONL files in
`~/.claude/projects/-Users-alice-workspace-assistant/`:

- Session `ff2ad4cd-34f2-4cec-a415-37e7177859b1`: **13 `agent-setting` entries**, all
  with the same `sessionId` — this is a single logical session resumed multiple times.
- Current session `3c314a21-a887-4875-9f18-57f04fcfbe09`: **33 `agent-setting` entries**,
  same pattern.

Each `claude -c` invocation writes a new `agent-setting` header into the existing JSONL
file without creating a new file or changing the session_id.

**Implication for nagori:** The Stop hook always sees the same session_id throughout
a resumed session. The registry entry simply accumulates `last_seen` updates. No special
resume detection is needed.
