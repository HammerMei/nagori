"""
Archive search — finds session handoffs matching a text query.

Searches .claude/context/archive/sessions/*.md by full-text match.
Results are ranked by match count, then recency.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from nagori.utils import parse_field as _parse_field_util
from nagori.utils import parse_ended_at as _parse_ended_at_util


@dataclass
class SearchResult:
    path: Path
    session_id: str
    label: str
    ended_at: datetime | None
    capture_type: str          # "auto" | "on-demand"
    match_count: int
    snippets: list[str]        # matching lines (truncated)
    project_id: str | None = None


def search_archive(
    project: Path,
    query: str,
    max_results: int = 10,
    all_projects: bool = False,
    project_id: str | None = None,
) -> list[SearchResult]:
    """
    Search session archive for files matching `query`.

    Returns results sorted by match_count DESC, then ended_at DESC.
    """
    from nagori.utils import NAGORI_ROOT, nagori_sessions_dir, resolve_project_id

    if all_projects:
        # Search across all project session dirs
        sessions_root = NAGORI_ROOT / "sessions"
        if not sessions_root.exists():
            return []
        archive_dirs = [d / "archive" for d in sessions_root.iterdir() if d.is_dir()]
    elif project_id:
        archive_dirs = [nagori_sessions_dir(project_id) / "archive"]
    else:
        pid = resolve_project_id(project)
        archive_dirs = [nagori_sessions_dir(pid) / "archive"]

    terms = _parse_terms(query)
    if not terms:
        return []

    results: list[SearchResult] = []
    for archive_dir in archive_dirs:
        if not archive_dir.exists():
            continue
        # Derive the project_id from the archive dir's parent name
        aid = archive_dir.parent.name
        for path in sorted(archive_dir.glob("*.md"), reverse=True):
            try:
                content = path.read_text(errors="replace")
            except OSError:
                continue

            match_count, snippets = _score(content, terms)
            if match_count == 0:
                continue

            results.append(SearchResult(
                path=path,
                session_id=_parse_field(content, "Session") or path.stem[:8],
                label=_parse_field(content, "Label") or path.stem,
                ended_at=_parse_ended_at(content),
                capture_type=_parse_field(content, "Type") or "auto",
                match_count=match_count,
                snippets=snippets,
                project_id=aid,
            ))

    results.sort(key=lambda r: (
        -r.match_count,
        -(r.ended_at.timestamp() if r.ended_at else 0),
    ))
    return results[:max_results]


def format_results(
    results: list[SearchResult],
    query: str,
    show_project: bool = False,
) -> str:
    """Render search results as human-readable text."""
    if not results:
        return f'No sessions found matching "{query}".\nRun `nagori list` to see all sessions.'

    lines = [f'Found {len(results)} session(s) matching "{query}":\n']
    for i, r in enumerate(results, 1):
        date_str = r.ended_at.strftime("%Y-%m-%d %H:%M UTC") if r.ended_at else "unknown date"
        short_id = r.session_id[:8]
        proj_tag = f"  [{r.project_id}]" if show_project and r.project_id else ""
        lines.append(f"[{i}] {date_str}  {short_id}  {r.label}  ({r.capture_type}){proj_tag}")
        for snippet in r.snippets[:2]:
            lines.append(f'    > "{snippet}"')

    lines.append("")
    if results:
        first = results[0]
        load_hint = f"nagori load {first.session_id[:8]}"
        if show_project and first.project_id:
            load_hint += f" --project {first.project_id}"
        lines.append(f"Run `nagori load 1` or `{load_hint}` to resume.")
    return "\n".join(lines)


# --- helpers -----------------------------------------------------------------


def _parse_terms(query: str) -> list[str]:
    """Split query into lowercase search terms, ignoring empty strings."""
    return [t.lower() for t in query.split() if t]


def _score(content: str, terms: list[str]) -> tuple[int, list[str]]:
    """
    Count total term occurrences and collect matching snippet lines.

    Returns (match_count, snippets).
    """
    content_lower = content.lower()
    total = sum(content_lower.count(t) for t in terms)
    if total == 0:
        return 0, []

    snippets: list[str] = []
    seen: set[str] = set()
    for line in content.splitlines():
        line_lower = line.lower()
        if any(t in line_lower for t in terms):
            stripped = line.strip()
            # Skip markdown headers and the session header line
            if stripped.startswith("#") or stripped.startswith("**Session:**"):
                continue
            if stripped and stripped not in seen:
                seen.add(stripped)
                snippets.append(stripped[:100])

    return total, snippets


def _parse_field(content: str, field_name: str) -> str | None:
    return _parse_field_util(content, field_name)


def _parse_ended_at(content: str) -> datetime | None:
    return _parse_ended_at_util(content)
