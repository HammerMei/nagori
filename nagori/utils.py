"""
Shared utilities used across nagori modules.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone


def parse_field(content: str, field_name: str) -> str | None:
    """Extract a **FieldName:** value from a Nagori markdown header."""
    match = re.search(
        rf"\*\*{re.escape(field_name)}:\*\*\s+([^\n|]+)",
        content,
    )
    return match.group(1).strip() if match else None


def parse_ended_at(content: str) -> datetime | None:
    """Parse the **Ended:** ISO-8601 timestamp from SHORT_TERM.md content."""
    raw = parse_field(content, "Ended")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def format_age(age_s: float) -> str:
    """Format an age in seconds as a short human-readable string."""
    if age_s < 60:
        return f"{int(age_s)}s ago"
    elif age_s < 3600:
        return f"{int(age_s / 60)}m ago"
    elif age_s < 86400:
        return f"{int(age_s / 3600)}h ago"
    else:
        return f"{int(age_s / 86400)}d ago"
