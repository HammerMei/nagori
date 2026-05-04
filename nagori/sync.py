"""
nagori sync — git-based session sync across machines.

~/.nagori/sessions/ is a git repo with a configured remote.
The daemon pushes after each summarization; the inject hook pulls before reading.

Config keys (in ~/.nagori/config.json):
  sync_enabled        bool   — whether sync is active (default: false)
  sync_remote         str    — git remote URL (set by `nagori sync setup`)
  sync_suppress_until str    — ISO-8601 timestamp; if in future, suppress failure warnings
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# Maximum failure records to retain in sync_failures.json
MAX_FAILURES = 20


# ── Path helpers ──────────────────────────────────────────────────────────────


def _sessions_dir() -> Path:
    from nagori.utils import NAGORI_ROOT
    return NAGORI_ROOT / "sessions"


def _failures_path() -> Path:
    from nagori.utils import NAGORI_ROOT
    return NAGORI_ROOT / "sync_failures.json"


# ── Config helpers ────────────────────────────────────────────────────────────


def get_sync_config() -> dict:
    """Read sync-related keys from global config."""
    from nagori.utils import load_global_config
    cfg = load_global_config()
    return {
        "enabled": cfg.get("sync_enabled", False),
        "remote": cfg.get("sync_remote", None),
        "suppress_until": cfg.get("sync_suppress_until", None),
    }


def is_sync_active() -> bool:
    """Return True if sync is enabled, a remote is configured, and not suppressed."""
    cfg = get_sync_config()
    if not cfg["enabled"] or not cfg["remote"]:
        return False
    return not _is_suppressed(cfg.get("suppress_until"))


def is_sync_suppressed() -> bool:
    """Return True if failure warnings are suppressed (regardless of sync_enabled)."""
    cfg = get_sync_config()
    return _is_suppressed(cfg.get("suppress_until"))


def _is_suppressed(suppress_until: str | None) -> bool:
    if not suppress_until:
        return False
    try:
        until = datetime.fromisoformat(suppress_until)
        # Treat naive datetimes (no tzinfo) as UTC so comparison never raises TypeError.
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) < until
    except (ValueError, TypeError):
        return False


def _update_config(updates: dict) -> None:
    """Merge updates into ~/.nagori/config.json atomically."""
    from nagori.utils import NAGORI_ROOT, load_global_config
    config = load_global_config()
    config.update(updates)
    _write_json(NAGORI_ROOT / "config.json", config)


# ── Git operations ────────────────────────────────────────────────────────────


def sync_push() -> None:
    """Stage, commit, pull --rebase, then push ~/.nagori/sessions/. Raises on failure."""
    sessions = _sessions_dir()
    if not (sessions / ".git").exists():
        raise RuntimeError(
            f"{sessions} is not a git repo — run `nagori sync setup --remote <url>` first"
        )

    # Abort any leftover rebase from a previous failed sync before we start.
    _abort_rebase_if_needed(sessions)

    _git(["add", "-A"], sessions)

    status = _git(["status", "--porcelain"], sessions)
    if status.strip():
        _git(["commit", "-m", "nagori: sync sessions"], sessions)

    # Pull first to integrate remote changes before pushing.
    # On conflict, abort the rebase so the repo is left in a clean state,
    # then re-raise so the caller can record the failure.
    try:
        _git(["pull", "--rebase"], sessions)
    except RuntimeError:
        _abort_rebase_if_needed(sessions)
        raise

    _git(["push"], sessions)


def sync_pull() -> None:
    """Pull latest from remote. Silent no-op if sessions/ is not a git repo."""
    sessions = _sessions_dir()
    if not (sessions / ".git").exists():
        return
    _abort_rebase_if_needed(sessions)
    try:
        _git(["pull", "--rebase"], sessions)
    except RuntimeError:
        _abort_rebase_if_needed(sessions)
        raise


def _abort_rebase_if_needed(sessions: Path) -> None:
    """
    Abort an in-progress rebase in the sessions repo, if one exists.

    A rebase is in progress when git has left either a 'rebase-merge/' or
    'rebase-apply/' directory inside .git/.  This can happen when a previous
    sync_push / sync_pull raised mid-rebase.  We abort before the next sync
    attempt so that git add / commit / pull operate on a clean tree.
    """
    git_dir = sessions / ".git"
    in_progress = (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()
    if not in_progress:
        return
    try:
        _git(["rebase", "--abort"], sessions)
        logger.warning(
            "aborted in-progress rebase in sessions repo before sync; "
            "this may indicate a prior conflict — run `nagori sync status` to review"
        )
    except RuntimeError as exc:
        logger.warning("could not abort in-progress rebase: %s", exc)


def _git(args: list[str], cwd: Path) -> str:
    """Run a git command. Returns stdout. Raises RuntimeError on non-zero exit."""
    result = subprocess.run(
        ["git"] + args,
        cwd=cwd,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return result.stdout


# ── Failure tracking ──────────────────────────────────────────────────────────


def record_sync_failure(error: str, operation: str = "sync") -> None:
    """Append a sync failure record to ~/.nagori/sync_failures.json."""
    failures = _read_failures()
    failures.append({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "operation": operation,
        "error": error[:500],
    })
    _write_json(_failures_path(), failures[-MAX_FAILURES:])


def clear_sync_failures() -> None:
    """Clear all recorded failures (called after a successful sync)."""
    path = _failures_path()
    if path.exists():
        path.unlink()


def get_recent_failures(max_count: int = 5) -> list[dict]:
    """Return recent failures, newest-first."""
    failures = _read_failures()
    return list(reversed(failures[-max_count:]))


def _read_failures() -> list:
    path = _failures_path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


# ── Setup / clone ─────────────────────────────────────────────────────────────


def setup_sync(remote: str) -> None:
    """
    Initialize ~/.nagori/sessions/ as a git repo with the given remote and push.

    If sessions/ is already a git repo, the remote URL is updated.
    """
    sessions = _sessions_dir()
    sessions.mkdir(parents=True, exist_ok=True)

    if not (sessions / ".git").exists():
        _git(["init"], sessions)
        _git(["remote", "add", "origin", remote], sessions)
    else:
        try:
            _git(["remote", "set-url", "origin", remote], sessions)
        except RuntimeError:
            _git(["remote", "add", "origin", remote], sessions)

    _git(["add", "-A"], sessions)
    status = _git(["status", "--porcelain"], sessions)
    if status.strip():
        _git(["commit", "-m", "nagori: initial sessions"], sessions)

    _git(["push", "-u", "origin", "HEAD"], sessions)
    _update_config({"sync_enabled": True, "sync_remote": remote})


def clone_sync(remote: str) -> None:
    """
    Clone a remote sessions repo into ~/.nagori/sessions/.

    If sessions/ already contains data, it is backed up first.
    """
    from nagori.utils import NAGORI_ROOT
    sessions = _sessions_dir()

    if sessions.exists() and any(sessions.iterdir()):
        import shutil
        backup = NAGORI_ROOT / "sessions.bak"
        shutil.move(str(sessions), str(backup))
        print(f"Existing sessions backed up to {backup}")

    _git(["clone", remote, str(sessions)], NAGORI_ROOT)
    _update_config({"sync_enabled": True, "sync_remote": remote})


# ── Suppress / enable / disable ───────────────────────────────────────────────


def suppress_warnings(duration_str: str) -> datetime:
    """Suppress failure warnings for the given duration (e.g. '24h', '7d', '30m')."""
    until = _parse_duration(duration_str)
    _update_config({"sync_suppress_until": until.isoformat()})
    return until


def unsuppress_warnings() -> None:
    """Clear the suppress_until timestamp so warnings resume immediately."""
    from nagori.utils import load_global_config, NAGORI_ROOT
    config = load_global_config()
    config.pop("sync_suppress_until", None)
    _write_json(NAGORI_ROOT / "config.json", config)


def enable_sync() -> None:
    _update_config({"sync_enabled": True})


def disable_sync() -> None:
    _update_config({"sync_enabled": False})


def _parse_duration(s: str) -> datetime:
    """Parse '24h', '7d', '30m' into a future UTC datetime."""
    now = datetime.now(timezone.utc)
    s = s.strip().lower()
    if s.endswith("h"):
        return now + timedelta(hours=float(s[:-1]))
    if s.endswith("d"):
        return now + timedelta(days=float(s[:-1]))
    if s.endswith("m"):
        return now + timedelta(minutes=float(s[:-1]))
    raise ValueError(f"Unknown duration format: {s!r} — use e.g. 24h, 7d, 30m")


# ── Status helper ─────────────────────────────────────────────────────────────


def sync_status_text() -> str:
    """Return a human-readable sync status string."""
    cfg = get_sync_config()
    lines = []

    if not cfg["enabled"]:
        lines.append("Sync: disabled")
    elif not cfg["remote"]:
        lines.append("Sync: enabled but no remote configured (run `nagori sync setup --remote <url>`)")
    else:
        lines.append(f"Sync: enabled — remote: {cfg['remote']}")

    suppress_until = cfg.get("suppress_until")
    if suppress_until and _is_suppressed(suppress_until):
        until_dt = datetime.fromisoformat(suppress_until)
        lines.append(f"Warnings suppressed until: {until_dt.strftime('%Y-%m-%d %H:%M UTC')}")

    failures = get_recent_failures()
    if failures:
        lines.append(f"\nRecent failures ({len(failures)}):")
        for f in failures:
            ts = f.get("timestamp", "?")[:19].replace("T", " ")
            op = f.get("operation", "sync")
            err = f.get("error", "?")[:120]
            lines.append(f"  [{ts}] {op}: {err}")
    else:
        if cfg["enabled"] and cfg["remote"]:
            lines.append("No recent failures.")

    return "\n".join(lines)


# ── Shared JSON writer ────────────────────────────────────────────────────────


def _write_json(path: Path, data) -> None:
    """Atomic JSON write via tmpfile + os.replace.  Cleans up on exception."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
