"""
Archive listing and session loading utilities.

Shared by `nagori list-sessions` and `nagori show-session`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from nagori.utils import format_age, parse_ended_at as _parse_ended_at, parse_field as _parse_field


@dataclass
class SessionEntry:
    index: int           # 1-based position in recency list
    path: Path
    session_id: str
    label: str
    ended_at: datetime | None
    capture_type: str    # "auto" | "on-demand"
    project_id: str | None = None   # set when listing across multiple projects


def list_sessions(
    project: Path,
    limit: int = 20,
    all_projects: bool = False,
    project_id: str | None = None,
) -> list[SessionEntry]:
    """
    Return sessions from the archive, most recent first.

    - all_projects=True: aggregate across every project in ~/.nagori/sessions/
    - project_id: list a specific project by ID (overrides project path resolution)
    - default: resolve project_id from the given project directory
    """
    from nagori.utils import NAGORI_ROOT, nagori_sessions_dir, resolve_project_id

    # Build list of (project_id, archive_dir) pairs to scan
    if all_projects:
        sessions_root = NAGORI_ROOT / "sessions"
        if not sessions_root.exists():
            return []
        targets = [
            (d.name, d / "archive")
            for d in sorted(sessions_root.iterdir())
            if d.is_dir()
        ]
    elif project_id:
        targets = [(project_id, nagori_sessions_dir(project_id) / "archive")]
    else:
        pid = resolve_project_id(project)
        targets = [(pid, nagori_sessions_dir(pid) / "archive")]

    entries: list[SessionEntry] = []
    for pid, archive_dir in targets:
        if not archive_dir.exists():
            continue
        for path in sorted(archive_dir.glob("*.md"), reverse=True):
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
                project_id=pid if (all_projects or project_id) else None,
            ))

    # Sort all entries by recency, then assign 1-based indices
    entries.sort(key=lambda e: e.ended_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    entries = entries[:limit]
    for i, e in enumerate(entries, 1):
        e.index = i
    return entries


def format_list(
    entries: list[SessionEntry],
    project: Path,
    show_project: bool = False,
) -> str:
    """Render session list as human-readable text."""
    if not entries:
        return (
            "No session archives found.\n"
            "Run `/handoff` to create one."
        )

    lines = ["Recent sessions (most recent first):\n"]
    for e in entries:
        date_str = e.ended_at.astimezone().strftime("%Y-%m-%d %H:%M") if e.ended_at else "unknown"
        short_id = e.session_id[:8]
        proj_tag = f"  [{e.project_id}]" if show_project and e.project_id else ""
        lines.append(
            f"[{e.index:>2}]  {date_str}  {short_id}  {e.label}  ({e.capture_type}){proj_tag}"
        )

    lines.append("")
    lines.append("Run `nagori load <n|session-id|label>` to view a session.")

    # Append current SHORT_TERM.md status if present (single-project mode only)
    if not show_project:
        from nagori.utils import nagori_sessions_dir, resolve_project_id
        project_id = resolve_project_id(project)
        short_term = nagori_sessions_dir(project_id) / "SHORT_TERM.md"
        if short_term.exists():
            try:
                content = short_term.read_text(errors="replace")
                label = _parse_field(content, "Label") or "handoff"
                ended_at = _parse_ended_at(content)
                if ended_at:
                    age = (datetime.now(timezone.utc) - ended_at).total_seconds()
                    lines.append(f"\nCurrent handoff: {label} ({format_age(age)})")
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

    # Numeric index — only treat as index when the number is in range.
    # Avoids misinterpreting an all-digit label substring (e.g. "2024") as index 2024.
    if sel.isdigit():
        idx = int(sel)
        for e in entries:
            if e.index == idx:
                return e
        # No in-range index match — fall through to prefix/label search below.
        if idx > len(entries):
            pass  # explicitly fall through
        else:
            return None  # index was in range but no match (shouldn't happen)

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


