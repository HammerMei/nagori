"""
Shared utilities used across nagori modules.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

# Module-level variable — patchable in tests via unittest.mock.patch
NAGORI_ROOT = Path.home() / ".nagori"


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


def slugify(text: str) -> str:
    """Convert a string to a safe, lowercase directory name."""
    text = str(text).lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = text.strip("-")
    return text or "unknown"


# Process-lifetime cache for global config.  Keyed on NAGORI_ROOT so tests
# that patch the root to a different tmp dir automatically get a fresh read.
_global_config_cache: tuple | None = None  # (NAGORI_ROOT, dict)


def load_global_config() -> dict:
    """Load ~/.nagori/config.json.  Returns {} if missing or malformed.

    Result is cached for the lifetime of the process (per NAGORI_ROOT path).
    Hook invocations are short-lived single-process runs so the cache never
    goes stale in production.  Tests that patch NAGORI_ROOT get a fresh read
    automatically because the cache key changes.
    """
    global _global_config_cache
    if _global_config_cache is not None and _global_config_cache[0] == NAGORI_ROOT:
        return _global_config_cache[1]
    cfg_path = NAGORI_ROOT / "config.json"
    try:
        result = json.loads(cfg_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        result = {}
    _global_config_cache = (NAGORI_ROOT, result)
    return result


def load_project_config(project: Path) -> dict:
    """Load <project>/.nagori/config.json. Returns {} if missing or malformed."""
    cfg_path = Path(project) / ".nagori" / "config.json"
    try:
        return json.loads(cfg_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def resolve_project_id(
    project: Path,
    project_config: dict | None = None,
    global_config: dict | None = None,
) -> str:
    """
    Resolve the project ID for a project directory.

    Priority order:
    1. Per-project .nagori/config.json → project_id  (explicit override)
    2. project_base_dirs match         → relative path slug  (e.g. "myapp")
    3. Relative-to-home path slug      → collision-safe default (e.g. "workspace-myapp")
    4. Slugified full path             → ultimate fallback for outside-home projects

    Step 3 replaces the old bare-basename default to prevent two projects with the
    same directory name (e.g. ~/work/myapp and ~/personal/myapp) from silently
    sharing the same session state and SHORT_TERM.md.

    Migration note: if you relied on the old basename IDs and want to preserve them,
    set project_id explicitly in <project>/.nagori/config.json.
    """
    project = Path(project).resolve()

    if project_config is None:
        project_config = load_project_config(project)
    if global_config is None:
        global_config = load_global_config()

    # 1. Explicit per-project override
    if "project_id" in project_config:
        return project_config["project_id"]

    # 2. project_base_dirs match → relative path slug
    for base_str in global_config.get("project_base_dirs", []):
        base = Path(base_str).expanduser().resolve()
        try:
            rel = project.relative_to(base)
            project_id = slugify(str(rel))
            if project_id and project_id != "unknown":
                return project_id
        except ValueError:
            continue

    # 3. Relative-to-home path slug — collision-safe with no configuration required.
    #    ~/workspace/myapp → "workspace-myapp"
    #    ~/personal/myapp  → "personal-myapp"
    #    ~/myapp           → "myapp"  (same as old basename for top-level projects)
    home = Path.home()
    try:
        rel = project.relative_to(home)
        project_id = slugify(str(rel))
        if project_id and project_id != "unknown":
            return project_id
    except ValueError:
        pass

    # 4. Full path slug (ultimate fallback for projects outside the home directory)
    return slugify(str(project))


def nagori_state_dir(project_id: str) -> Path:
    """Return ~/.nagori/state/<project-id>/."""
    return NAGORI_ROOT / "state" / project_id


def nagori_sessions_dir(project_id: str) -> Path:
    """Return ~/.nagori/sessions/<project-id>/."""
    return NAGORI_ROOT / "sessions" / project_id


def is_project_enabled(project: Path) -> bool:
    """
    Return True if nagori should track this project.

    Check order:
    1. ~/.nagori/ must exist (nagori globally installed) — else False
    2. Per-project .nagori/config.json → nagori_enabled: false → False
    3. Global ignore_project_patterns → fnmatch against project path → False
    4. Default: True (opt-out model — track everything unless told otherwise)
    """
    import fnmatch

    project = Path(project).resolve()

    # 1. Nagori must be globally installed
    if not NAGORI_ROOT.exists():
        return False

    # 2. Per-project opt-out
    project_cfg = load_project_config(project)
    if not project_cfg.get("nagori_enabled", True):
        return False

    # 3. Global ignore patterns
    global_cfg = load_global_config()
    for pattern in global_cfg.get("ignore_project_patterns", []):
        expanded = str(Path(pattern).expanduser().resolve())
        if fnmatch.fnmatch(str(project), expanded):
            return False

    return True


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
