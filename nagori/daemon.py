"""
Process monitor daemon — Spec §4.3.

Single global process that:
  1. Polls all known project registries every 30 seconds
  2. Detects dead Claude Code / OpenCode sessions (kill -0 + name check)
  3. Triggers summarization for dead sessions via resume-based LLM call
  4. Maintains singleton via ~/.nagori/daemon.pid
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

_shutdown_requested = False

logger = logging.getLogger(__name__)

DAEMON_PID_FILE = Path.home() / ".nagori" / "daemon.pid"
PROJECTS_INDEX = Path.home() / ".nagori" / "projects.json"

_DEFAULT_POLL_INTERVAL_S = 30
_DEFAULT_MAX_RETRIES = 1
_DEFAULT_TIMEOUT_S = 120

# --- NAGORI_PROMPT (embedded inline per spec §4.3) ---

NAGORI_PROMPT = """\
Output a handoff summary in the EXACT format below — nothing else, no preamble, no closing remarks.
Your entire response will be saved verbatim as ~/.nagori/sessions/<project-id>/SHORT_TERM.md.

# Nagori — Short-Term Memory
**Session:** {session_id} | **Ended:** {ended_at} | **Type:** auto | **Label:** {label} | **Significant:** <yes or no>

---

## Recent Conversation
<3-5 bullets of key decisions, findings, or context from this session>

---

## Tools Used
<key tool invocations, one per line, e.g. "[Edit] src/auth/callback.ts"; write "None" for non-coding sessions>

---

## Git Changes
<output of: git -C {project_dir} diff HEAD --stat — if nothing, write "No uncommitted changes."; write "N/A" for non-coding sessions>

---

## Next Steps
<what needs to happen next to continue this work; write "None" if this was a casual or social session>

Important: output ONLY the markdown above. Do not add any text before or after it.

=== Significance Guidance ===
Set **Significant:** to "yes" if ANY of the following occurred during this session:
- Meaningful code changes, architecture decisions, or bugs fixed
- A specific commitment or promise was made by any participant
- A new person joined or was introduced to the conversation
- An important discovery, plan, milestone, or insight was reached
- Any event a future reader would want to recall (e.g., a guest made a promise, a key agreement was reached)
Set to "no" for routine check-ins, brief greetings with no real decisions, or trivial exchanges.
This applies to ALL session types — coding work, social chat, ACG/roleplay, and mixed conversations.
"""


def run_daemon() -> int:
    """Main daemon entry point."""
    _ensure_singleton()
    _write_pid_file()
    _setup_signal_handlers()
    _clear_stale_summarizing()

    logger.info("nagori daemon started (pid=%d)", os.getpid())

    try:
        _daemon_loop()
    except KeyboardInterrupt:
        logger.info("nagori daemon interrupted")
    finally:
        _remove_pid_file()

    return 0


def _setup_signal_handlers() -> None:
    """Handle SIGTERM so the PID file is removed on clean shutdown."""
    def _handle_term(signum: int, frame: object) -> None:
        global _shutdown_requested
        logger.info("nagori daemon received SIGTERM — shutting down")
        _shutdown_requested = True
        _remove_pid_file()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_term)


def _clear_stale_summarizing() -> None:
    """
    Clear leftover summarizing[] entries from a previously crashed daemon.

    If the daemon died mid-summarization, the session_id stays in summarizing[]
    forever, preventing any future Stop hooks from re-registering that session.
    Safe to clear on startup: no summarization can be in flight at boot time.
    """
    from nagori.registry import _registry_lock, _write_atomic, read

    projects = _load_projects_index()
    for project_str in projects:
        project = Path(project_str)
        if not project.exists():
            continue
        try:
            with _registry_lock(project):
                data = read(project)
                if data.get("summarizing"):
                    logger.info(
                        "clearing stale summarizing entries for %s: %s",
                        project,
                        data["summarizing"],
                    )
                    data["summarizing"] = []
                    _write_atomic(project, data)
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not clear summarizing for %s: %s", project, exc)


# --- Singleton ---------------------------------------------------------------


def _ensure_singleton() -> None:
    """
    Exit if another daemon is already running.

    Uses O_CREAT|O_EXCL to atomically claim the PID file, eliminating the
    TOCTOU race between existence-check and file creation that the old
    two-step pattern had.
    """
    DAEMON_PID_FILE.parent.mkdir(parents=True, exist_ok=True)

    try:
        # Atomic claim: succeeds only if the file doesn't exist yet.
        fd = os.open(str(DAEMON_PID_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
        # We own the file — _write_pid_file() will overwrite it with our PID.
        return
    except FileExistsError:
        pass  # PID file already present — check the process inside

    # PID file exists.  Inspect it.
    try:
        existing_pid = int(DAEMON_PID_FILE.read_text().strip())
        os.kill(existing_pid, 0)
        logger.info("nagori daemon already running (pid=%d) — exiting", existing_pid)
        sys.exit(0)
    except ProcessLookupError:
        # Stale PID (process gone) — remove and retry the atomic claim once.
        DAEMON_PID_FILE.unlink(missing_ok=True)
        try:
            fd = os.open(str(DAEMON_PID_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
        except FileExistsError:
            # Another process won the race on the retry — yield to it.
            logger.info("nagori daemon lost singleton race on retry — exiting")
            sys.exit(0)
    except PermissionError:
        # Process exists but belongs to a different user.
        logger.error(
            "nagori daemon already running (pid=%d) but owned by a different user — exiting",
            existing_pid,
        )
        sys.exit(1)
    except ValueError:
        # Corrupt PID file — remove and retry.
        DAEMON_PID_FILE.unlink(missing_ok=True)
        try:
            fd = os.open(str(DAEMON_PID_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
        except FileExistsError:
            logger.info("nagori daemon lost singleton race on retry — exiting")
            sys.exit(0)


def _write_pid_file() -> None:
    DAEMON_PID_FILE.write_text(str(os.getpid()))


def _remove_pid_file() -> None:
    DAEMON_PID_FILE.unlink(missing_ok=True)


# --- Main loop ---------------------------------------------------------------


_HEARTBEAT_EVERY = 10  # Log a heartbeat every N poll cycles (every ~5 minutes)


def _daemon_loop() -> None:
    cycle = 0
    while True:
        try:
            _poll_all_projects()
        except Exception as exc:  # noqa: BLE001
            logger.error("daemon poll error: %s", exc, exc_info=True)
        cycle += 1
        if cycle % _HEARTBEAT_EVERY == 0:
            logger.info("nagori daemon heartbeat (pid=%d, cycle=%d)", os.getpid(), cycle)
        from nagori.utils import load_global_config
        poll_interval = int(load_global_config().get("poll_interval_seconds", _DEFAULT_POLL_INTERVAL_S))
        time.sleep(poll_interval)


def _poll_all_projects() -> None:
    projects = _load_projects_index()
    for project_str in projects:
        project = Path(project_str)
        if not project.exists():
            logger.debug("project gone: %s", project)
            continue
        try:
            _poll_project(project)
        except Exception as exc:  # noqa: BLE001
            logger.error("poll error for %s: %s", project, exc, exc_info=True)


def _load_projects_index() -> list[str]:
    try:
        data = json.loads(PROJECTS_INDEX.read_text())
        return data if isinstance(data, list) else []
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _prune_dlq(project: Path) -> None:
    """Prune stale DLQ entries per the configured TTL (default: 7 days)."""
    from nagori.registry import prune_failed_dlq
    from nagori.utils import load_global_config

    cfg = load_global_config()
    ttl_days = int(cfg.get("dlq_ttl_days", 7))
    removed = prune_failed_dlq(project, ttl_days)
    if removed:
        logger.info("pruned %d stale DLQ entries (>%dd) for %s", removed, ttl_days, project)


def _poll_project(project: Path) -> None:
    from nagori.registry import mark_dead, pop_pending, read

    # Remove stale duplicate active entries sharing the same session_id.
    # This accumulates when hook subprocesses each register under their own PID
    # (getppid() falls back to getpid() when a shell intermediary is present).
    _dedup_active(project)

    # Prune stale DLQ entries.  TTL is read from global config (default: 7 days).
    _prune_dlq(project)

    data = read(project)

    # Detect dead sessions in active map
    for pid_str, entry in list(data["active"].items()):
        pid = int(pid_str)
        if _is_dead(pid, entry.get("tool", "claude-code")):
            logger.info(
                "session dead: pid=%d session=%s project=%s",
                pid,
                entry.get("session_id"),
                project,
            )
            mark_dead(project, pid)

    # Process pending_summary queue.
    # Snapshot the count *before* processing so retried items re-queued during
    # this cycle are not immediately picked up again — they wait until next poll.
    from nagori.registry import read as _read_current

    pending_count = len(_read_current(project).get("pending_summary", []))
    for _ in range(pending_count):
        item = pop_pending(project)
        if item is None:
            break
        _summarize(project, item)


def _dedup_active(project: Path) -> None:
    """
    Remove duplicate active entries that share the same session_id.

    When Stop hooks fire via a shell intermediary (sh -c "nagori update-registry"),
    each invocation has a unique parent-shell PID.  getppid() falls back to getpid()
    in that case, so every response creates a new active entry.  We keep the most
    recently seen entry per session_id and drop the rest without queuing them.
    """
    from nagori.registry import _registry_lock, _write_atomic, read

    try:
        with _registry_lock(project):
            data = read(project)
            by_session: dict[str, list[str]] = {}
            for pid_str, entry in data["active"].items():
                sid = entry.get("session_id", "")
                by_session.setdefault(sid, []).append(pid_str)

            changed = False
            for sid, pids in by_session.items():
                if len(pids) <= 1:
                    continue
                # Keep the entry with the most recent last_seen; drop the rest.
                pids.sort(
                    key=lambda p: data["active"][p].get("last_seen", ""),
                    reverse=True,
                )
                for stale_pid in pids[1:]:
                    logger.debug(
                        "removing stale duplicate active entry pid=%s for session %s",
                        stale_pid, sid,
                    )
                    data["active"].pop(stale_pid)
                    changed = True

            if changed:
                _write_atomic(project, data)
    except Exception as exc:  # noqa: BLE001
        logger.debug("_dedup_active error for %s: %s", project, exc)


def _is_dead(pid: int, tool: str) -> bool:
    """
    Returns True if the process is gone or doesn't match the expected tool.

    Spec §4.3: kill -0 + name check to guard against PID reuse.
    """
    if pid <= 0:
        # os.kill(0, 0) signals the whole process group; os.kill(-1, 0) signals
        # everything. Treat invalid PIDs as dead to avoid unintended behavior.
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # Process exists but we can't signal it — treat as alive
        return False

    # Process is alive — verify it's actually the right tool
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=2,
        )
        cmd = result.stdout.strip().lower()
        tool_lower = tool.lower()
        # Match by binary name: "claude" or "opencode"
        binary = "opencode" if "opencode" in tool_lower else "claude"
        if binary not in cmd:
            logger.info(
                "PID %d reused by different process ('%s') — treating as dead",
                pid,
                cmd[:60],
            )
            return True
    except (subprocess.TimeoutExpired, OSError):
        pass  # Can't verify name — assume alive to be safe

    return False


# --- Summarization -----------------------------------------------------------


def _is_transcript_too_small(item: dict) -> bool:
    """
    Return True if the session content is below the configured minimum size.

    - Claude Code: checks the JSONL transcript file size on disk.
    - OpenCode: queries SUM(LENGTH(data)) across message rows in SQLite —
      no local file needed.

    Returns False (don't skip) when the size cannot be determined or the
    tool is unrecognised.

    Config key: min_transcript_size_bytes (default: 500)
    Set to 0 to disable the check entirely.
    """
    from nagori.utils import load_global_config

    cfg = load_global_config()
    min_bytes = int(cfg.get("min_transcript_size_bytes", 500))
    if min_bytes <= 0:
        return False

    tool = item.get("tool", "claude-code")

    if tool == "opencode":
        session_id = item.get("session_id", "")
        if not session_id:
            return False
        from nagori.hook_opencode import _get_opencode_message_size
        size = _get_opencode_message_size(session_id)
        if size is None:
            return False  # DB unavailable — don't skip
        return size < min_bytes

    # Claude Code (and any other tool with a transcript file)
    transcript = item.get("transcript_path", "")
    if not transcript:
        return False

    try:
        size = Path(transcript).stat().st_size
        return size < min_bytes
    except OSError:
        return False  # Can't stat — don't skip; let summarization attempt it


def _summarize(project: Path, item: dict) -> None:
    """
    Summarize a dead session via the LLM resume pattern (Spec §4.3).

    Retries up to summarization_max_retries times (config, default 1).
    On final failure, moves to DLQ.
    """
    from nagori.registry import move_to_failed
    from nagori.utils import load_global_config

    max_retries = int(load_global_config().get("summarization_max_retries", _DEFAULT_MAX_RETRIES))
    retry_count = item.get("retry_count", 0)
    session_id = item.get("session_id", "unknown")
    tool = item.get("tool", "claude-code")
    ended_at = item.get("ended_at", "unknown")

    # Skip summarization if transcript is below the configured minimum size.
    # Avoids spending tokens on sessions that were opened and immediately closed.
    if _is_transcript_too_small(item):
        logger.info(
            "skipping summarization for session %s (transcript below min_transcript_size_bytes)",
            session_id,
        )
        return

    # Resolve the label for the prompt.
    # If the user named the session, instruct the LLM to use that label verbatim.
    # Otherwise, ask the LLM to generate a 3-5 word description.
    custom_label = item.get("custom_label", "").strip()
    if custom_label:
        label = f"{custom_label} (use this label exactly — do not change it)"
    else:
        label = "<3-5 word description>"

    # str.format() substitutes values in a single pass — it does NOT re-parse
    # the substituted text for more format specs, so braces inside session_id,
    # ended_at, or the project path are passed through literally without error.
    prompt = NAGORI_PROMPT.format(
        session_id=session_id,
        ended_at=ended_at,
        project_dir=str(project),
        label=label,
    )

    from nagori.registry import mark_summarizing, unmark_summarizing

    mark_summarizing(project, session_id)
    try:
        if tool == "claude-code":
            _summarize_claude_code(project, item, prompt)
        elif tool == "opencode":
            _summarize_opencode(project, item, prompt)
        else:
            logger.warning(
                "unknown tool '%s' for session %s — moving to DLQ", tool, session_id
            )
            move_to_failed(project, item)
            return  # No retry for unknown tools

        # Summarization succeeded — push sessions to remote if sync is configured.
        from nagori.sync import (
            is_sync_active,
            sync_push,
            record_sync_failure,
            clear_sync_failures,
        )
        if is_sync_active():
            try:
                sync_push()
                clear_sync_failures()
                logger.debug("session sync pushed for %s", project)
            except Exception as sync_exc:  # noqa: BLE001
                record_sync_failure(str(sync_exc), operation="push")
                logger.warning("session sync push failed: %s", sync_exc)

    except Exception as exc:  # noqa: BLE001
        logger.error("summarization failed (attempt %d) session=%s project=%s: %s", retry_count + 1, session_id, project, exc)
        retry_count += 1
        item["retry_count"] = retry_count

        if retry_count >= max_retries:
            logger.error(
                "session %s project=%s exceeded max retries — moving to DLQ", session_id, project
            )
            move_to_failed(project, item)
        else:
            # Re-queue for next poll cycle
            from nagori.registry import push_pending

            push_pending(project, item)
    finally:
        # Always unmark — whether success, failure, or DLQ
        unmark_summarizing(project, session_id)


def _get_claude_bin() -> str:
    """
    Resolve the claude binary path.

    Priority:
    1. ~/.nagori/config.json claude_bin_path (set at install time with full PATH)
    2. shutil.which (works when daemon has correct PATH)
    3. Fallback literal "claude" (will fail if not in PATH)
    """
    import shutil

    config_path = Path.home() / ".nagori" / "config.json"
    if config_path.exists():
        try:
            cfg = json.loads(config_path.read_text())
            configured = cfg.get("claude_bin_path", "")
            if configured and Path(configured).is_file():
                return configured
        except (json.JSONDecodeError, OSError):
            pass

    found = shutil.which("claude")
    return found or "claude"


def _resume_cwd(item: dict, fallback: Path) -> Path:
    """
    Return the cwd to use for `claude --resume`.

    Claude Code stores sessions under ~/.claude/projects/<project-key>/ where
    <project-key> = cwd.replace('/', '-').  The --resume lookup is project-scoped:
    it only finds a session if the cwd maps to the same project key as the JSONL.

    We derive the correct cwd from transcript_path by reversing the encoding.
    Falls back to the registered project dir if derivation fails or the path
    doesn't exist (handles project dirs containing dashes in their names).
    """
    transcript = item.get("transcript_path", "")
    if not transcript:
        return fallback

    # Extract the project key embedded in the transcript path:
    # ~/.claude/projects/<project-key>/<session-id>.jsonl
    projects_marker = "/.claude/projects/"
    idx = transcript.find(projects_marker)
    if idx == -1:
        return fallback

    after = transcript[idx + len(projects_marker):]
    project_key = after.split("/")[0]  # e.g. "-Users-alice-workspace-assistant"

    if not project_key.startswith("-"):
        return fallback

    # Reverse the Claude encoding: strip leading -, replace - with /
    # This is unambiguous when directory names contain no dashes.
    # For names with dashes we check existence and fall back if needed.
    restored = "/" + project_key[1:].replace("-", "/")
    restored_path = Path(restored)
    if restored_path.is_dir():
        return restored_path

    logger.debug(
        "could not reverse transcript project key %r → %s (dir missing) — "
        "falling back to registered project dir",
        project_key,
        restored,
    )
    return fallback


def _summarize_claude_code(project: Path, item: dict, prompt: str) -> None:
    """Resume the Claude Code session and ask it to write SHORT_TERM.md."""
    session_id = item["session_id"]
    claude_bin = _get_claude_bin()

    # claude --resume is project-scoped: it searches only the project dir
    # that corresponds to the cwd.  Use the directory derived from
    # transcript_path (where the JSONL actually lives) rather than the
    # nagori project dir — they may differ when a session was started in
    # one project but the Stop hook registered it under another.
    resume_cwd = _resume_cwd(item, project)
    if resume_cwd != project:
        logger.debug(
            "resume cwd adjusted: %s → %s (derived from transcript_path)",
            project,
            resume_cwd,
        )

    from nagori.utils import load_global_config
    cfg = load_global_config()
    model = cfg.get("claude_summarization_model", "haiku")

    cmd = [
        claude_bin,
        "--resume", session_id,
        "--print", prompt,
        "--permission-mode", "bypassPermissions",
        "--no-session-persistence",
        "--model", model,
        "--max-budget-usd", "0.30",
    ]
    # Note: --bare is NOT used here — it would block OAuth authentication.
    # Recursion prevention: mark_summarizing() in the caller ensures the Stop
    # hook skips re-registration while this session is being summarized.

    timeout_s = int(cfg.get("summarization_timeout_seconds", _DEFAULT_TIMEOUT_S))
    logger.info("summarizing claude-code session %s project=%s", session_id, project)
    result = subprocess.run(
        cmd,
        cwd=str(resume_cwd),
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"claude --resume failed (exit {result.returncode}): {result.stderr[:200]}"
        )

    # LLM outputs the SHORT_TERM.md content to stdout.
    # The daemon writes it — avoids the .claude/ write-protection issue.
    content = result.stdout.strip()
    if not content:
        raise RuntimeError("claude --resume produced empty output — no summary written")
    if not content.startswith("# Nagori"):
        raise RuntimeError(
            f"LLM output doesn't look like a nagori summary "
            f"(expected '# Nagori …', got: {content[:80]!r})"
        )

    from nagori.utils import nagori_sessions_dir, resolve_project_id
    project_id = resolve_project_id(project)
    sessions_dir = nagori_sessions_dir(project_id)
    short_term = sessions_dir / "SHORT_TERM.md"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    short_term.write_text(content + "\n")

    # Also save timestamped archive copy
    _archive_copy(project, session_id, content)

    logger.info("summarization complete for session %s → %s", session_id, short_term)


def _summarize_opencode(project: Path, item: dict, prompt: str) -> None:
    """Resume the OpenCode session and ask it to write SHORT_TERM.md."""
    session_id = item["session_id"]

    # For OpenCode: if no session_id stored, look up from SQLite
    if not session_id or session_id == "unknown":
        session_id = _lookup_opencode_session(str(project))
        if not session_id:
            raise RuntimeError(f"Could not find OpenCode session for {project}")

    from nagori.utils import load_global_config
    cfg = load_global_config()
    model = cfg.get("opencode_summarization_model")

    cmd = ["opencode", "run", "--session", session_id]
    if model:
        cmd += ["--model", model]
    cmd.append(prompt)

    timeout_s = int(cfg.get("summarization_timeout_seconds", _DEFAULT_TIMEOUT_S))
    logger.info("summarizing opencode session %s project=%s model=%s", session_id, project, model or "default")
    result = subprocess.run(
        cmd,
        cwd=str(project),
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"opencode run failed (exit {result.returncode}): {result.stderr[:200]}"
        )

    # opencode run streams the LLM response to stdout, same as claude --resume.
    # Capture and write it — the daemon writes the file to avoid .claude/ write-protection.
    content = result.stdout.strip()
    if not content:
        raise RuntimeError("opencode run produced empty output — no summary written")
    if not content.startswith("# Nagori"):
        raise RuntimeError(
            f"LLM output doesn't look like a nagori summary "
            f"(expected '# Nagori …', got: {content[:80]!r})"
        )

    from nagori.utils import nagori_sessions_dir, resolve_project_id
    project_id = resolve_project_id(project)
    sessions_dir = nagori_sessions_dir(project_id)
    short_term = sessions_dir / "SHORT_TERM.md"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    short_term.write_text(content + "\n")

    _archive_copy(project, session_id, content)

    logger.info("summarization complete for opencode session %s → %s", session_id, short_term)


def _archive_copy(project: Path, session_id: str, content: str) -> None:
    """
    Save a timestamped archive copy of the summary.

    Naming: <ISO-timestamp>-<session-id-short>.md
    """
    import re
    from datetime import datetime, timezone

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M")
    session_short = session_id[:8] if len(session_id) > 8 else session_id

    # Extract label from content for richer filename (optional)
    label = ""
    match = re.search(r"\*\*Label:\*\*\s+([^\n|]+)", content)
    if match:
        raw = match.group(1).strip()
        # Slugify: lowercase, keep alphanum and hyphens
        label = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")[:30]

    filename = f"{ts}-{session_short}"
    if label:
        filename += f"-{label}"
    filename += ".md"

    from nagori.utils import nagori_sessions_dir, resolve_project_id
    project_id = resolve_project_id(project)
    archive_dir = nagori_sessions_dir(project_id) / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    (archive_dir / filename).write_text(content + "\n")
    logger.debug("archive copy saved: %s", filename)


def _lookup_opencode_session(project_dir: str) -> str | None:
    """
    Look up the most recent OpenCode session_id for a project directory.

    Spec §4.4 / §4.3: SELECT id FROM session WHERE directory = ? ORDER BY time_updated DESC LIMIT 1
    """
    import sqlite3

    from nagori.hook_opencode import _opencode_db_path

    db_path = _opencode_db_path()

    if not db_path.exists():
        logger.warning("OpenCode SQLite not found at %s", db_path)
        return None

    try:
        with sqlite3.connect(str(db_path), timeout=5) as conn:
            cursor = conn.execute(
                "SELECT id FROM session WHERE directory = ? ORDER BY time_updated DESC LIMIT 1",
                (project_dir,),
            )
            row = cursor.fetchone()
            return row[0] if row else None
    except sqlite3.Error as exc:
        logger.error("OpenCode SQLite lookup failed: %s", exc)
        return None
