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
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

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
        cwd = payload.get("cwd", "")
        session_id = payload.get("session_id", "")
        project = _find_project(cwd or Path.cwd())
        config = _load_config(project)

        mode = config.get("auto_inject_mode", "notice")
        if mode == "off":
            return 0

        # Only inject once per session — skip if we've already notified this session.
        if session_id and _already_injected(project, session_id):
            return 0

        short_term = project / ".claude" / "context" / "SHORT_TERM.md"
        if not short_term.exists():
            return 0

        content = short_term.read_text()
        ended_at = _parse_ended_at(content)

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

        if mode == "full":
            injection = content
            # Full mode: show a short notice in the terminal, inject full content into context
            label = _parse_label(content)
            age_str = _format_age(age_s)
            notice = (
                f"📌 Handoff available: {label} ({age_str}). "
                "Run `nagori load` to resume, or `nagori list` for recent sessions."
            )
        else:
            # mode == "notice" (default)
            label = _parse_label(content)
            age_str = _format_age(age_s)
            injection = (
                f"📌 Handoff available: {label} ({age_str}). "
                "Run `nagori load` to resume, or `nagori list` for recent sessions."
            )
            notice = injection

        # Mark this session as injected so subsequent prompts are skipped.
        if session_id:
            _mark_injected(project, session_id)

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


def _injected_marker(project: Path, session_id: str) -> Path:
    """Return path to the per-session injection marker file."""
    safe = session_id.replace("/", "_")[:40]
    return project / ".claude" / "context" / f".injected-{safe}"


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


def _parse_ended_at(content: str) -> datetime | None:
    """
    Extract the **Ended:** timestamp from SHORT_TERM.md header.

    Header format: **Session:** <id> | **Ended:** <ISO-8601> | **Type:** ...
    """
    match = re.search(r"\*\*Ended:\*\*\s+([\d\-T:+Z]+)", content)
    if not match:
        return None
    raw = match.group(1)
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        logger.debug("Could not parse Ended: value '%s'", raw)
        return None


def _parse_label(content: str) -> str:
    """
    Extract the **Label:** field from SHORT_TERM.md header.

    Returns "handoff" as fallback if not found.
    """
    match = re.search(r"\*\*Label:\*\*\s+([^\n|]+)", content)
    if match:
        return match.group(1).strip()
    return "handoff"


def _format_age(age_s: float) -> str:
    """Format age in seconds as a human-readable string."""
    if age_s < 60:
        return f"{int(age_s)}s ago"
    elif age_s < 3600:
        return f"{int(age_s / 60)}m ago"
    elif age_s < 86400:
        return f"{int(age_s / 3600)}h ago"
    else:
        return f"{int(age_s / 86400)}d ago"
