#!/usr/bin/env python3
"""
Nagori setup tool.

Commands
--------
install [--global | --project <dir>]
    Install nagori:
    - Install Python package (pip install -e .)
    - Write default global config to ~/.nagori/config.json
    - Add Stop + UserPromptSubmit hooks to ~/.claude/settings.json (additive)
    - Register launchd plist (macOS) or systemd unit (Linux) and start daemon
    - Initialize .claude/context/ in the project (if --project given)
    - Gitignore registry files

uninstall [--global | --project <dir>]
    Reverse of install.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import platform
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

NAGORI_HOME = Path.home() / ".nagori"
GLOBAL_SETTINGS = Path.home() / ".claude" / "settings.json"
DAEMON_SCRIPT = Path(__file__).resolve().parent / "nagori" / "daemon.py"

NAGORI_HOOK_STOP = "nagori update-registry"
NAGORI_HOOK_INJECT = "nagori inject-context"

LAUNCHD_LABEL = "ai.nagori.daemon"
LAUNCHD_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

GITIGNORE_ENTRIES: list[str] = []  # Nothing to gitignore in Phase 2 (state is in ~/.nagori/)


# ---------------------------------------------------------------------------
# Install / uninstall
# ---------------------------------------------------------------------------


def install(project: Path | None = None) -> int:
    errors: list[str] = []

    steps = [
        ("pip install", _pip_install),
        ("nagori home", _ensure_nagori_home),
        ("global config", _write_default_config),
        ("hooks", _add_hooks_to_settings),
        ("daemon", _install_daemon),
    ]

    if project:
        steps += [
            ("project nagori dir", lambda: _init_project_nagori_dir(project)),
            ("skills", lambda: _install_skills(project)),
            ("gitignore", lambda: _update_gitignore(project, add=True)),
        ]

    for name, step in steps:
        try:
            step()
            print(f"  ✓  {name}")
        except Exception as exc:  # noqa: BLE001
            print(f"  ✗  {name}: {exc}", file=sys.stderr)
            errors.append(str(exc))

    if errors:
        print(f"\n{len(errors)} step(s) failed.", file=sys.stderr)
        return 1
    print("\nnagori installed ✓")
    return 0


def uninstall(project: Path | None = None) -> int:
    errors: list[str] = []

    steps: list[tuple[str, object]] = [
        ("daemon", _uninstall_daemon),
        ("hooks", _remove_hooks_from_settings),
    ]

    if project:
        steps += [
            ("skills", lambda: _uninstall_skills(project)),
            ("gitignore", lambda: _update_gitignore(project, add=False)),
        ]

    for name, step in steps:
        try:
            step()
            print(f"  ✓  {name}")
        except Exception as exc:  # noqa: BLE001
            print(f"  ✗  {name}: {exc}", file=sys.stderr)
            errors.append(str(exc))

    if errors:
        print(f"\n{len(errors)} step(s) failed.", file=sys.stderr)
        return 1
    print("\nnagori uninstalled ✓")
    return 0


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------


def _pip_install() -> None:
    """Install the nagori Python package in development mode."""
    here = Path(__file__).resolve().parent
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "-e", str(here), "-q"],
        check=True,
    )


def _ensure_nagori_home() -> None:
    NAGORI_HOME.mkdir(parents=True, exist_ok=True)


def _write_default_config() -> None:
    config_path = NAGORI_HOME / "config.json"

    # Always update claude_bin_path — it may have moved.
    # Preserve other user settings if config already exists.
    existing: dict = {}
    if config_path.exists():
        try:
            existing = json.loads(config_path.read_text())
        except json.JSONDecodeError:
            pass

    claude_bin = _find_claude_bin()
    config = {
        "short_term_ttl_hours": 24,
        "conversation_turns": 30,
        "auto_inject_mode": "notice",
        "ignore_project_patterns": [],   # e.g. ["/tmp/*", "~/scratch/*"]
        "project_base_dirs": [],         # e.g. ["~/workspace", "~/work"]
        **existing,
        # Always refresh these machine-specific paths
        "claude_bin_path": claude_bin,
        "user_path": os.environ.get("PATH", ""),
    }
    config_path.write_text(json.dumps(config, indent=2) + "\n")


def _find_claude_bin() -> str:
    """Resolve the full path to the claude binary."""
    import shutil
    found = shutil.which("claude")
    return found or "claude"


def _add_hooks_to_settings() -> None:
    """
    Add nagori Stop + UserPromptSubmit hooks and allowlist to ~/.claude/settings.json.

    Additive — preserves existing hooks (spec §11).
    """
    settings = _read_settings(GLOBAL_SETTINGS)
    settings.setdefault("hooks", {})

    # Stop hook
    _add_hook(
        settings["hooks"],
        event="Stop",
        command=NAGORI_HOOK_STOP,
    )

    # UserPromptSubmit hook
    _add_hook(
        settings["hooks"],
        event="UserPromptSubmit",
        command=NAGORI_HOOK_INJECT,
    )

    # Allowlist all nagori CLI commands so skills don't prompt for bash permission
    _add_allowlist_entry(settings, "Bash(nagori *)")

    _write_settings(GLOBAL_SETTINGS, settings)


def _add_allowlist_entry(settings: dict, rule: str) -> None:
    """Add a permission allow rule. Idempotent."""
    perms = settings.setdefault("permissions", {})
    allow = perms.setdefault("allow", [])
    if rule not in allow:
        allow.append(rule)


def _remove_hooks_from_settings() -> None:
    """Remove nagori hooks and allowlist entries from settings.json."""
    if not GLOBAL_SETTINGS.exists():
        return
    settings = _read_settings(GLOBAL_SETTINGS)

    # Remove allowlist entry
    perms = settings.get("permissions", {})
    allow = perms.get("allow", [])
    perms["allow"] = [r for r in allow if r != "Bash(nagori *)"]
    if not perms["allow"]:
        perms.pop("allow", None)
    if not perms:
        settings.pop("permissions", None)

    hooks = settings.get("hooks", {})

    for event in ("Stop", "UserPromptSubmit"):
        if event in hooks:
            hooks[event] = [
                group
                for group in hooks[event]
                if not _group_contains_nagori(group)
            ]
            if not hooks[event]:
                del hooks[event]

    _write_settings(GLOBAL_SETTINGS, settings)


def _add_hook(hooks_dict: dict, event: str, command: str) -> None:
    """
    Add a hook command to the event group.  Idempotent — no-op if already present.

    The Claude Code settings.json hook format is:
      "<Event>": [
        {
          "hooks": [
            {"type": "command", "command": "<command>"}
          ]
        }
      ]
    """
    event_hooks = hooks_dict.setdefault(event, [])

    # Check if already present in any group
    for group in event_hooks:
        for h in group.get("hooks", []):
            if h.get("command") == command:
                return  # Already registered

    # Add as a new hook group
    event_hooks.append({"hooks": [{"type": "command", "command": command}]})


def _group_contains_nagori(group: dict) -> bool:
    """Return True if a hook group contains any nagori commands."""
    for h in group.get("hooks", []):
        cmd = h.get("command", "")
        if cmd in (NAGORI_HOOK_STOP, NAGORI_HOOK_INJECT):
            return True
    return False


def _install_daemon() -> None:
    """Register the daemon with launchd (macOS) or systemd (Linux)."""
    system = platform.system()
    if system == "Darwin":
        _install_launchd()
    elif system == "Linux":
        _install_systemd()
    else:
        print(f"  ⚠  Daemon auto-start not supported on {system}. Run manually: nagori daemon")


def _uninstall_daemon() -> None:
    system = platform.system()
    if system == "Darwin":
        _uninstall_launchd()
    elif system == "Linux":
        _uninstall_systemd()


def _install_launchd() -> None:
    nagori_bin = _find_nagori_bin()
    plist = _launchd_plist(nagori_bin)
    LAUNCHD_PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    LAUNCHD_PLIST_PATH.write_text(plist)

    # Force-stop existing daemon if running (kill -9 via bootout)
    _kill_existing_daemon()

    # Unload then load to register with launchd
    subprocess.run(
        ["launchctl", "unload", str(LAUNCHD_PLIST_PATH)],
        capture_output=True,
    )
    subprocess.run(
        ["launchctl", "load", str(LAUNCHD_PLIST_PATH)],
        check=True,
        capture_output=True,
    )


def _kill_existing_daemon() -> None:
    """Kill the currently running daemon process (if any) before reinstalling."""
    pid_file = NAGORI_HOME / "daemon.pid"
    if not pid_file.exists():
        return
    try:
        pid = int(pid_file.read_text().strip())
        os.kill(pid, signal.SIGTERM)
        time.sleep(0.5)
        # Force kill if still alive
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    except (ValueError, ProcessLookupError, OSError):
        pass


def _uninstall_launchd() -> None:
    if LAUNCHD_PLIST_PATH.exists():
        subprocess.run(
            ["launchctl", "unload", str(LAUNCHD_PLIST_PATH)],
            capture_output=True,
        )
        LAUNCHD_PLIST_PATH.unlink(missing_ok=True)


def _install_systemd() -> None:
    nagori_bin = _find_nagori_bin()
    unit = _systemd_unit(nagori_bin)
    unit_path = Path.home() / ".config" / "systemd" / "user" / "nagori-daemon.service"
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(unit)

    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "nagori-daemon"], check=True)


def _uninstall_systemd() -> None:
    unit_path = Path.home() / ".config" / "systemd" / "user" / "nagori-daemon.service"
    if unit_path.exists():
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", "nagori-daemon"],
            capture_output=True,
        )
        unit_path.unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)


def _install_skills(project: Path) -> None:
    """
    Symlink nagori skill directories into <project>/.claude/skills/.

    Each skill dir (skills/handoff/, skills/nagori-skip/, etc.) is symlinked
    individually so the agent can load it by name.
    """
    skills_src = Path(__file__).resolve().parent / "skills"
    if not skills_src.is_dir():
        return

    skills_dst = project / ".claude" / "skills"
    skills_dst.mkdir(parents=True, exist_ok=True)

    for skill_dir in sorted(skills_src.iterdir()):
        if not skill_dir.is_dir() or skill_dir.name.startswith("."):
            continue
        target = skills_dst / skill_dir.name
        if target.is_symlink():
            target.unlink()
        elif target.exists():
            continue  # Don't clobber non-symlink (user-managed skill)
        target.symlink_to(skill_dir.resolve())
        print(f"    → symlinked skill: {skill_dir.name}")


def _uninstall_skills(project: Path) -> None:
    """Remove nagori skill symlinks from <project>/.claude/skills/."""
    skills_src = Path(__file__).resolve().parent / "skills"
    skills_dst = project / ".claude" / "skills"

    if not skills_dst.is_dir() or not skills_src.is_dir():
        return

    for skill_dir in skills_src.iterdir():
        if not skill_dir.is_dir() or skill_dir.name.startswith("."):
            continue
        target = skills_dst / skill_dir.name
        if target.is_symlink():
            target.unlink()


def _init_project_nagori_dir(project: Path) -> None:
    """Create <project>/.nagori/ and write default project config."""
    from nagori.utils import resolve_project_id, load_global_config

    nagori_dir = project / ".nagori"
    nagori_dir.mkdir(exist_ok=True)

    config_path = nagori_dir / "config.json"
    if not config_path.exists():
        # Derive default project_id from directory name
        project_id = resolve_project_id(project)
        config = {"project_id": project_id}
        config_path.write_text(json.dumps(config, indent=2) + "\n")
        print(f"    → project_id: {project_id}")


def _update_gitignore(project: Path, add: bool) -> None:
    """Add/remove nagori entries from project .gitignore."""
    gitignore = project / ".gitignore"

    if add:
        existing = gitignore.read_text() if gitignore.exists() else ""
        new_entries = [e for e in GITIGNORE_ENTRIES if e not in existing]
        if new_entries:
            with open(gitignore, "a") as f:
                f.write("\n# nagori — machine-local registry (do not commit)\n")
                for entry in new_entries:
                    f.write(entry + "\n")
    else:
        if not gitignore.exists():
            return
        lines = gitignore.read_text().splitlines(keepends=True)
        filtered = [
            line
            for line in lines
            if line.strip() not in GITIGNORE_ENTRIES
            and "nagori — machine-local" not in line
        ]
        gitignore.write_text("".join(filtered))


# ---------------------------------------------------------------------------
# Settings JSON helpers
# ---------------------------------------------------------------------------


def _read_settings(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return {}


def _write_settings(path: Path, data: dict) -> None:
    """Atomically write settings.json."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.parent / ".settings.lock"

    with open(lock_path, "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".settings-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(data, f, indent=2)
                    f.write("\n")
                os.rename(tmp, path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# Daemon templates
# ---------------------------------------------------------------------------


def _find_nagori_bin() -> str:
    """Find the nagori CLI binary path."""
    result = subprocess.run(
        ["which", "nagori"], capture_output=True, text=True
    )
    if result.returncode == 0:
        return result.stdout.strip()
    # Fallback: python -m nagori.cli
    return f"{sys.executable} -m nagori.cli"


def _launchd_plist(nagori_bin: str) -> str:
    log_dir = NAGORI_HOME / "logs"
    # Include user PATH so the daemon can resolve `claude`, `opencode`, etc.
    user_path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{nagori_bin}</string>
        <string>daemon</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <dict>
        <key>Crashed</key>
        <true/>
    </dict>
    <key>StandardOutPath</key>
    <string>{log_dir}/daemon.log</string>
    <key>StandardErrorPath</key>
    <string>{log_dir}/daemon.log</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>NAGORI_LOG_LEVEL</key>
        <string>INFO</string>
        <key>PATH</key>
        <string>{user_path}</string>
    </dict>
</dict>
</plist>
"""


def _systemd_unit(nagori_bin: str) -> str:
    return f"""[Unit]
Description=Nagori session monitor daemon
After=network.target

[Service]
Type=simple
ExecStart={nagori_bin} daemon
Restart=on-failure
RestartSec=10
Environment=NAGORI_LOG_LEVEL=INFO

[Install]
WantedBy=default.target
"""


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python3 setup.py",
        description="Nagori setup tool",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_install = subparsers.add_parser("install", help="Install nagori")
    p_install.add_argument(
        "--project",
        metavar="DIR",
        help="Project directory to initialize (adds .claude/context/, updates .gitignore)",
    )

    p_uninstall = subparsers.add_parser("uninstall", help="Uninstall nagori")
    p_uninstall.add_argument(
        "--project",
        metavar="DIR",
        help="Project directory to clean up",
    )

    args = parser.parse_args()
    project = Path(args.project).resolve() if getattr(args, "project", None) else None

    if args.command == "install":
        sys.exit(install(project))
    elif args.command == "uninstall":
        sys.exit(uninstall(project))


if __name__ == "__main__":
    main()
