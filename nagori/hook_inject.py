"""
UserPromptSubmit hook — context injection.

Injects SHORT_TERM.md content into the system prompt based on config mode.
Spec §4.9.

Expected stdin payload:
{
  "session_id": "abc-123",
  "cwd": "/path/to/project",
  "hook_event_name": "UserPromptSubmit"
}

Output (stdout JSON, only if injecting):
{
  "system": "<injected content>"
}
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from nagori.utils import format_age, parse_ended_at, parse_field

logger = logging.getLogger(__name__)

# Default time-to-live for SHORT_TERM.md in seconds (24 hours)
DEFAULT_TTL_S = 86400


def run_inject_hook(payload: dict) -> int:
    """
    Main inject hook handler.

    Outputs injection JSON to stdout if context should be injected.
    Returns 0 always (hook should not fail the agent).
    """
    try:
        # Skip injection for non-interactive (--print / -p) runs such as ACG.
        if _is_print_mode():
            logger.debug("inject hook: --print / -p mode detected — skipping injection")
            return 0

        cwd = payload.get("cwd", "")
        session_id = payload.get("session_id", "")
        project = _find_project(cwd or Path.cwd())

        # Skip if nagori is not globally installed or this project has opted out.
        from nagori.utils import is_project_enabled
        if not is_project_enabled(project):
            logger.debug("nagori disabled for %s — skipping injection", project)
            return 0

        config = _load_config(project)

        mode = config.get("auto_inject_mode", "notice")
        if mode == "off":
            return 0

        # Only inject once per session — skip if we've already notified this session.
        if session_id and _already_injected(project, session_id):
            return 0

        # Sweep stale injection markers so they don't accumulate indefinitely.
        # Run opportunistically here (once per new session) — cheap because the
        # marker directory is typically small and the glob is local.
        _sweep_injected_markers(project, config)

        from nagori.utils import nagori_sessions_dir, resolve_project_id
        project_id = resolve_project_id(project)

        # Pull latest sessions from remote before reading SHORT_TERM.md.
        # Fire-and-forget: do not block the inject hook on network I/O.
        from nagori.sync import (
            is_sync_active,
            sync_pull,
            record_sync_failure,
            get_recent_failures,
            is_sync_suppressed,
        )
        if is_sync_active():
            import threading

            def _pull_bg() -> None:
                try:
                    sync_pull()
                except Exception as pull_exc:  # noqa: BLE001
                    record_sync_failure(str(pull_exc), operation="pull")
                    logger.warning("session sync pull failed: %s", pull_exc)

            threading.Thread(target=_pull_bg, daemon=True).start()

        short_term = nagori_sessions_dir(project_id) / "SHORT_TERM.md"
        if not short_term.exists():
            return 0

        content = short_term.read_text()
        ended_at = parse_ended_at(content)

        if ended_at is None:
            logger.debug("SHORT_TERM.md has no Ended: field — skipping injection")
            return 0

        age_s = (datetime.now(timezone.utc) - ended_at).total_seconds()
        # Config stores TTL as hours; convert to seconds.  Fallback: 24h.
        ttl_hours = config.get("short_term_ttl_hours", DEFAULT_TTL_S / 3600)
        ttl_s = ttl_hours * 3600
        if age_s > ttl_s:
            logger.debug(
                "SHORT_TERM.md is stale (age=%.0fs > ttl=%.0fs) — skipping", age_s, ttl_s
            )
            return 0

        label = parse_field(content, "Label") or "handoff"
        age_str = format_age(age_s)
        notice_line = (
            f"📌 Handoff available: {label} ({age_str}). "
            "Run `nagori load` to resume, or `nagori list` for recent sessions."
        )

        if mode == "full":
            injection = content
            notice = notice_line
        else:
            # mode == "notice" (default)
            injection = notice_line
            notice = notice_line

        # Mark this session as injected so subsequent prompts are skipped.
        if session_id:
            _mark_injected(project, session_id)

        # Append sync failure warning to notice if failures exist and not suppressed.
        sync_failures = get_recent_failures(max_count=1)
        if sync_failures and not is_sync_suppressed():
            last_err = sync_failures[0].get("error", "unknown error")[:100]
            failure_count = len(get_recent_failures(max_count=20))
            notice = (
                notice
                + f"\n⚠️  nagori sync: {failure_count} recent failure(s). "
                f"Last: {last_err}. "
                "Run `nagori sync status` or `nagori sync suppress 24h` to silence."
            )

        # Output injection for the hook framework to pick up.
        # - additionalContext: injected into Claude's context (Claude sees the handoff)
        # - systemMessage: shown in the terminal UI so the user sees the notice
        print(json.dumps({
            "systemMessage": notice,
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": injection,
            }
        }))
        return 0

    except Exception as exc:  # noqa: BLE001
        logger.error("inject hook error: %s", exc, exc_info=True)
        return 0  # Never fail the agent


def _is_print_mode() -> bool:
    """
    Return True if the parent claude process was invoked with --print / -p.

    Mirrors the same check in hook_stop.py — both hooks skip processing for
    non-interactive automated runs.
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


def _injected_marker(project: Path, session_id: str) -> Path:
    """Return path to the per-session injection marker file."""
    from nagori.utils import nagori_state_dir, resolve_project_id
    safe = session_id.replace("/", "_")[:40]
    project_id = resolve_project_id(project)
    return nagori_state_dir(project_id) / f".injected-{safe}"


def _already_injected(project: Path, session_id: str) -> bool:
    return _injected_marker(project, session_id).exists()


def _mark_injected(project: Path, session_id: str) -> None:
    marker = _injected_marker(project, session_id)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError as exc:
        logger.debug("could not write injection marker: %s", exc)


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


def _sweep_injected_markers(project: Path, config: dict) -> None:
    """
    Remove injection marker files older than short_term_ttl_hours.

    Markers are created by _mark_injected() — one per session_id — and never
    explicitly deleted.  Without a sweep they accumulate indefinitely on
    long-lived projects.  We sweep opportunistically on each new injection
    (i.e. first prompt of a new session) so the overhead is minimal.
    """
    from nagori.utils import nagori_state_dir, resolve_project_id
    state_dir = nagori_state_dir(resolve_project_id(project))
    if not state_dir.exists():
        return
    ttl_hours = config.get("short_term_ttl_hours", 24)
    cutoff = time.time() - ttl_hours * 3600
    for marker in state_dir.glob(".injected-*"):
        try:
            if marker.stat().st_mtime < cutoff:
                marker.unlink(missing_ok=True)
                logger.debug("swept stale injection marker: %s", marker.name)
        except OSError:
            pass


def _load_config(project: Path) -> dict:
    """
    Load nagori config.  Per-project overrides global.

    Config locations:
      ~/.nagori/config.json   (global)
      <project>/.nagori/config.json  (per-project, overrides)
    """
    global_cfg = Path.home() / ".nagori" / "config.json"
    project_cfg = project / ".nagori" / "config.json"

    config = {}
    for cfg_path in [global_cfg, project_cfg]:
        if cfg_path.exists():
            try:
                config.update(json.loads(cfg_path.read_text()))
            except json.JSONDecodeError as exc:
                logger.warning("config parse error (%s): %s", cfg_path, exc)
    return config


