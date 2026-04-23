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
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        logger.error("Failed to parse inject hook stdin: %s", exc)
        return 1
    return run_inject_hook(payload)


def cmd_daemon(args: argparse.Namespace) -> int:
    from nagori.daemon import run_daemon

    return run_daemon()


def cmd_list_sessions(args: argparse.Namespace) -> int:
    from nagori.archive import list_sessions, format_list

    cwd = Path(args.cwd).resolve()
    project = _find_project(cwd)
    all_projects = getattr(args, "all_projects", False)
    project_id = getattr(args, "project_id", None)

    entries = list_sessions(
        project,
        limit=args.limit,
        all_projects=all_projects,
        project_id=project_id,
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


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("NAGORI_LOG_LEVEL", "WARNING"),
        format="%(levelname)s %(name)s: %(message)s",
    )

    parser = argparse.ArgumentParser(
        prog="nagori",
        description="Short-term memory for agent sessions",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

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

    # daemon
    p_daemon = subparsers.add_parser(
        "daemon",
        help="Run the process monitor daemon",
    )
    p_daemon.set_defaults(func=cmd_daemon)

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

    args = parser.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
