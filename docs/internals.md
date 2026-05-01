# Nagori — Internals

This document covers how nagori works under the hood: architecture, component walkthrough, data structures, and design decisions. For user-facing docs, see the [README](../README.md).

---

## Table of Contents

1. [Directory structure](#directory-structure)
2. [Project ID](#project-id)
3. [Session lifecycle](#session-lifecycle)
4. [Component walkthrough](#component-walkthrough)
5. [Key data structures](#key-data-structures)
6. [CLI reference](#cli-reference)
7. [Configuration reference](#configuration-reference)
8. [Design decisions](#design-decisions)

---

## Directory structure

All nagori data lives under `~/.nagori/` — completely separate from project repos.

```
~/.nagori/
├── config.json                          # Global config
├── projects.json                        # Daemon discovery index
├── daemon.pid                           # Singleton lock
├── sync_failures.json                   # Recent sync failure log
│
├── state/
│   └── <project-id>/
│       ├── registry.json                # Active/pending session state (machine-local)
│       ├── registry.lock                # flock guard
│       └── .injected-<session_id>       # Injection marker (once per session)
│
└── sessions/
    └── <project-id>/
        ├── SHORT_TERM.md                # Latest completed session summary
        └── archive/
            ├── 2026-04-19T1430-abc123-auth-done.md    # auto-capture (daemon)
            └── 2026-04-19T1600-abc123-handoff.md      # on-demand (/handoff)

<project>/
└── .nagori/
    └── config.json                      # Per-project overrides (optional)
```

**Why `~/.nagori/` and not inside the project?**
- Registry holds machine-local PIDs — meaningless on other machines
- Sessions should survive `git clone` and project re-clones
- Cross-project search requires a central index
- Keeps project repos clean (no accidental commits of agent state)

---

## Project ID

Every project gets a **project ID** used as its `state/` and `sessions/` directory key.

**Resolution priority:**

1. `<project>/.nagori/config.json` → `"project_id": "my-name"` (explicit override)
2. `project_base_dirs` in global config — if project is under a configured base dir, uses relative path
3. `basename` of the project directory
4. Full path slug (ultimate fallback)

**Examples** with `project_base_dirs: ["~/workspace"]`:

| Project path | ID |
|---|---|
| `~/workspace/nagori` | `nagori` |
| `~/workspace/client/api` | `client/api` |
| `~/personal/blog` | `personal-blog` (full slug — not under base dir) |

**Why basename by default?** Short, readable, matches what developers think of as the project name. Collision risk is low for typical workspaces. For collision-prone setups, `project_base_dirs` disambiguates automatically.

---

## Session lifecycle

```
┌─────────────────────────────────────────────────────────────┐
│  USER STARTS CLAUDE CODE                                     │
│  Every response → Stop hook fires → registry updated        │
│                                                              │
│  hook_stop.py runs after every assistant response:          │
│    1. Find project root (walk up to find .claude/)           │
│    2. is_project_enabled() — opt-out guard                   │
│    3. Determine agent PID (parent process, not hook PID)     │
│    4. upsert_active(project, pid, session_id, ...)           │
│    5. Add project to ~/.nagori/projects.json                 │
└────────────────────────────┬────────────────────────────────┘
                             │
         daemon polls every 30 seconds
                             │
┌────────────────────────────▼────────────────────────────────┐
│  DAEMON DETECTS SESSION END                                  │
│                                                              │
│  daemon.py polls ~/.nagori/projects.json:                    │
│    For each active[pid] entry:                               │
│      kill -0 <pid>   → still alive? skip                     │
│      ps name check   → PID recycled by OS? → treat as dead  │
│      → dead: mark_dead() → moves to pending_summary         │
└────────────────────────────┬────────────────────────────────┘
                             │
┌────────────────────────────▼────────────────────────────────┐
│  SUMMARIZATION                                               │
│                                                              │
│  daemon._summarize():                                        │
│    mark_summarizing(session_id)   ← recursion guard          │
│    claude --resume <session_id> --print <NAGORI_PROMPT>      │
│    LLM writes SHORT_TERM.md content to stdout                │
│    daemon writes → ~/.nagori/sessions/<id>/SHORT_TERM.md     │
│    daemon copies → ~/.nagori/sessions/<id>/archive/          │
│    sync_push()  → git pull --rebase + push (if configured)   │
│    unmark_summarizing(session_id)                            │
└────────────────────────────┬────────────────────────────────┘
                             │
┌────────────────────────────▼────────────────────────────────┐
│  NEXT SESSION STARTS                                         │
│                                                              │
│  UserPromptSubmit hook fires on first user message:          │
│    sync_pull()  → git pull (if configured)                   │
│    hook_inject.py checks SHORT_TERM.md age                   │
│    mode == "notice" → 📌 one-liner to terminal + context     │
│    mode == "full"   → injects full file into context         │
│    marks session as injected → skips on subsequent prompts   │
└─────────────────────────────────────────────────────────────┘
```

**On-demand capture** (`/handoff`) bypasses this pipeline — the agent writes `SHORT_TERM.md` directly with no daemon involvement. Highest quality, zero latency.

---

## Component walkthrough

### `nagori/hook_stop.py` — Stop Hook

Runs after every Claude Code response (the `Stop` hook event).

```python
# 1. Opt-out check — three conditions in order:
#    a. ~/.nagori/ exists (nagori installed)
#    b. project not opted out via nagori_enabled: false
#    c. project doesn't match ignore_project_patterns
if not is_project_enabled(project):
    return 0

# 2. Parent PID — all responses in a session share one registry entry
pid = _agent_pid()   # getppid() + ps name check; fallback to getpid()

# 3. Registry write — always delegates, never touches JSON directly
upsert_active(project=project, pid=pid, session_id=session_id, ...)

# 4. Global project index — tells daemon which projects to poll
_update_projects_index(project)   # ~/.nagori/projects.json
```

**Why parent PID?** Each Stop hook fires in a new subprocess. Using `getpid()` would create one registry entry per response, causing the daemon to queue one summarization per message. The agent's PID (`getppid()`) means all responses in a session share one entry.

---

### `nagori/hook_inject.py` — UserPromptSubmit Hook

Fires before the first user message of each session.

```python
# 1. Opt-out check
if not is_project_enabled(project): return 0

# 2. Only inject once per session
if _already_injected(project, session_id): return 0

# 3. Pull latest sessions from remote (if sync configured)
if is_sync_active():
    sync_pull()  # failure recorded but does not block injection

# 4. Check SHORT_TERM.md age — skip if stale
if age_s > ttl_s: return 0

# 5. Build notice, append sync failure warning if needed
notice = "📌 Handoff available: {label} ({age}). Run `nagori load` to resume."
if get_recent_failures() and not is_sync_suppressed():
    notice += "\n⚠️  nagori sync: N recent failure(s). ..."

# 6. Emit injection JSON
print(json.dumps({"systemMessage": notice, "hookSpecificOutput": {...}}))
```

**Injection modes:**
- `"notice"` (default): one-liner surfaced to user + injected into context
- `"full"`: entire `SHORT_TERM.md` injected automatically
- `"off"`: no injection

**Marker files:** `~/.nagori/state/<project-id>/.injected-<session_id>` — created after first injection, prevents repeat notifications in the same session.

---

### `nagori/registry.py` — Session Registry

Central source of truth for active sessions. **All registry writes go through this module.**

**Location:** `~/.nagori/state/<project-id>/registry.json`

**Thread safety:** every write acquires `flock(LOCK_EX)` + atomic `tmpfile → os.rename`.

| Function | What it does |
|----------|-------------|
| `upsert_active(pid, session_id, ...)` | Heartbeat on same session; rotates if session_id changed |
| `mark_dead(pid)` | Move `active[pid]` → `pending_summary` |
| `pop_pending()` | Dequeue one item from `pending_summary` |
| `push_pending(item)` | Re-queue on failure |
| `move_to_failed(item)` | Dead-letter queue after MAX_RETRIES |
| `mark_summarizing(session_id)` | Block re-registration during summarization |
| `set_skip_capture(cwd, value)` | Toggle `skip_capture` flag |

**Deduplication:** `_already_pending()` prevents queueing the same session twice. `mark_summarizing` prevents `claude --resume` from triggering a new registration (infinite recursion guard).

---

### `nagori/daemon.py` — Process Monitor

**Singleton:** writes `~/.nagori/daemon.pid`; exits if another instance is already running.

**Poll loop (every 30s):**
```
For each project in ~/.nagori/projects.json:
  _dedup_active(project)          ← collapse duplicate PID entries
  For each active[pid]:
    _is_dead(pid, tool)?  → mark_dead(pid) if so
  For each pending_summary:
    _summarize(project, item)
```

**`_is_dead(pid, tool)` — two-stage check:**
1. `os.kill(pid, 0)` — `ProcessLookupError` → dead; no error → alive
2. `ps` name check — catches OS PID recycling (macOS recycles PIDs aggressively)

**`_summarize()` flow:**
```bash
claude \
  --resume <session_id> \
  --print "<NAGORI_PROMPT>" \
  --permission-mode bypassPermissions \
  --no-session-persistence \
  --model haiku \
  --max-budget-usd 0.30
```
Output → `SHORT_TERM.md` + archive copy → `sync_push()` if sync configured.

Retry logic: `retry_count` increments on failure; after `MAX_RETRIES = 3`, item moves to `pending_summary_failed` (dead-letter queue).

**`NAGORI_PROMPT`** is embedded inline because `claude --resume` doesn't load `CLAUDE.md`. The LLM needs the full output template in the prompt itself.

**Startup cleanup:** clears stale `summarizing[]` entries left by a previously crashed daemon.

---

### `nagori/sync.py` — Git Sync

Manages pushing/pulling `~/.nagori/sessions/` to a git remote.

| Function | What it does |
|----------|-------------|
| `is_sync_active()` | enabled + remote configured + not suppressed |
| `sync_push()` | `add -A → commit → pull --rebase → push` |
| `sync_pull()` | `pull --rebase` (silent no-op if not a git repo) |
| `record_sync_failure(error)` | Append to `sync_failures.json` |
| `clear_sync_failures()` | Called after successful push |
| `get_recent_failures()` | Read recent failures for inject hook warning |
| `suppress_warnings(duration)` | Write `sync_suppress_until` timestamp |
| `setup_sync(remote)` | Init sessions/ as git repo + push |
| `clone_sync(remote)` | Clone remote into sessions/ |

See [docs/sync.md](sync.md) for setup and usage.

---

### `nagori/archive.py` — Archive Listing

| Function | What it does |
|----------|-------------|
| `list_sessions(project, limit, all_projects, project_id)` | Parse archive, return `SessionEntry` list newest-first |
| `format_list(entries, project, show_project)` | Human-readable output |
| `resolve_session(entries, selector)` | Resolve index / ID prefix / label to entry |

**`resolve_session` priority:** numeric index → session ID prefix → label substring (most recent wins).

**Cross-project:** `--all` scans all `~/.nagori/sessions/*/archive/`; `--project <id>` targets one project. When active, load hints include `--project <id>`.

---

### `nagori/utils.py` — Shared Utilities

```python
NAGORI_ROOT = Path.home() / ".nagori"     # patchable for test isolation

nagori_state_dir(project_id)              # ~/.nagori/state/<id>/
nagori_sessions_dir(project_id)           # ~/.nagori/sessions/<id>/
resolve_project_id(project)               # priority chain → str
load_global_config()                      # ~/.nagori/config.json
load_project_config(project)              # <project>/.nagori/config.json
is_project_enabled(project)               # opt-out check
slugify(text)                             # "My Project" → "my-project"
parse_field(content, field_name)          # extract **Field:** from markdown
parse_ended_at(content)                   # parse **Ended:** → datetime
format_age(age_s)                         # "2h ago", "5m ago"
```

**Test isolation:** `NAGORI_ROOT` is a module-level constant, patchable via `mock.patch`. `tests/conftest.py` has an autouse fixture that redirects all tests to `tmp_path/.nagori-home`.

---

## Key data structures

### `registry.json` (`~/.nagori/state/<project-id>/registry.json`)

Machine-local PID state — never synced.

```json
{
  "active": {
    "38291": {
      "pid": 38291,
      "session_id": "abc-123",
      "transcript_path": "/Users/.../.claude/projects/.../abc-123.jsonl",
      "project": "/Users/alice/workspace/myproject",
      "tool": "claude-code",
      "started_at": "2026-04-19T09:00:00Z",
      "last_seen": "2026-04-19T14:30:00Z",
      "skip_capture": false
    }
  },
  "pending_summary": [...],
  "summarizing": [],
  "pending_summary_failed": []
}
```

### `SHORT_TERM.md` (`~/.nagori/sessions/<project-id>/SHORT_TERM.md`)

```markdown
# Nagori — Short-Term Memory
**Session:** abc-123 | **Ended:** 2026-04-19T16:32:00Z | **Type:** auto | **Label:** auth refactor done

---

## Recent Conversation
- Investigated OAuth callback handler, found missing state validation
- Fixed token expiry logic in src/auth/callback.ts

---

## Tools Used
[Edit]  src/auth/callback.ts
[Bash]  npm test -- auth.test.ts

---

## Git Changes
src/auth/callback.ts  | 15 +++++++++--

---

## Next Steps
- Run full auth test suite
- Review PR feedback
```

### `~/.nagori/projects.json`

```json
["/Users/alice/workspace/myproject", "/Users/alice/workspace/nagori"]
```

Written atomically by the Stop hook. Tells the daemon which directories to poll.

---

## CLI reference

```bash
# Daemon
nagori daemon start/stop/restart/status
nagori daemon                    # foreground (for launchd/systemd)

# Sessions (this project)
nagori list [--limit N]
nagori load [selector]           # index, ID prefix, or label
nagori search <query>

# Cross-project
nagori list --all
nagori list --project <id>
nagori search <query> --all
nagori search <query> --project <id>

# Project info
nagori project-id [--sessions-dir] --cwd .

# Session control
nagori skip-session --cwd .
nagori capture-session --cwd .
nagori status --cwd .

# Sync
nagori sync setup/clone/enable/disable/suppress/unsuppress/status

# Hooks (called by Claude Code automatically)
echo '...' | nagori stop-hook
echo '...' | nagori inject-hook
```

---

## Configuration reference

| Key | Scope | Default | Description |
|-----|-------|---------|-------------|
| `short_term_ttl_hours` | global/project | `24` | Max age for handoff injection |
| `conversation_turns` | global/project | `30` | Max turns in LLM summary prompt |
| `auto_inject_mode` | global/project | `"notice"` | `"notice"` / `"full"` / `"off"` |
| `project_base_dirs` | global | `[]` | Base dirs for project ID resolution |
| `ignore_project_patterns` | global | `[]` | Glob patterns — matched projects not tracked |
| `sync_enabled` | global | `false` | Enable git sync |
| `sync_remote` | global | — | Git remote URL |
| `sync_suppress_until` | global | — | ISO timestamp; suppress failure warnings until |
| `nagori_enabled` | project | `true` | Set `false` to opt out |
| `project_id` | project | _(derived)_ | Override project ID |

---

## Design decisions

### Opt-out instead of opt-in

Before Phase 2, session data lived in `.claude/context/` inside the project repo — opt-in was sensible to avoid polluting git. Once all data moved to `~/.nagori/`, there's no project-level footprint. The correct default became: track everything, only skip when told not to.

### Why `~/.nagori/` instead of per-project

1. Registry holds machine-local PIDs — meaningless on other machines
2. Sessions should survive `git clone`
3. Cross-project search requires a central index

### Why basename as default project ID

Short, readable, matches the developer's mental model. Most workspaces have uniquely named projects. For collision-prone setups, `project_base_dirs` provides automatic disambiguation without per-project config.

### Why daemon instead of just using the Stop hook

The Stop hook fires after every response — wrong place for heavy LLM work. The daemon decouples detection (hook) from summarization (daemon), handles retries without touching agent latency, and is the natural place for sync operations.

### Why `kill -0` + process name check

macOS recycles PIDs aggressively. `kill -0` alone would report a recycled process as alive. The `ps` name check catches PID reuse — if the new process isn't `claude` or `opencode`, we treat the original as dead.

### Why use the LLM to write the summary

Template extraction (parsing JSONL directly) is cheap but low quality — raw conversation dumps without synthesis. `claude --resume` lets the LLM read its own history and produce a coherent summary. No transcript parsing, no format dependency, always high quality.

### Why embed `NAGORI_PROMPT` inline in daemon.py

`claude --resume` doesn't load `CLAUDE.md`. The LLM starts fresh. The full output template must be in the prompt itself.

### Why flock + atomic rename

Stop hook (subprocess), daemon, and CLI can all write `registry.json` simultaneously. `flock` ensures one writer at a time; `os.rename` ensures no partial reads (POSIX rename is atomic).

### Why `nagori project-id --sessions-dir`

Skills and scripts need the sessions path without hardcoding `~/.nagori/sessions/<id>/`. Exposing it via CLI insulates them from future layout changes — logic in one place, all consumers call the command.

### Hook coordination with other tools

Both nagori and Tamago (or any other tool) register hooks in `.claude/settings.json`. All install scripts use **merge-aware writes**: read existing → deep-merge (append to hook lists, deduplicate) → atomic write. Idempotent and order-independent.
