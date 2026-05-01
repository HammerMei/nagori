# Nagori Sync

Nagori can sync your session history across machines using a git remote. Once configured, sessions are pushed automatically after each summarization and pulled before each injection.

---

## Setup

### First machine

```bash
# Create a private repo (GitHub, GitLab, your own server — any git remote works)
nagori sync setup --remote git@github.com:you/nagori-sessions.git
```

This:
1. Initializes `~/.nagori/sessions/` as a git repo
2. Commits existing sessions
3. Pushes to the remote
4. Enables sync in `~/.nagori/config.json`

### Second machine (and beyond)

```bash
nagori sync clone --remote git@github.com:you/nagori-sessions.git
```

This clones the remote into `~/.nagori/sessions/`. If sessions already exist locally, they're backed up to `~/.nagori/sessions.bak` first.

---

## How it works

**After each summarization (daemon):**
1. `git add -A` + commit (if there are new files)
2. `git pull --rebase` (integrate remote changes first)
3. `git push`

On success → clears the failure log.
On failure → records the error, keeps trying next session.

**Before each session injection (inject hook):**
1. `git pull --rebase` — ensures the latest sessions from other machines are available

---

## Failure handling

Sync failures (network down, conflicts, auth issues) are recorded in `~/.nagori/sync_failures.json`. At the start of each new session, if failures exist and warnings are not suppressed, you'll see:

```
📌 Handoff available: auth-refactor (2h ago). Run `nagori load` to resume.
⚠️  nagori sync: 3 recent failure(s). Last: push failed: authentication required.
     Run `nagori sync status` or `nagori sync suppress 24h` to silence.
```

The warning appears **once per session** (the inject hook fires only on the first user message). It keeps appearing each new session until the underlying issue is fixed — this is intentional, to prevent silent data loss.

### Suppressing warnings temporarily

```bash
# I know the network is down — stop nagging me for 24 hours
nagori sync suppress 24h

# I'll be offline for a week
nagori sync suppress 7d

# Back online — resume warnings now
nagori sync unsuppress
```

Suppression only silences the warnings. Sync will still be attempted (and fail silently) until you fix the underlying issue.

### Disabling sync entirely

```bash
nagori sync disable     # stops push/pull; sessions still captured locally
nagori sync enable      # re-enable when ready
```

---

## Commands

```bash
nagori sync setup --remote <url>    # initialize and push (first machine)
nagori sync clone --remote <url>    # clone from remote (other machines)
nagori sync enable                  # re-enable after disable
nagori sync disable                 # stop syncing (sessions still captured locally)
nagori sync suppress <duration>     # suppress failure warnings (24h, 7d, 30m)
nagori sync unsuppress              # clear suppression
nagori sync status                  # show config + recent failures
```

### `nagori sync status` output

```
Sync: enabled — remote: git@github.com:you/nagori-sessions.git
No recent failures.
```

Or, when things have been failing:

```
Sync: enabled — remote: git@github.com:you/nagori-sessions.git
Warnings suppressed until: 2026-04-24 10:00 UTC

Recent failures (3):
  [2026-04-23 08:14] push: error: failed to push some refs...
  [2026-04-23 06:30] push: error: failed to push some refs...
  [2026-04-23 04:15] pull: fatal: unable to access 'https://...': Could not resolve host
```

---

## Config

Sync settings live in `~/.nagori/config.json`:

| Key | Type | Description |
|-----|------|-------------|
| `sync_enabled` | bool | Whether sync is active (default: `false`) |
| `sync_remote` | string | Git remote URL (set by `setup` / `clone`) |
| `sync_suppress_until` | string | ISO-8601 timestamp; suppress warnings until this time |

`nagori sync setup` and `nagori sync clone` set these automatically.

---

## Troubleshooting

### Auth failures (SSH)

Make sure the machine's SSH key is added to the remote (GitHub / GitLab / your server).

```bash
ssh -T git@github.com    # test SSH auth
```

### Merge conflicts

Conflicts happen if two machines summarize sessions concurrently and produce conflicting changes to `SHORT_TERM.md`. Resolution:

```bash
cd ~/.nagori/sessions
git status                # see the conflict
git checkout --theirs SHORT_TERM.md   # take the remote version
git add SHORT_TERM.md
git rebase --continue
```

Then run `nagori sync status` to confirm the failure log clears on next sync.

### Remote down

If the remote is temporarily down, suppress warnings until it's back:

```bash
nagori sync suppress 24h
```

Nagori will keep retrying on each session end. The suppression only silences the terminal notice.
