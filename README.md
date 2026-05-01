# nagori

> **名残（なごり）** — the lingering traces left behind after something has passed.

<p align="center">
  <img src="docs/assets/nagori-banner.png" alt="nagori — session memory courier" width="480">
</p>

Nagori gives your AI coding sessions a memory. When a Claude Code or OpenCode session ends, everything disappears — context, decisions, what was next. Nagori captures that, so the next session starts with full context instead of cold.

---

## How it works

```
Session ends  →  daemon detects PID dead
              →  calls claude --resume to generate summary
              →  writes ~/.nagori/sessions/<project>/SHORT_TERM.md

Next session  →  inject hook fires on first message
              →  📌 Handoff available: auth-refactor (2h ago). Run `nagori load` to resume.
```

On-demand: run `/handoff` before closing to capture immediately, at highest quality.

---

## Install

```bash
git clone https://github.com/HammerMei/nagori
cd nagori
python3 install.py install
```

That's it. Nagori hooks into Claude Code globally — no per-project setup needed.

---

## Quick start

```bash
# Work in any project with Claude Code — nagori runs automatically.
# When your session ends, the daemon captures a summary.

# Next session: you'll see a notice like:
# 📌 Handoff available: auth-refactor (2h ago). Run `nagori load` to resume.

nagori load              # read the latest summary
nagori list              # list recent sessions for this project
nagori search oauth      # search session history by keyword
nagori help              # full command cheat sheet
```

---

## Key commands

### Browsing sessions

```bash
nagori list                      # recent sessions (significant only)
nagori list --include-trivial    # include short/trivial sessions
nagori list --all                # across all projects
nagori list --limit 50           # show more
nagori load                      # print latest handoff (SHORT_TERM.md)
nagori load 2                    # load 2nd most recent session
nagori load auth-refactor        # load by label substring
nagori load abc123               # load by session ID prefix
```

### Searching

```bash
nagori search "oauth callback"   # search this project
nagori search auth --all         # search across all projects
nagori search token --project api  # search a specific project
```

### Session control

```bash
nagori name-session fix auth bug # set a custom label for this session
nagori skip-session              # don't summarize this session
nagori capture-session           # re-enable capture
nagori status                    # show active sessions for this project
```

### On-demand capture (Claude Code skills)

```
/handoff                         # save a handoff now
/handoff auth refactor done      # save with a label
/nagori load                     # load latest handoff
/nagori list                     # list recent sessions
/nagori search <query>           # search sessions
/nagori skip                     # skip capture for this session
```

### Daemon

```bash
nagori daemon start              # start in background
nagori daemon stop               # stop
nagori daemon restart            # restart
nagori daemon status             # show daemon status
```

### Sync (optional)

```bash
nagori sync setup --remote git@github.com:you/sessions.git  # first machine
nagori sync clone --remote git@github.com:you/sessions.git  # other machines
nagori sync status               # show sync config + recent failures
nagori sync suppress 24h         # silence failure warnings temporarily
nagori sync disable              # turn off sync
```

---

## Configuration

| Location | Scope |
|----------|-------|
| `~/.nagori/config.json` | Global |
| `<project>/.nagori/config.json` | Per-project override |

```json
{
  "claude_summarization_model": "haiku",
  "opencode_summarization_model": "claude-sonnet-4-5",
  "min_transcript_size_bytes": 5000,
  "auto_inject_mode": "notice",
  "short_term_ttl_hours": 24,
  "project_base_dirs": ["~/workspace"],
  "ignore_project_patterns": ["~/scratch/*"],
  "dlq_ttl_days": 7
}
```

| Key | Default | Description |
|-----|---------|-------------|
| `claude_summarization_model` | `"haiku"` | Model used for Claude Code summarization |
| `opencode_summarization_model` | _(none)_ | Model for OpenCode summarization; uses OpenCode default if unset |
| `min_transcript_size_bytes` | `0` | Skip summarization for sessions smaller than this (0 = disabled). Recommended: `5000` |
| `auto_inject_mode` | `"notice"` | `"notice"` / `"full"` / `"off"` |
| `short_term_ttl_hours` | `24` | Max age for handoff injection |
| `project_base_dirs` | `[]` | Base dirs for clean project IDs |
| `ignore_project_patterns` | `[]` | Glob patterns — matched projects not tracked |
| `dlq_ttl_days` | `7` | Days to retain failed summaries before pruning |

### Opt out a project

```json
// <project>/.nagori/config.json
{ "nagori_enabled": false }
```

---

## Data location

All data lives in `~/.nagori/` — nothing written to your project repos.

```
~/.nagori/
├── config.json
├── daemon.pid
├── sessions/
│   └── <project-id>/
│       ├── SHORT_TERM.md        ← latest session summary
│       └── archive/             ← timestamped past sessions (.md)
└── state/
    └── <project-id>/
        └── registry.json        ← active PIDs + pending queue (machine-local)
```

---

## Significance filtering

Each summary includes a **Significant** field set by the LLM. Sessions judged as meaningful (code changes, decisions made, promises, new participants) are shown by default. Trivial sessions (brief greetings, quick tests) are hidden.

```bash
nagori list                   # significant sessions only (default)
nagori list --include-trivial # show everything
```

---

## Requirements

- Python 3.9+
- Claude Code (`claude` CLI) for auto-capture
- OpenCode (`opencode`) — also supported

---

## Docs

- [Internals](docs/internals.md) — architecture, component walkthrough, design decisions
- [Sync](docs/sync.md) — git-based session sync across machines
