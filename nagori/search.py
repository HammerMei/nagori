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


@dataclass
class SearchResult:
    path: Path
    session_id: str
    label: str
    ended_at: datetime | None
    capture_type: str          # "auto" | "on-demand"
    match_count: int
    snippets: list[str]        # matching lines (truncated)


def search_archive(project: Path, query: str, max_results: int = 10) -> list[SearchResult]:
    """
    Search session archive for files matching `query`.

    Returns results sorted by match_count DESC, then ended_at DESC.
    """
    archive_dir = project / ".claude" / "context" / "archive" / "sessions"
    if not archive_dir.exists():
        return []

    terms = _parse_terms(query)
    if not terms:
        return []

    results: list[SearchResult] = []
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
        ))

    results.sort(key=lambda r: (
        -r.match_count,
        -(r.ended_at.timestamp() if r.ended_at else 0),
    ))
    return results[:max_results]


def format_results(results: list[SearchResult], query: str) -> str:
    """Render search results as human-readable text."""
    if not results:
        return f'No sessions found matching "{query}".\nRun `/nagori list` to see all sessions.'

    lines = [f'Found {len(results)} session(s) matching "{query}":\n']
    for i, r in enumerate(results, 1):
        date_str = r.ended_at.strftime("%Y-%m-%d %H:%M UTC") if r.ended_at else "unknown date"
        short_id = r.session_id[:8]
        lines.append(f"[{i}] {date_str}  {short_id}  {r.label}  ({r.capture_type})")
        for snippet in r.snippets[:2]:
            lines.append(f'    > "{snippet}"')

    lines.append("")
    if results:
        first = results[0]
        lines.append(
            f"Run `nagori load 1` or `nagori load {first.session_id[:8]}` to resume."
        )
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
    """Extract a **FieldName:** value from the SHORT_TERM header."""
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
