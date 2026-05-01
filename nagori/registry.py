"""
Session registry — read/write with flock + atomic write.

Spec §4.1: registry.json is project-scoped, gitignored, PID-keyed.
All mutations go through this module to guarantee:
  - Atomic writes (tmpfile + os.rename)
  - Advisory locking (flock LOCK_EX on registry.lock)
  - PID keys stored as strings (JSON keys are always strings)
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# How long to wait for the lock before giving up (seconds).
# 5 s gives plenty of headroom for slow disks (registry writes are < 50 ms under
# normal conditions) while still providing a hard ceiling to prevent hangs.
LOCK_TIMEOUT_S = 5.0
# Max time allowed to hold the lock (seconds). Enforced by caller discipline.
LOCK_MAX_HOLD_S = 0.5

# --- Paths -------------------------------------------------------------------


def registry_dir(project: Path | str) -> Path:
    """Return the ~/.nagori/state/<project-id>/ dir for a project."""
    from nagori.utils import nagori_state_dir, resolve_project_id
    project_id = resolve_project_id(Path(project))
    return nagori_state_dir(project_id)


def registry_path(project: Path | str) -> Path:
    return registry_dir(project) / "registry.json"


def lock_path(project: Path | str) -> Path:
    return registry_dir(project) / "registry.lock"


# --- Locking -----------------------------------------------------------------


@contextmanager
def _registry_lock(project: Path | str):
    """
    Acquire an exclusive flock on registry.lock.

    Raises TimeoutError if the lock is not acquired within LOCK_TIMEOUT_S.
    The lock file is created if absent; never deleted.
    """
    lpath = lock_path(project)
    lpath.parent.mkdir(parents=True, exist_ok=True)

    with open(lpath, "a") as lf:
        deadline = time.monotonic() + LOCK_TIMEOUT_S
        while True:
            try:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    logger.warning(
                        "registry lock timeout after %.1fs — skipping write",
                        LOCK_TIMEOUT_S,
                    )
                    raise TimeoutError(
                        f"Could not acquire registry lock within {LOCK_TIMEOUT_S}s"
                    )
                time.sleep(0.02)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


# --- Read / Write ------------------------------------------------------------


def _empty_registry() -> dict:
    return {"active": {}, "pending_summary": [], "summarizing": []}


def read(project: Path | str) -> dict:
    """
    Read registry.json.  Returns an empty registry dict if the file
    doesn't exist or is malformed.

    Read-only — no lock needed (reads are atomic via os.rename on writes).
    """
    rpath = registry_path(project)
    try:
        text = rpath.read_text()
        data = json.loads(text)
        # Ensure required keys exist.
        data.setdefault("active", {})
        data.setdefault("pending_summary", [])
        return data
    except FileNotFoundError:
        return _empty_registry()
    except json.JSONDecodeError as exc:
        logger.warning("registry.json malformed (%s) — starting fresh", exc)
        return _empty_registry()


def _write_atomic(project: Path | str, data: dict) -> None:
    """
    Write registry data atomically via tmpfile + os.rename.

    Caller MUST hold the flock before calling this.
    """
    rdir = registry_dir(project)
    rdir.mkdir(parents=True, exist_ok=True)
    rpath = registry_path(project)

    fd, tmp = tempfile.mkstemp(dir=rdir, prefix=".registry-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.rename(tmp, rpath)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- High-level operations ---------------------------------------------------


def upsert_active(
    project: Path | str,
    pid: int,
    session_id: str,
    transcript_path: str,
    tool: str = "claude-code",
    cwd: Path | str | None = None,
    _retries: int = 3,
) -> None:
    """
    Update the active entry for a PID (Stop hook call).

    - If no entry exists: create one with started_at = now
    - If session_id matches existing: update last_seen only
    - If session_id changed: move old entry to pending_summary, create new entry

    Retries up to _retries times on TimeoutError so the final Stop hook before
    a session closes is not silently dropped due to a momentarily busy lock.

    Spec §4.2 logic.
    """
    key = str(pid)
    now = _now_iso()

    for attempt in range(max(1, _retries)):
        try:
            _upsert_active_once(project, key, session_id, transcript_path, tool, cwd, now)
            return
        except TimeoutError:
            if attempt < _retries - 1:
                logger.debug(
                    "upsert_active lock timeout (attempt %d/%d) — retrying",
                    attempt + 1, _retries,
                )
                time.sleep(0.05)
            else:
                logger.error(
                    "upsert_active: could not acquire registry lock after %d attempts "
                    "— session %s registration dropped",
                    _retries, session_id,
                )


def _upsert_active_once(
    project: Path | str,
    key: str,
    session_id: str,
    transcript_path: str,
    tool: str,
    cwd: Path | str | None,
    now: str,
) -> None:
    """Single attempt at the upsert — caller handles TimeoutError retry."""
    with _registry_lock(project):
        data = read(project)
        existing = data["active"].get(key)

        # Resolve the effective cwd: explicit arg > fallback to project dir
        effective_cwd = str(Path(cwd).resolve()) if cwd else str(Path(project).resolve())

        # Skip registration if this session is currently being summarized by the daemon.
        # This prevents the daemon's `claude --resume` call from triggering a new
        # registry entry and causing a recursive summarization loop via the Stop hook.
        if session_id in data.get("summarizing", []):
            logger.debug(
                "session %s is in summarizing state — skipping upsert", session_id
            )
            return

        pid_int = int(key)
        if existing is None:
            # New session — just register it
            data["active"][key] = _new_entry(
                pid_int, session_id, transcript_path, tool, now, effective_cwd
            )
        elif existing["session_id"] == session_id:
            # Same session — heartbeat only
            existing["last_seen"] = now
        else:
            # Session changed (e.g. /clear created a new session_id)
            old = data["active"].pop(key)
            old["ended_at"] = now
            # Respect skip_capture and deduplicate before queuing
            if not old.get("skip_capture") and not _already_pending(data, old["session_id"]):
                data["pending_summary"].append(_to_pending(old))
            data["active"][key] = _new_entry(
                pid_int, session_id, transcript_path, tool, now, effective_cwd
            )

        _write_atomic(project, data)


def mark_dead(project: Path | str, pid: int) -> bool:
    """
    Called by the daemon when it detects PID is gone.

    Moves active[pid] → pending_summary (unless skip_capture is set).
    Returns True if an entry was moved, False if no entry found.
    """
    key = str(pid)
    now = _now_iso()

    with _registry_lock(project):
        data = read(project)
        entry = data["active"].get(key)
        if entry is None:
            return False

        data["active"].pop(key)

        if entry.get("skip_capture"):
            logger.info("skip_capture=true for session %s — not queuing", entry.get("session_id"))
        elif _already_pending(data, entry["session_id"]):
            logger.debug(
                "session %s already in pending_summary — skipping duplicate",
                entry.get("session_id"),
            )
        else:
            entry["ended_at"] = now
            data["pending_summary"].append(_to_pending(entry))

        _write_atomic(project, data)
    return True


def pop_pending(project: Path | str) -> dict | None:
    """
    Atomically dequeue one item from pending_summary.

    Returns the item, or None if queue is empty.
    """
    with _registry_lock(project):
        data = read(project)
        if not data["pending_summary"]:
            return None
        item = data["pending_summary"].pop(0)
        _write_atomic(project, data)
    return item


def set_skip_capture(project: Path | str, cwd: Path | str, value: bool) -> str | None:
    """
    Set skip_capture flag on the active entry for the given cwd.

    Finds the most recently registered active entry whose project matches cwd.
    Returns the session_id of the affected entry, or None if no entry found.

    Used by `nagori skip-session --cwd` and `nagori capture-session --cwd`.
    """
    cwd_str = str(Path(cwd).resolve())

    with _registry_lock(project):
        data = read(project)
        # Find all active entries for this cwd
        matches = [
            (k, v)
            for k, v in data["active"].items()
            if str(Path(v.get("project", "")).resolve()) == cwd_str
        ]
        if not matches:
            return None

        # Most recently registered = highest started_at (fallback to key order)
        matches.sort(key=lambda kv: kv[1].get("started_at", ""), reverse=True)
        key, entry = matches[0]
        entry["skip_capture"] = value
        _write_atomic(project, data)
        return entry.get("session_id")


def mark_summarizing(project: Path | str, session_id: str) -> None:
    """
    Mark a session as currently being summarized by the daemon.

    While a session is in this set, `upsert_active` will skip re-registration
    for that session_id. This prevents the daemon's `claude --resume` call from
    triggering a recursive summarization loop via the Stop hook.
    """
    with _registry_lock(project):
        data = read(project)
        data.setdefault("summarizing", [])
        if session_id not in data["summarizing"]:
            data["summarizing"].append(session_id)
        _write_atomic(project, data)


def unmark_summarizing(project: Path | str, session_id: str) -> None:
    """Remove a session from the summarizing set (after success or DLQ)."""
    with _registry_lock(project):
        data = read(project)
        data.setdefault("summarizing", [])
        data["summarizing"] = [s for s in data["summarizing"] if s != session_id]
        _write_atomic(project, data)


def push_pending(project: Path | str, item: dict) -> None:
    """
    Re-queue an item back into pending_summary (for retry after failure).

    Caller must have previously removed the item via pop_pending.
    """
    with _registry_lock(project):
        data = read(project)
        data["pending_summary"].append(item)
        _write_atomic(project, data)


def move_to_failed(project: Path | str, item: dict) -> None:
    """
    Move a failed pending_summary item to the dead-letter queue.

    Appends to pending_summary_failed (does not remove from pending_summary —
    the caller is responsible for having already popped the item).
    """
    with _registry_lock(project):
        data = read(project)
        data.setdefault("pending_summary_failed", [])
        data["pending_summary_failed"].append(item)
        _write_atomic(project, data)


def requeue_failed(
    project: Path | str,
    session_id: str | None = None,
) -> int:
    """
    Move items from pending_summary_failed back into pending_summary.

    Resets retry_count to 0 so the daemon gives them a fresh MAX_RETRIES attempts.

    Args:
        project:    Project directory (nagori project root).
        session_id: If given, only requeue the entry with this session ID.
                    If None, requeue all DLQ entries for the project.

    Returns:
        Number of items requeued.
    """
    with _registry_lock(project):
        data = read(project)
        failed = data.get("pending_summary_failed", [])

        if session_id is not None:
            to_requeue = [x for x in failed if x.get("session_id") == session_id]
            keep = [x for x in failed if x.get("session_id") != session_id]
        else:
            to_requeue = list(failed)
            keep = []

        for item in to_requeue:
            item["retry_count"] = 0  # fresh start

        data["pending_summary_failed"] = keep
        data.setdefault("pending_summary", [])
        data["pending_summary"].extend(to_requeue)
        _write_atomic(project, data)
        return len(to_requeue)


def prune_failed_dlq(project: Path | str, max_age_days: int) -> int:
    """
    Remove stale entries from pending_summary_failed.

    Any DLQ entry whose ended_at is older than max_age_days is deleted.
    Entries with missing or unparseable ended_at are kept (safe default).

    Returns:
        Number of entries removed.
    """
    from datetime import timedelta

    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)

    with _registry_lock(project):
        data = read(project)
        failed = data.get("pending_summary_failed", [])

        kept: list[dict] = []
        removed = 0
        for item in failed:
            ended_at_str = item.get("ended_at", "")
            try:
                ended_at = datetime.fromisoformat(ended_at_str)
                # Make timezone-aware if naive
                if ended_at.tzinfo is None:
                    ended_at = ended_at.replace(tzinfo=timezone.utc)
                if ended_at < cutoff:
                    removed += 1
                    continue
            except (ValueError, TypeError):
                pass  # keep entries with unparseable timestamps
            kept.append(item)

        if removed:
            data["pending_summary_failed"] = kept
            _write_atomic(project, data)

        return removed


# --- Helpers -----------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_entry(
    pid: int,
    session_id: str,
    transcript_path: str,
    tool: str,
    now: str,
    project_dir: str = "",
) -> dict[str, Any]:
    return {
        "pid": pid,
        "session_id": session_id,
        "transcript_path": transcript_path,
        "project": project_dir or str(Path.cwd()),
        "tool": tool,
        "started_at": now,
        "last_seen": now,
        "skip_capture": False,
    }


def _already_pending(data: dict, session_id: str) -> bool:
    """Return True if session_id already has an entry in pending_summary."""
    return any(e.get("session_id") == session_id for e in data.get("pending_summary", []))


def _to_pending(entry: dict) -> dict:
    pending: dict = {
        "session_id": entry["session_id"],
        "transcript_path": entry.get("transcript_path", ""),
        "project": entry.get("project", ""),
        "tool": entry.get("tool", "claude-code"),
        "ended_at": entry.get("ended_at", _now_iso()),
        "retry_count": 0,
    }
    if entry.get("custom_label"):
        pending["custom_label"] = entry["custom_label"]
    return pending


def set_custom_label(project: Path | str, cwd: Path | str, label: str) -> str | None:
    """
    Set a custom label on the active entry for the given cwd.

    The label is carried into the pending_summary item and passed to the
    LLM summarization prompt, overriding the auto-generated label.
    Returns the session_id of the affected entry, or None if no entry found.

    Used by `nagori name-session --cwd <dir> <label>`.
    """
    cwd_str = str(Path(cwd).resolve())

    with _registry_lock(project):
        data = read(project)
        matches = [
            (k, v)
            for k, v in data["active"].items()
            if str(Path(v.get("project", "")).resolve()) == cwd_str
        ]
        if not matches:
            return None

        matches.sort(key=lambda kv: kv[1].get("started_at", ""), reverse=True)
        key, entry = matches[0]
        entry["custom_label"] = label.strip()
        _write_atomic(project, data)
        return entry.get("session_id")
