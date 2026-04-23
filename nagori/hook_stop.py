"""
Stop hook — registry updater.

Called by the agent runtime after every agent response.
Spec §4.2: lightweight, no LLM, just JSON writes.

Expected stdin payload:
{
  "session_id": "abc-123",
  "transcript_path": "/path/to/abc-123.jsonl",
  "cwd": "/path/to/project",
  "hook_event_name": "Stop"
}
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

PROJECTS_INDEX = Path.home() / ".nagori" / "projects.json"


def run_stop_hook(payload: dict) -> int:
    """
    Main Stop hook handler.

    Returns 0 on success, non-zero on error.
    The hook should not fail loudly (errors are logged only).
    """
    try:
        # Skip registration for non-interactive (--print / -p) runs such as ACG.
        # These sessions are automated and should not auto-capture; on-demand
        # /handoff is the right integration point for automated workflows.
        if _is_print_mode():
            logger.debug("stop hook: --print / -p mode detected — skipping registration")
            return 0

        session_id = payload.get("session_id", "")
        transcript_path = payload.get("transcript_path", "")
        cwd = payload.get("cwd", "")

        if not session_id:
            logger.warning("stop hook: missing session_id in payload")
            return 0  # Don't fail — the hook runs after every response

        project = _find_project(cwd or Path.cwd())

        # Only register if nagori is initialized in this project.
        # The .nagori/ directory is created by `install.py --project`.
        # Without it, nagori isn't watching this project — skip silently.
        project_nagori_dir = project / ".nagori"
        if not project_nagori_dir.exists():
            logger.debug(
                "nagori not initialized in %s (no .nagori/ dir) — skipping registration",
                project,
            )
            return 0

        # Update registry entry for this PID
        from nagori.registry import upsert_active

        pid = _agent_pid()
        upsert_active(
            project=project,
            pid=pid,
            session_id=session_id,
            transcript_path=transcript_path,
            tool="claude-code",
            cwd=cwd or str(project),
        )

        # Maintain global projects index for daemon discovery
        _update_projects_index(project)

        logger.debug(
            "stop hook: registered pid=%d session=%s project=%s",
            pid,
            session_id,
            project,
        )
        return 0

    except Exception as exc:  # noqa: BLE001
        # Stop hook must never crash the agent — log and return 0
        logger.error("stop hook error: %s", exc, exc_info=True)
        return 0


def _is_print_mode() -> bool:
    """
    Return True if the parent claude process was invoked with --print / -p.

    Used to detect non-interactive automated runs (e.g. ACG) so nagori can
    skip auto-capture entirely.  On-demand /handoff still works for those
    workflows — they just need to trigger it explicitly.
    """
    ppid = os.getppid()
    if ppid <= 1:
        return False
    try:
        result = subprocess.run(
            ["ps", "-p", str(ppid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=2,
        )
        parts = result.stdout.strip().split()
        return "-p" in parts or "--print" in parts
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return False


def _agent_pid() -> int:
    """
    Return the PID to register in the registry.

    Ideally this is the Claude Code / OpenCode process PID, not the short-lived
    hook subprocess PID. Using the agent's PID means all Stop hook invocations
    for the same session share one registry entry, so the daemon only ever
    creates one pending_summary item per session.

    Strategy: check if our parent process is the agent (look for "claude" or
    "opencode" in its command). If yes, return getppid(). Otherwise fall back to
    getpid() — the deduplication in registry.mark_dead() prevents multiple
    summarizations even in that case.
    """
    ppid = os.getppid()
    if ppid <= 1:
        return os.getpid()
    try:
        result = subprocess.run(
            ["ps", "-p", str(ppid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=2,
        )
        cmd = result.stdout.strip().lower()
        if "claude" in cmd or "opencode" in cmd:
            return ppid
    except (subprocess.TimeoutExpired, OSError, ValueError):
        pass
    return os.getpid()


def _find_project(cwd: str | Path) -> Path:
    """Walk up from cwd to find the project root (.claude/ directory)."""
    cwd = Path(cwd).resolve()
    current = cwd
    while True:
        if (current / ".claude").exists():
            return current
        parent = current.parent
        if parent == current:
            break
        current = parent
    return cwd


def _update_projects_index(project: Path) -> None:
    """
    Atomically append project to ~/.nagori/projects.json (deduped).

    Spec §4.3: Stop hook maintains global index for daemon discovery.
    """
    import fcntl
    import tempfile
    import time

    PROJECTS_INDEX.parent.mkdir(parents=True, exist_ok=True)
    lock_path = PROJECTS_INDEX.parent / "projects.lock"

    project_str = str(project)

    deadline = time.monotonic() + 1.0
    with open(lock_path, "a") as lf:
        while True:
            try:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    logger.warning("projects.json lock timeout — skipping index update")
                    return
                time.sleep(0.02)

        try:
            # Read existing
            try:
                existing = json.loads(PROJECTS_INDEX.read_text())
                if not isinstance(existing, list):
                    existing = []
            except (FileNotFoundError, json.JSONDecodeError):
                existing = []

            if project_str in existing:
                return  # Already indexed — nothing to write

            existing.append(project_str)
            # Remove entries for non-existent directories
            existing = [p for p in existing if Path(p).exists()]

            # Atomic write
            fd, tmp = tempfile.mkstemp(
                dir=PROJECTS_INDEX.parent,
                prefix=".projects-",
                suffix=".tmp",
            )
            try:
                import os

                with os.fdopen(fd, "w") as f:
                    json.dump(existing, f, indent=2)
                    f.write("\n")
                os.rename(tmp, PROJECTS_INDEX)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)
