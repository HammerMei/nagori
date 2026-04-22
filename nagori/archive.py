"""
Archive listing and session loading utilities.

Shared by `nagori list-sessions` and `nagori show-session`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass
class SessionEntry:
    index: int           # 1-based position in recency list
    path: Path
    session_id: str
    label: str
    ended_at: datetime | None
    capture_type: str    # "auto" | "on-demand"


def list_sessions(project: Path, limit: int = 20) -> list[SessionEntry]:
    """
    Return sessions from the archive, most recent first.
    """
    archive_dir = project / ".claude" / "context" / "archive" / "sessions"
    if not archive_dir.exists():
        return []

    entries: list[SessionEntry] = []
    for path in sorted(archive_dir.glob("*.md"), reverse=True)[:limit]:
        try:
            content = path.read_text(errors="replace")
        except OSError:
            continue
        entries.append(SessionEntry(
            index=0,           # filled below
            path=path,
            session_id=_parse_field(content, "Session") or path.stem[:8],
            label=_parse_field(content, "Label") or path.stem,
            ended_at=_parse_ended_at(content),
            capture_type=_parse_field(content, "Type") or "auto",
        ))

    for i, e in enumerate(entries, 1):
        e.index = i
    return entries


def format_list(entries: list[SessionEntry], project: Path) -> str:
    """Render session list as human-readable text."""
    if not entries:
        return (
            "No session archives found in .claude/context/archive/sessions/.\n"
            "Run `/handoff` to create one."
        )

    lines = ["Recent sessions (most recent first):\n"]
    for e in entries:
        date_str = e.ended_at.strftime("%Y-%m-%d %H:%M UTC") if e.ended_at else "unknown"
        short_id = e.session_id[:8]
        lines.append(f"[{e.index:>2}]  {date_str}  {short_id}  {e.label}  ({e.capture_type})")

    lines.append("")
    lines.append("Run `nagori show-session <n|session-id|label>` to view a session.")

    # Append current SHORT_TERM.md status if present
    short_term = project / ".claude" / "context" / "SHORT_TERM.md"
    if short_term.exists():
        try:
            content = short_term.read_text(errors="replace")
            label = _parse_field(content, "Label") or "handoff"
            ended_at = _parse_ended_at(content)
            if ended_at:
                from nagori.hook_inject import _format_age
                age = (datetime.now(timezone.utc) - ended_at).total_seconds()
                lines.append(f"\nCurrent handoff: {label} ({_format_age(age)})")
        except OSError:
            pass

    return "\n".join(lines)


def resolve_session(entries: list[SessionEntry], selector: str) -> SessionEntry | None:
    """
    Resolve a selector to a SessionEntry.

    Selector can be:
      - numeric string ("1", "2") → 1-based index
      - session ID prefix (case-insensitive)
      - label substring (case-insensitive)
    """
    sel = selector.strip().lower()

    # Numeric index
    if sel.isdigit():
        idx = int(sel)
        for e in entries:
            if e.index == idx:
                return e
        return None

    # Session ID prefix match
    for e in entries:
        if e.session_id.lower().startswith(sel):
            return e

    # Label substring match
    matches = [e for e in entries if sel in e.label.lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        # Return the most recent (first in list, already sorted)
        return matches[0]

    return None


# --- helpers -----------------------------------------------------------------


def _parse_field(content: str, field_name: str) -> str | None:
    match = re.search(
        rf"\*\*{re.escape(field_name)}:\*\*\s+([^\n|]+)",
        content,
    )
    return match.group(1).strip() if match else None


def _parse_ended_at(content: str) -> datetime | None:
    raw = _parse_field(content, "Ended")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None
