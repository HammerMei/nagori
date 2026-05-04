"""
nagori CLI — entry point for all nagori commands.

Commands:
  nagori skip-session --cwd <dir>     Mark current session as skip_capture
  nagori capture-session --cwd <dir>  Re-enable capture for current session
  nagori stop-hook                    Run Stop hook logic (reads JSON from stdin)
  nagori inject-hook                  Run UserPromptSubmit hook (reads JSON from stdin)
  nagori daemon                       Run the process monitor daemon
  nagori status --cwd <dir>           Show active session info for a directory
  nagori search <query> [--cwd <dir>] Search session archive by keyword
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


def _find_project(cwd: Path | str) -> Path:
    """
    Walk up from cwd to find the project root (directory containing .claude/).
    If not found, use cwd itself.
    """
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


def cmd_skip_session(args: argparse.Namespace) -> int:
    from nagori.registry import set_skip_capture

    cwd = Path(args.cwd).resolve()
    project = _find_project(cwd)
    session_id = set_skip_capture(project, cwd, value=True)
    if session_id is None:
        print(
            f"No active session found for {cwd}. "
            "Is nagori watching this project?",
            file=sys.stderr,
        )
        return 1
    print(f"skip_capture=true set for session {session_id}")
    return 0


def cmd_help(args: argparse.Namespace) -> int:
    print("""\
nagori — short-term memory for agent sessions

SESSION MANAGEMENT
  nagori status                      Show active session info for current project
  nagori name-session <label>        Set a custom label (used in summarization)
  nagori skip-session                Skip auto-summarization for this session
  nagori capture-session             Re-enable auto-summarization for this session

BROWSING SESSIONS
  nagori list                        List recent sessions (significant only)
  nagori list --include-trivial      Include trivial sessions
  nagori list --all                  List sessions across all projects
  nagori load                        Show current handoff (SHORT_TERM.md)
  nagori load <n|id|label>           Load a specific session by index, ID, or label
  nagori search <terms>              Search session archives by keyword

DAEMON
  nagori daemon start                Start background daemon
  nagori daemon stop                 Stop daemon
  nagori daemon restart              Restart daemon
  nagori daemon status               Show daemon status

SYNC
  nagori sync setup --remote <url>   Initialize git-based cross-machine sync
  nagori sync clone --remote <url>   Clone sessions from remote on a new machine
  nagori sync enable / disable       Toggle sync
  nagori sync status                 Show sync config and recent failures

CONFIG  (~/.nagori/config.json)
  claude_summarization_model         Model for Claude Code summarization (default: haiku)
  opencode_summarization_model       Model for OpenCode summarization (default: none)
  min_transcript_size_bytes          Skip summarization below this size (default: 0 = off)
  dlq_ttl_days                       Days to keep failed summaries in DLQ (default: 7)

Run `nagori <command> --help` for full flag details.
""")
    return 0


def cmd_name_session(args: argparse.Namespace) -> int:
    from nagori.registry import set_custom_label

    cwd = Path(args.cwd).resolve()
    project = _find_project(cwd)
    label = " ".join(args.label).strip()
    if not label:
        print("Label cannot be empty.", file=sys.stderr)
        return 1
    session_id = set_custom_label(project, cwd, label)
    if session_id is None:
        print(
            f"No active session found for {cwd}. "
            "Is nagori watching this project?",
            file=sys.stderr,
        )
        return 1
    print(f"Label set to \"{label}\" for session {session_id}")
    return 0


def cmd_capture_session(args: argparse.Namespace) -> int:
    from nagori.registry import set_skip_capture

    cwd = Path(args.cwd).resolve()
    project = _find_project(cwd)
    session_id = set_skip_capture(project, cwd, value=False)
    if session_id is None:
        print(
            f"No active session found for {cwd}. "
            "Is nagori watching this project?",
            file=sys.stderr,
        )
        return 1
    print(f"skip_capture=false set for session {session_id} — auto-capture re-enabled")
    return 0


def cmd_oc_register(args: argparse.Namespace) -> int:
    from nagori.hook_opencode import run_oc_register

    return run_oc_register(args.session_id, args.pid)


def cmd_stop_hook(args: argparse.Namespace) -> int:
    from nagori.hook_stop import run_stop_hook

    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        logger.error("Failed to parse stop hook stdin: %s", exc)
        return 1
    return run_stop_hook(payload)


def cmd_inject_hook(args: argparse.Namespace) -> int:
    from nagori.hook_inject import run_inject_hook

    try:
        # Use readline() instead of json.load(sys.stdin) so we stop reading at
        # the first newline rather than waiting for EOF.  Some harnesses (e.g.
        # OpenClaude) keep stdin open when requestPrompt is configured, which
        # causes json.load() to block indefinitely.  The hook protocol sends
        # exactly one JSON line followed by '\n', so readline() is sufficient.
        line = sys.stdin.readline()
        payload = json.loads(line)
    except json.JSONDecodeError as exc:
        logger.error("Failed to parse inject hook stdin: %s", exc)
        return 1
    return run_inject_hook(payload)


def cmd_daemon(args: argparse.Namespace) -> int:
    """Run daemon in foreground (used by launchd/systemd or directly)."""
    from nagori.daemon import run_daemon

    return run_daemon()


def _daemon_pid_file():
    from nagori.daemon import DAEMON_PID_FILE
    return DAEMON_PID_FILE


def _read_daemon_pid() -> int | None:
    pid_file = _daemon_pid_file()
    if not pid_file.exists():
        return None
    try:
        return int(pid_file.read_text().strip())
    except (ValueError, OSError):
        return None


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # process exists, we just can't signal it


def _nagori_cmd() -> list[str]:
    """Return a command list to invoke 'nagori' (cross-platform)."""
    import shutil
    bin_path = shutil.which("nagori")
    if bin_path:
        return [bin_path]
    # Fallback: run as module (always works when installed via pip install -e .)
    return [sys.executable, "-m", "nagori.cli"]


def cmd_daemon_start(args: argparse.Namespace) -> int:
    import subprocess
    import time

    pid = _read_daemon_pid()
    if pid and _is_pid_alive(pid):
        print(f"nagori daemon is already running (pid={pid})")
        return 0

    log_path = Path.home() / ".nagori" / "daemon.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = open(log_path, "a")  # noqa: WPS515 — intentionally kept open for Popen

    cmd = _nagori_cmd() + ["daemon"]
    # Force INFO level in the daemon subprocess so all activity is logged.
    # The parent process (hooks) may run at WARNING, but the daemon needs INFO.
    daemon_env = {**os.environ, "NAGORI_LOG_LEVEL": "INFO"}
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=log_file,
        stderr=log_file,
        start_new_session=True,  # detach from terminal, cross-platform
        env=daemon_env,
    )
    log_file.close()

    # Wait up to 2s for the daemon to write its PID file
    for _ in range(20):
        time.sleep(0.1)
        pid = _read_daemon_pid()
        if pid and _is_pid_alive(pid):
            print(f"nagori daemon started (pid={pid})")
            return 0

    print(
        "nagori daemon may have failed to start — "
        f"check logs or run `nagori daemon` directly",
        file=sys.stderr,
    )
    return 1


def cmd_daemon_stop(args: argparse.Namespace) -> int:
    import signal
    import time

    pid = _read_daemon_pid()
    if not pid or not _is_pid_alive(pid):
        print("nagori daemon is not running")
        return 0

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        print("nagori daemon is not running")
        return 0

    # Wait up to 5s for clean shutdown
    for _ in range(50):
        time.sleep(0.1)
        if not _is_pid_alive(pid):
            print(f"nagori daemon stopped (was pid={pid})")
            return 0

    print(
        f"Daemon (pid={pid}) did not stop within 5s — "
        "try `kill -9 <pid>` manually",
        file=sys.stderr,
    )
    return 1


def cmd_daemon_restart(args: argparse.Namespace) -> int:
    rc = cmd_daemon_stop(args)
    if rc != 0:
        return rc
    return cmd_daemon_start(args)


def cmd_daemon_status(args: argparse.Namespace) -> int:
    pid = _read_daemon_pid()
    pid_file = _daemon_pid_file()

    if not pid:
        print("nagori daemon: not running (no PID file)")
        return 0

    if _is_pid_alive(pid):
        print(f"nagori daemon: running (pid={pid})")
    else:
        print(f"nagori daemon: not running (stale PID file: {pid_file})")
    return 0


def cmd_list_sessions(args: argparse.Namespace) -> int:
    from nagori.archive import list_sessions, format_list

    cwd = Path(args.cwd).resolve()
    project = _find_project(cwd)
    all_projects = getattr(args, "all_projects", False)
    project_id = getattr(args, "project_id", None)
    include_trivial = getattr(args, "include_trivial", False)

    entries = list_sessions(
        project,
        limit=args.limit,
        all_projects=all_projects,
        project_id=project_id,
        include_trivial=include_trivial,
    )
    print(format_list(entries, project, show_project=all_projects or bool(project_id)))
    return 0


def cmd_show_session(args: argparse.Namespace) -> int:
    from nagori.archive import list_sessions, resolve_session
    from nagori.utils import nagori_sessions_dir, resolve_project_id

    cwd = Path(args.cwd).resolve()
    project = _find_project(cwd)
    selector = args.selector
    target_project_id = getattr(args, "project_id", None)

    # "latest" → SHORT_TERM.md for the resolved project
    if not selector or selector.lower() == "latest":
        pid = target_project_id or resolve_project_id(project)
        short_term = nagori_sessions_dir(pid) / "SHORT_TERM.md"
        if not short_term.exists():
            print("No current handoff found. Run `/handoff` to create one.", file=sys.stderr)
            return 1
        print(short_term.read_text())
        return 0

    entries = list_sessions(
        project,
        limit=200,
        project_id=target_project_id,
    )
    entry = resolve_session(entries, selector)

    if entry is None:
        print(
            f'No session found matching "{selector}". '
            "Run `nagori list` to see available sessions.",
            file=sys.stderr,
        )
        return 1

    print(entry.path.read_text())
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    from nagori.search import search_archive, format_results

    cwd = Path(args.cwd).resolve()
    project = _find_project(cwd)
    query = " ".join(args.query)
    all_projects = getattr(args, "all_projects", False)
    project_id = getattr(args, "project_id", None)

    results = search_archive(
        project,
        query,
        max_results=args.max_results,
        all_projects=all_projects,
        project_id=project_id,
    )
    print(format_results(results, query, show_project=all_projects or bool(project_id)))
    return 0


def cmd_project_id(args: argparse.Namespace) -> int:
    """Print the resolved project_id for a directory — used by skills and scripts."""
    from nagori.utils import resolve_project_id, nagori_sessions_dir

    cwd = Path(args.cwd).resolve()
    project = _find_project(cwd)
    project_id = resolve_project_id(project)

    if getattr(args, "sessions_dir", False):
        print(nagori_sessions_dir(project_id))
    else:
        print(project_id)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    from nagori.registry import read

    cwd = Path(args.cwd).resolve()
    project = _find_project(cwd)
    data = read(project)

    cwd_str = str(cwd)
    active = [
        v
        for v in data["active"].values()
        if str(Path(v.get("project", "")).resolve()) == cwd_str
    ]
    pending = [
        v
        for v in data.get("pending_summary", [])
        if str(Path(v.get("project", "")).resolve()) == cwd_str
    ]

    if not active and not pending:
        print(f"No nagori sessions found for {cwd}")
        return 0

    if active:
        print("Active sessions:")
        for entry in active:
            skip = " [skip_capture]" if entry.get("skip_capture") else ""
            print(
                f"  PID {entry['pid']}  session={entry['session_id']}"
                f"  started={entry['started_at']}{skip}"
            )
    if pending:
        print("Pending summary:")
        for entry in pending:
            print(
                f"  session={entry['session_id']}  ended={entry.get('ended_at', '?')}"
                f"  retries={entry.get('retry_count', 0)}"
            )
    return 0


def cmd_retry_failed(args: argparse.Namespace) -> int:
    """
    Move items from pending_summary_failed back into pending_summary for retry.

    Resets retry_count=0 so the daemon gives each item a fresh MAX_RETRIES attempts.
    """
    from nagori.registry import requeue_failed

    cwd = Path(getattr(args, "cwd", ".")).resolve()
    project = _find_project(cwd)

    session_id = getattr(args, "session_id", None)
    requeue_all = getattr(args, "all", False)

    if not session_id and not requeue_all:
        print(
            "Specify --session-id <id> to retry one session, or --all to retry all.",
            file=sys.stderr,
        )
        return 1

    count = requeue_failed(project, session_id=session_id)
    if count == 0:
        if session_id:
            print(
                f"No DLQ entry found for session {session_id}.",
                file=sys.stderr,
            )
        else:
            print("No DLQ entries to retry.")
        return 0

    noun = "item" if count == 1 else "items"
    target = f"session {session_id}" if session_id else "all sessions"
    print(f"Re-queued {count} {noun} ({target}) — daemon will retry on next poll cycle.")
    return 0


def cmd_sync_setup(args: argparse.Namespace) -> int:
    from nagori.sync import setup_sync

    try:
        setup_sync(args.remote)
        print(f"✅ Sync configured — remote: {args.remote}")
        print("Sessions will be pushed after each summarization.")
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def cmd_sync_clone(args: argparse.Namespace) -> int:
    from nagori.sync import clone_sync

    try:
        clone_sync(args.remote)
        print(f"✅ Sessions cloned from {args.remote}")
        print("Sync enabled — sessions will be pushed after each summarization.")
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def cmd_sync_enable(args: argparse.Namespace) -> int:
    from nagori.sync import enable_sync, get_sync_config

    cfg = get_sync_config()
    if not cfg["remote"]:
        print(
            "No remote configured. Run `nagori sync setup --remote <url>` first.",
            file=sys.stderr,
        )
        return 1
    enable_sync()
    print(f"✅ Sync enabled — remote: {cfg['remote']}")
    return 0


def cmd_sync_disable(args: argparse.Namespace) -> int:
    from nagori.sync import disable_sync

    disable_sync()
    print("Sync disabled. Sessions will no longer be pushed or pulled automatically.")
    return 0


def cmd_sync_suppress(args: argparse.Namespace) -> int:
    from nagori.sync import suppress_warnings

    try:
        until = suppress_warnings(args.duration)
        print(
            f"Sync failure warnings suppressed until "
            f"{until.strftime('%Y-%m-%d %H:%M UTC')}."
        )
        return 0
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def cmd_sync_unsuppress(args: argparse.Namespace) -> int:
    from nagori.sync import unsuppress_warnings

    unsuppress_warnings()
    print("Warning suppression cleared — sync failure warnings will resume.")
    return 0


def cmd_sync_status(args: argparse.Namespace) -> int:
    from nagori.sync import sync_status_text

    print(sync_status_text())
    return 0


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("NAGORI_LOG_LEVEL", "WARNING"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    parser = argparse.ArgumentParser(
        prog="nagori",
        description="Short-term memory for agent sessions",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # help — user-facing cheat sheet
    subparsers.add_parser(
        "help",
        help="Show a summary of user-facing commands",
    ).set_defaults(func=cmd_help)

    # skip-session
    p_skip = subparsers.add_parser(
        "skip-session",
        help="Mark the current session as skip_capture (no auto-capture on exit)",
    )
    p_skip.add_argument(
        "--cwd",
        default=".",
        help="Project working directory (default: current dir)",
    )
    p_skip.set_defaults(func=cmd_skip_session)

    # name-session
    p_name = subparsers.add_parser(
        "name-session",
        help="Set a custom label for the current session (used in summarization)",
    )
    p_name.add_argument(
        "--cwd",
        default=".",
        help="Project working directory (default: current dir)",
    )
    p_name.add_argument(
        "label",
        nargs="+",
        help="Label to use (no quotes needed: nagori name-session my cool session)",
    )
    p_name.set_defaults(func=cmd_name_session)

    # capture-session
    p_capture = subparsers.add_parser(
        "capture-session",
        help="Re-enable auto-capture for the current session",
    )
    p_capture.add_argument(
        "--cwd",
        default=".",
        help="Project working directory (default: current dir)",
    )
    p_capture.set_defaults(func=cmd_capture_session)

    # oc-register — OpenCode session registration (called by TypeScript plugin)
    p_oc = subparsers.add_parser(
        "oc-register",
        help="Register an OpenCode session (called by the OpenCode plugin on session.idle)",
    )
    p_oc.add_argument(
        "--session-id",
        required=True,
        dest="session_id",
        help="OpenCode session ID",
    )
    p_oc.add_argument(
        "--pid",
        required=True,
        type=int,
        help="OpenCode process PID",
    )
    p_oc.set_defaults(func=cmd_oc_register)

    # stop-hook (also aliased as update-registry per spec §11)
    for cmd_name in ("stop-hook", "update-registry"):
        p_stop = subparsers.add_parser(
            cmd_name,
            help="Run Stop hook logic (reads JSON from stdin)",
        )
        p_stop.set_defaults(func=cmd_stop_hook)

    # inject-hook (also aliased as inject-context per spec §11)
    for cmd_name in ("inject-hook", "inject-context"):
        p_inject = subparsers.add_parser(
            cmd_name,
            help="Run UserPromptSubmit hook (reads JSON from stdin)",
        )
        p_inject.set_defaults(func=cmd_inject_hook)

    # daemon (subcommand group)
    p_daemon = subparsers.add_parser(
        "daemon",
        help="Manage the process monitor daemon",
    )
    # Default (no subcommand): run in foreground — preserves launchd/systemd compatibility
    p_daemon.set_defaults(func=cmd_daemon)
    daemon_sub = p_daemon.add_subparsers(dest="daemon_command")

    daemon_sub.add_parser(
        "start", help="Start daemon in background"
    ).set_defaults(func=cmd_daemon_start)

    daemon_sub.add_parser(
        "stop", help="Stop running daemon"
    ).set_defaults(func=cmd_daemon_stop)

    daemon_sub.add_parser(
        "restart", help="Restart daemon"
    ).set_defaults(func=cmd_daemon_restart)

    daemon_sub.add_parser(
        "status", help="Show daemon status"
    ).set_defaults(func=cmd_daemon_status)

    # list-sessions (and short alias: list)
    for cmd_name in ("list-sessions", "list"):
        p_list = subparsers.add_parser(
            cmd_name,
            help="List recent session archives",
        )
        p_list.add_argument("--cwd", default=".", help="Project working directory")
        p_list.add_argument(
            "--limit", type=int, default=20,
            help="Max sessions to show (default: 20)",
        )
        scope_list = p_list.add_mutually_exclusive_group()
        scope_list.add_argument(
            "--all",
            action="store_true",
            dest="all_projects",
            help="List sessions across all projects",
        )
        scope_list.add_argument(
            "--project",
            dest="project_id",
            metavar="PROJECT_ID",
            help="List sessions for a specific project ID",
        )
        p_list.add_argument(
            "--include-trivial",
            action="store_true",
            dest="include_trivial",
            help="Include sessions marked as not significant (hidden by default)",
        )
        p_list.set_defaults(func=cmd_list_sessions)

    # show-session (and short alias: load)
    for cmd_name in ("show-session", "load"):
        p_show = subparsers.add_parser(
            cmd_name,
            help="Print the content of a session (by index, ID prefix, or label)",
        )
        p_show.add_argument(
            "selector",
            nargs="?",
            default="latest",
            help='Session selector: number, ID prefix, label substring, or "latest" (default)',
        )
        p_show.add_argument("--cwd", default=".", help="Project working directory")
        p_show.add_argument(
            "--project",
            dest="project_id",
            metavar="PROJECT_ID",
            help="Load a session from a specific project ID",
        )
        p_show.set_defaults(func=cmd_show_session)

    # search
    p_search = subparsers.add_parser(
        "search",
        help="Search session archive by keyword",
    )
    p_search.add_argument(
        "query",
        nargs="+",
        help="Search terms (e.g. nagori search auth refactor)",
    )
    p_search.add_argument(
        "--cwd",
        default=".",
        help="Project working directory (default: current dir)",
    )
    p_search.add_argument(
        "--max-results",
        type=int,
        default=10,
        dest="max_results",
        help="Maximum number of results to return (default: 10)",
    )
    scope_search = p_search.add_mutually_exclusive_group()
    scope_search.add_argument(
        "--all",
        action="store_true",
        dest="all_projects",
        help="Search across all projects",
    )
    scope_search.add_argument(
        "--project",
        dest="project_id",
        metavar="PROJECT_ID",
        help="Search a specific project by ID",
    )
    p_search.set_defaults(func=cmd_search)

    # project-id
    p_pid = subparsers.add_parser(
        "project-id",
        help="Print the resolved project ID for a directory (used by skills/scripts)",
    )
    p_pid.add_argument("--cwd", default=".", help="Project working directory")
    p_pid.add_argument(
        "--sessions-dir",
        action="store_true",
        dest="sessions_dir",
        help="Print the full ~/.nagori/sessions/<project-id>/ path instead",
    )
    p_pid.set_defaults(func=cmd_project_id)

    # status
    p_status = subparsers.add_parser(
        "status",
        help="Show active session info for a directory",
    )
    p_status.add_argument(
        "--cwd",
        default=".",
        help="Project working directory (default: current dir)",
    )
    p_status.set_defaults(func=cmd_status)

    # retry-failed
    p_retry = subparsers.add_parser(
        "retry-failed",
        help="Re-queue DLQ sessions (pending_summary_failed) for another summarization attempt",
    )
    p_retry.add_argument(
        "--cwd",
        default=".",
        help="Project working directory (default: current dir)",
    )
    retry_target = p_retry.add_mutually_exclusive_group(required=True)
    retry_target.add_argument(
        "--session-id",
        dest="session_id",
        metavar="SESSION_ID",
        help="Re-queue a single DLQ entry by session ID",
    )
    retry_target.add_argument(
        "--all",
        action="store_true",
        help="Re-queue all DLQ entries for the project",
    )
    p_retry.set_defaults(func=cmd_retry_failed)

    # sync
    p_sync = subparsers.add_parser(
        "sync",
        help="Manage git-based session sync across machines",
    )
    sync_sub = p_sync.add_subparsers(dest="sync_command", required=True)

    # sync setup --remote <url>
    p_sync_setup = sync_sub.add_parser(
        "setup",
        help="Initialize ~/.nagori/sessions/ as a git repo and push to remote",
    )
    p_sync_setup.add_argument("--remote", required=True, help="Git remote URL")
    p_sync_setup.set_defaults(func=cmd_sync_setup)

    # sync clone --remote <url>
    p_sync_clone = sync_sub.add_parser(
        "clone",
        help="Clone a remote sessions repo into ~/.nagori/sessions/",
    )
    p_sync_clone.add_argument("--remote", required=True, help="Git remote URL")
    p_sync_clone.set_defaults(func=cmd_sync_clone)

    # sync enable
    sync_sub.add_parser("enable", help="Enable session sync").set_defaults(
        func=cmd_sync_enable
    )

    # sync disable
    sync_sub.add_parser("disable", help="Disable session sync").set_defaults(
        func=cmd_sync_disable
    )

    # sync suppress <duration>
    p_sync_suppress = sync_sub.add_parser(
        "suppress",
        help="Suppress sync failure warnings for a duration (e.g. 24h, 7d)",
    )
    p_sync_suppress.add_argument(
        "duration",
        help="Duration to suppress warnings (e.g. 24h, 7d, 30m)",
    )
    p_sync_suppress.set_defaults(func=cmd_sync_suppress)

    # sync unsuppress
    sync_sub.add_parser(
        "unsuppress", help="Clear warning suppression"
    ).set_defaults(func=cmd_sync_unsuppress)

    # sync status
    sync_sub.add_parser("status", help="Show sync config and recent failures").set_defaults(
        func=cmd_sync_status
    )

    p_sync.set_defaults(func=lambda a: p_sync.print_help())

    args = parser.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
