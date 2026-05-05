#!/usr/bin/env python3
"""
Nagori setup tool.

Commands
--------
install [--project <dir>] [--scope global|project]
    Install nagori:
    - Install Python package (pip install -e .)
    - Write default global config to ~/.nagori/config.json
    - Add Stop + UserPromptSubmit hooks to settings.json (additive)
    - Start the nagori daemon in background
    - Symlink skills into the Claude skills directory

    Scope controls where hooks and skills are installed (default: global):
      global:  hooks → ~/.claude/settings.json, skills → ~/.claude/skills/
      project: hooks → <dir>/.claude/settings.json, skills → <dir>/.claude/skills/
               (uses --project dir, or CWD if --project is omitted)

    --project <dir> also initializes <dir>/.nagori/config.json and .gitignore
    regardless of scope.

uninstall [--project <dir>] [--scope global|project]
    Reverse of install.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

NAGORI_HOME = Path.home() / ".nagori"
GLOBAL_SETTINGS = Path.home() / ".claude" / "settings.json"
DAEMON_SCRIPT = Path(__file__).resolve().parent / "nagori" / "daemon.py"

NAGORI_HOOK_STOP = "nagori update-registry"
NAGORI_HOOK_INJECT = "nagori inject-context"

# OpenCode plugin
OPENCODE_PLUGINS_DIR = Path.home() / ".config" / "opencode" / "plugins"
OPENCODE_PLUGIN_FILE = OPENCODE_PLUGINS_DIR / "nagori.ts"

OPENCODE_PLUGIN_CONTENT = """\
/**
 * nagori OpenCode plugin
 *
 * Registers sessions with nagori on session.idle (equivalent to Claude Code's Stop hook)
 * and injects context on chat.message (equivalent to UserPromptSubmit hook).
 *
 * Installed by: python3 install.py install
 * Remove with:  python3 install.py uninstall
 */
export default async ({ $ }: { $: any }) => ({
  event: async ({ event }: { event: { type: string; properties: Record<string, string> } }) => {
    if (event.type === "session.idle") {
      // Skip PID-based monitoring for `opencode serve` mode.
      // In serve mode, process.pid is the shared server process PID — all sessions
      // would be registered under the same PID.  When the server restarts, nagori
      // would detect every session as dead simultaneously and trigger a summarization
      // surge that can exhaust the token budget in one burst.  Serve sessions have
      // no meaningful per-session death event, so we skip registration entirely.
      const isServeMode = process.argv.some((arg: string) => arg === "serve")
      if (isServeMode) return

      const { sessionID } = event.properties
      try {
        await $`nagori oc-register --session-id ${sessionID} --pid ${process.pid}`
      } catch (_e) {
        // Non-fatal — nagori registration failure must not affect OpenCode
      }
    }
  },

  // chat.message: inject the nagori handoff notice as a synthetic message part
  // (once per session via session_id marking in inject-context).
  // Synthetic parts reach the model as conversation context — the model will
  // surface the notice in its response without it appearing raw in the TUI.
  // Works on all platforms including SSH — no OS-specific notification needed.
  // Note: .text() captures stdout without echoing — .quiet() is not supported
  // in OpenCode's bun $ and causes silent failure.
  "chat.message": async (
    input: { sessionID?: string; messageID?: string },
    output: { parts: any[] }
  ) => {
    try {
      const sessionId = input.sessionID || ""
      const messageId = input.messageID || ""
      const payload = JSON.stringify({ cwd: process.cwd(), session_id: sessionId })
      const raw: string = (await $`echo ${payload} | nagori inject-context 2>/dev/null`.text()).trim()
      if (!raw || !messageId) return
      const data = JSON.parse(raw)
      const notice: string = data?.systemMessage ?? ""
      if (notice) {
        output.parts.unshift({
          messageID: messageId,
          sessionID: sessionId,
          type: "text",
          synthetic: true,
          text: `[nagori] ${notice}`,
        })
      }
    } catch (_e) {
      // Non-fatal — nagori injection failure must not affect OpenCode
    }
  },
})
"""

GITIGNORE_ENTRIES: list[str] = []  # Nothing to gitignore in Phase 2 (state is in ~/.nagori/)


# ---------------------------------------------------------------------------
# Install / uninstall
# ---------------------------------------------------------------------------


def _resolve_scope_paths(
    scope: str,
    project: Path | None,
) -> tuple[Path, Path, Path | None]:
    """
    Return (settings_path, skills_dst, effective_project) for the given scope.

    global (default):
      settings_path    → ~/.claude/settings.json
      skills_dst       → ~/.claude/skills/
      effective_project → --project dir if given, else None (no project init)

    project:
      settings_path    → <project>/.claude/settings.json
      skills_dst       → <project>/.claude/skills/
      effective_project → --project dir if given, else CWD
    """
    if scope == "global":
        return (
            GLOBAL_SETTINGS,
            Path.home() / ".claude" / "skills",
            project,  # None if --project not given — no project init
        )
    # scope == "project"
    base = project if project is not None else Path.cwd().resolve()
    return (
        base / ".claude" / "settings.json",
        base / ".claude" / "skills",
        base,
    )


def install(project: Path | None = None, scope: str = "global") -> int:
    errors: list[str] = []

    settings_path, skills_dst, effective_project = _resolve_scope_paths(scope, project)

    steps = [
        ("pip install", _pip_install),
        ("nagori home", _ensure_nagori_home),
        ("global config", _write_default_config),
        ("local bin", _install_local_bin_wrapper),
        ("hooks", lambda: _add_hooks_to_settings(settings_path)),
        ("opencode plugin", _install_opencode_plugin),
        ("daemon", _install_daemon),
        ("skills", lambda: _install_skills(skills_dst)),
    ]

    if effective_project:
        steps += [
            ("project nagori dir", lambda: _init_project_nagori_dir(effective_project)),
            ("gitignore", lambda: _update_gitignore(effective_project, add=True)),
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


def uninstall(project: Path | None = None, scope: str = "global") -> int:
    errors: list[str] = []

    settings_path, skills_dst, effective_project = _resolve_scope_paths(scope, project)

    steps: list[tuple[str, object]] = [
        ("daemon", _uninstall_daemon),
        ("hooks", lambda: _remove_hooks_from_settings(settings_path)),
        ("opencode plugin", _uninstall_opencode_plugin),
        ("skills", lambda: _uninstall_skills(skills_dst)),
        ("local bin", _uninstall_local_bin_wrapper),
    ]

    if effective_project:
        steps.append(("gitignore", lambda: _update_gitignore(effective_project, add=False)))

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


_LOCAL_BIN_WRAPPER = Path.home() / ".local" / "bin" / "nagori"


def _install_local_bin_wrapper() -> None:
    """Write ~/.local/bin/nagori wrapper so hooks find the command reliably.

    Hook subshells (/bin/sh) may not have pyenv shims or Homebrew Python on
    PATH.  This wrapper hardcodes both the interpreter path and the nagori
    source directory (via PYTHONPATH) so it works regardless of whether
    'pip install -e .' succeeded — Homebrew Python often blocks or misdirects
    editable installs without --break-system-packages.
    """
    nagori_src = str(Path(__file__).resolve().parent)
    _LOCAL_BIN_WRAPPER.parent.mkdir(parents=True, exist_ok=True)
    _LOCAL_BIN_WRAPPER.write_text(
        f'#!/bin/sh\n'
        f'export PYTHONPATH="{nagori_src}${{PYTHONPATH:+:$PYTHONPATH}}"\n'
        f'exec "{sys.executable}" -m nagori.cli "$@"\n'
    )
    _LOCAL_BIN_WRAPPER.chmod(0o755)


def _uninstall_local_bin_wrapper() -> None:
    """Remove ~/.local/bin/nagori wrapper if it was written by us."""
    if _LOCAL_BIN_WRAPPER.exists() and not _LOCAL_BIN_WRAPPER.is_symlink():
        # Only remove if it's a plain file (our wrapper), not a symlink managed
        # by something else (e.g. pipx).
        try:
            content = _LOCAL_BIN_WRAPPER.read_text()
        except OSError:
            return
        if "nagori.cli" in content:
            _LOCAL_BIN_WRAPPER.unlink()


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
        "dlq_ttl_days": 7,              # DLQ entries older than this are pruned automatically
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


def _add_hooks_to_settings(settings_path: Path = GLOBAL_SETTINGS) -> None:
    """
    Add nagori Stop + UserPromptSubmit hooks and allowlist to settings_path.

    Additive — preserves existing hooks (spec §11).
    Defaults to ~/.claude/settings.json (global scope).
    """
    settings = _read_settings(settings_path)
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

    _write_settings(settings_path, settings)


def _add_allowlist_entry(settings: dict, rule: str) -> None:
    """Add a permission allow rule. Idempotent."""
    perms = settings.setdefault("permissions", {})
    allow = perms.setdefault("allow", [])
    if rule not in allow:
        allow.append(rule)


def _remove_hooks_from_settings(settings_path: Path = GLOBAL_SETTINGS) -> None:
    """Remove nagori hooks and allowlist entries from settings_path."""
    if not settings_path.exists():
        return
    settings = _read_settings(settings_path)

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

    _write_settings(settings_path, settings)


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


def _install_opencode_plugin() -> None:
    """
    Write the nagori TypeScript plugin to ~/.config/opencode/plugins/nagori.ts.

    Idempotent — overwrites an existing nagori plugin file.
    Non-fatal if OpenCode is not installed (plugin dir not required to exist yet).
    """
    OPENCODE_PLUGINS_DIR.mkdir(parents=True, exist_ok=True)
    OPENCODE_PLUGIN_FILE.write_text(OPENCODE_PLUGIN_CONTENT)


def _uninstall_opencode_plugin() -> None:
    """Remove the nagori TypeScript plugin if present."""
    OPENCODE_PLUGIN_FILE.unlink(missing_ok=True)


def _install_daemon() -> None:
    """Start the daemon in background using nagori daemon start (cross-platform)."""
    # Use restart so reinstalls cleanly replace a running daemon.
    result = subprocess.run(
        ["nagori", "daemon", "restart"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "nagori daemon start failed")
    # Print what the start command reported (e.g. "nagori daemon started (pid=12345)")
    if result.stdout.strip():
        print(f"    {result.stdout.strip()}")


def _uninstall_daemon() -> None:
    """Stop the daemon if it is running."""
    subprocess.run(["nagori", "daemon", "stop"], capture_output=True)


def _install_skills(skills_dst: Path) -> None:
    """
    Symlink nagori skill directories into skills_dst.

    skills_dst is either:
      ~/.claude/skills/              (--skills global)
      <project>/.claude/skills/     (--skills project)

    Each skill dir is symlinked individually so the agent can load it by name.
    Existing non-symlink entries are left untouched (user-managed skills).
    """
    skills_src = Path(__file__).resolve().parent / "skills"
    if not skills_src.is_dir():
        return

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
        print(f"    → symlinked skill: {skill_dir.name} → {skills_dst}")


def _uninstall_skills(skills_dst: Path) -> None:
    """Remove nagori skill symlinks from skills_dst."""
    skills_src = Path(__file__).resolve().parent / "skills"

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
        help="Project directory to initialize (adds .nagori/config.json, updates .gitignore)",
    )
    p_install.add_argument(
        "--scope",
        choices=["global", "project"],
        default="global",
        help=(
            "Installation scope (default: global). "
            "'global': hooks → ~/.claude/settings.json, skills → ~/.claude/skills/. "
            "'project': hooks → <dir>/.claude/settings.json, skills → <dir>/.claude/skills/ "
            "(uses --project dir, or CWD if omitted)."
        ),
    )

    p_uninstall = subparsers.add_parser("uninstall", help="Uninstall nagori")
    p_uninstall.add_argument(
        "--project",
        metavar="DIR",
        help="Project directory to clean up",
    )
    p_uninstall.add_argument(
        "--scope",
        choices=["global", "project"],
        default="global",
        help="Scope to remove hooks and skills from (default: global).",
    )

    args = parser.parse_args()
    project = Path(args.project).resolve() if getattr(args, "project", None) else None
    scope = args.scope

    if args.command == "install":
        sys.exit(install(project, scope=scope))
    elif args.command == "uninstall":
        sys.exit(uninstall(project, scope=scope))


if __name__ == "__main__":
    main()
