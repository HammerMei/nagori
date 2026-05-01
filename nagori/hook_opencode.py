"""
OpenCode session registration hook — oc-register.

Called by the OpenCode TypeScript plugin on session.idle.
Unlike the Claude Code Stop hook (which reads JSON from stdin),
this is invoked directly via CLI flags:

  nagori oc-register --session-id <id> --pid <pid>

Flow:
  OpenCode plugin (session.idle) → nagori oc-register → upsert_active → daemon

The summarizing[] guard in upsert_active already prevents re-registration
during daemon-initiated summarization runs (opencode run --session <id>),
so no extra check is needed here.
"""

from __future__ import annotations

import logging
import platform
import sqlite3
from pathlib import Path

logger = logging.getLogger(__name__)


def _opencode_db_path() -> Path:
    """Return the path to OpenCode's SQLite database.

    OpenCode may use either the platform-native path (macOS Library) or the
    XDG path (~/.local/share) depending on installation.  Check both and
    return whichever exists; fall back to the platform default if neither does.
    """
    candidates: list[Path] = []
    if platform.system() == "Darwin":
        candidates.append(
            Path.home() / "Library" / "Application Support" / "opencode" / "opencode.db"
        )
    candidates.append(Path.home() / ".local" / "share" / "opencode" / "opencode.db")

    for path in candidates:
        if path.exists():
            return path
    # Neither exists — return first candidate so the caller emits a useful warning
    return candidates[0]


def _get_session_directory(session_id: str) -> str | None:
    """
    Look up the project directory for an OpenCode session from SQLite.

    Returns the `directory` column value, or None if not found / DB unavailable.
    """
    db_path = _opencode_db_path()
    if not db_path.exists():
        logger.warning("OpenCode SQLite not found at %s", db_path)
        return None

    try:
        with sqlite3.connect(str(db_path), timeout=5) as conn:
            cursor = conn.execute(
                "SELECT directory FROM session WHERE id = ?",
                (session_id,),
            )
            row = cursor.fetchone()
            return row[0] if row else None
    except sqlite3.Error as exc:
        logger.error("OpenCode SQLite lookup failed: %s", exc)
        return None


def _get_opencode_message_size(session_id: str) -> int | None:
    """
    Return the total byte count of all message data for an OpenCode session.

    Queries SUM(LENGTH(data)) from the message table so we can compare against
    min_transcript_size_bytes without needing a local JSONL file.
    Returns None when the DB is unavailable or the session has no messages.
    """
    db_path = _opencode_db_path()
    if not db_path.exists():
        return None
    try:
        with sqlite3.connect(str(db_path), timeout=5) as conn:
            cursor = conn.execute(
                "SELECT COALESCE(SUM(LENGTH(data)), 0) FROM message WHERE session_id = ?",
                (session_id,),
            )
            row = cursor.fetchone()
            return int(row[0]) if row is not None else None
    except sqlite3.Error as exc:
        logger.debug("OpenCode message size query failed: %s", exc)
        return None


def run_oc_register(session_id: str, pid: int) -> int:
    """
    Register an OpenCode session with nagori.

    Called by the TypeScript plugin on session.idle.
    Returns 0 on success or on non-fatal failure (hook must never crash OpenCode).
    """
    try:
        if not session_id:
            logger.warning("oc-register: empty session_id — skipping")
            return 0

        # Resolve project directory from OpenCode's SQLite DB
        directory = _get_session_directory(session_id)
        if not directory:
            logger.warning(
                "oc-register: could not find directory for session %s — skipping",
                session_id,
            )
            return 0

        project = Path(directory).resolve()

        # Skip if nagori is disabled for this project
        from nagori.utils import is_project_enabled
        if not is_project_enabled(project):
            logger.debug("nagori disabled for %s — skipping oc-register", project)
            return 0

        # upsert_active already skips sessions in summarizing[] state,
        # so daemon-initiated `opencode run --session <id>` summarization
        # runs are automatically ignored — no extra guard needed.
        from nagori.registry import upsert_active
        upsert_active(
            project=project,
            pid=pid,
            session_id=session_id,
            transcript_path="",  # OpenCode stores history in SQLite, not JSONL
            tool="opencode",
            cwd=directory,
        )

        # Maintain global projects index for daemon discovery
        from nagori.hook_stop import _update_projects_index
        _update_projects_index(project)

        logger.debug(
            "oc-register: registered pid=%d session=%s project=%s",
            pid,
            session_id,
            project,
        )
        return 0

    except Exception as exc:  # noqa: BLE001
        # Must never crash OpenCode — log and return 0
        logger.error("oc-register error: %s", exc, exc_info=True)
        return 0
