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
import re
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

        # Skip if nagori is not globally installed or this project has opted out.
        from nagori.utils import is_project_enabled
        if not is_project_enabled(project):
            logger.debug("nagori disabled for %s — skipping registration", project)
            return 0

        # Update registry entry for this PID
        from nagori.registry import upsert_active

        pid, tool = _detect_agent()
        upsert_active(
            project=project,
            pid=pid,
            session_id=session_id,
            transcript_path=transcript_path,
            tool=tool,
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


def _detect_agent() -> tuple[int, str]:
    """
    Return (pid, tool) for the agent process that owns this session.

    pid  — the agent's PID (parent PID when the parent is the agent,
           our own PID as fallback for indirect invocations via shell)
    tool — "claude-code" or "opencode"

    Strategy: inspect the parent process command.  Match the binary name
    (first argv token, basename only) to avoid false positives from args
    or parent-directory names that happen to contain "claude".
    Claude Code is a Node.js app so we also handle the
    "node /path/to/claude" wrapper pattern.

    Falls back to (getpid(), "claude-code") when detection is inconclusive.
    """
    ppid = os.getppid()
    if ppid <= 1:
        return os.getpid(), "claude-code"
    try:
        result = subprocess.run(
            ["ps", "-p", str(ppid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=2,
        )
        cmd = result.stdout.strip()
        if not cmd:
            return os.getpid(), "claude-code"

        tokens = cmd.split()
        binary = Path(tokens[0]).name.lower()

        # OpenCode — native binary, name is exactly "opencode"
        if re.search(r"\bopencode\b", binary):
            return ppid, "opencode"

        # Claude Code — direct binary ("claude") or Node.js wrapper ("node …/claude")
        if re.search(r"\bclaude\b", binary):
            return ppid, "claude-code"
        # Node.js wrapper: check if the script path's basename is exactly "claude".
        # Use exact match (not regex) so "--model claude-3-5-sonnet" style args
        # don't produce a false positive.
        if binary in ("node", "node.exe") and any(
            Path(t).name.lower() == "claude" for t in tokens[1:]
        ):
            return ppid, "claude-code"

    except (subprocess.TimeoutExpired, OSError, ValueError):
        pass

    return os.getpid(), "claude-code"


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
