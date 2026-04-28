"""
Tests for nagori.hook_stop.
"""

import json
import os
from pathlib import Path
from unittest import mock
from unittest.mock import MagicMock

import pytest

from nagori.hook_stop import run_stop_hook, _detect_agent
from nagori.registry import read


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    (tmp_path / ".claude").mkdir()   # needed for _find_project()
    return tmp_path


def _make_payload(project: Path, session_id: str = "s1", transcript: str = "") -> dict:
    return {
        "session_id": session_id,
        "transcript_path": transcript or f"/t/{session_id}.jsonl",
        "cwd": str(project),
        "hook_event_name": "Stop",
    }


class TestRunStopHook:
    def test_registers_session(self, project: Path) -> None:
        payload = _make_payload(project)
        result = run_stop_hook(payload)
        assert result == 0

        data = read(project)
        # Should have exactly one active entry (current process PID)
        assert len(data["active"]) == 1
        entry = list(data["active"].values())[0]
        assert entry["session_id"] == "s1"

    def test_registers_without_nagori_dir(self, project: Path) -> None:
        """Projects without .nagori/ are tracked by default (opt-out model)."""
        assert not (project / ".nagori").exists()
        result = run_stop_hook(_make_payload(project))
        assert result == 0
        data = read(project)
        assert len(data["active"]) == 1

    def test_skips_opted_out_project(self, project: Path) -> None:
        """Projects with nagori_enabled=false in .nagori/config.json are skipped."""
        (project / ".nagori").mkdir()
        (project / ".nagori" / "config.json").write_text(
            '{"nagori_enabled": false}'
        )
        result = run_stop_hook(_make_payload(project))
        assert result == 0
        data = read(project)
        assert data["active"] == {}

    def test_skips_when_nagori_not_installed(self, project: Path) -> None:
        """If ~/.nagori/ doesn't exist, hooks are silently skipped."""
        with mock.patch("nagori.utils.NAGORI_ROOT", project / "nonexistent-nagori"):
            result = run_stop_hook(_make_payload(project))
        assert result == 0
        data = read(project)
        assert data["active"] == {}

    def test_skips_ignored_pattern(self, project: Path) -> None:
        """Projects matching ignore_project_patterns are skipped."""
        with mock.patch(
            "nagori.utils.load_global_config",
            return_value={"ignore_project_patterns": [str(project.parent / "*")]},
        ):
            result = run_stop_hook(_make_payload(project))
        assert result == 0
        data = read(project)
        assert data["active"] == {}

    def test_missing_session_id_is_noop(self, project: Path) -> None:
        payload = {"cwd": str(project), "hook_event_name": "Stop"}
        result = run_stop_hook(payload)
        assert result == 0
        data = read(project)
        assert data["active"] == {}

    def test_returns_zero_on_exception(self, project: Path) -> None:
        # Even if something explodes internally, hook returns 0
        with mock.patch("nagori.hook_stop._find_project", side_effect=RuntimeError("boom")):
            result = run_stop_hook(_make_payload(project))
        assert result == 0

    def test_updates_projects_index(self, project: Path, tmp_path: Path) -> None:
        index_path = tmp_path / ".nagori" / "projects.json"
        with mock.patch("nagori.hook_stop.PROJECTS_INDEX", index_path):
            run_stop_hook(_make_payload(project))

        assert index_path.exists()
        projects = json.loads(index_path.read_text())
        assert str(project) in projects

    def test_projects_index_deduplicated(self, project: Path, tmp_path: Path) -> None:
        index_path = tmp_path / ".nagori" / "projects.json"
        with mock.patch("nagori.hook_stop.PROJECTS_INDEX", index_path):
            run_stop_hook(_make_payload(project))
            run_stop_hook(_make_payload(project))

        projects = json.loads(index_path.read_text())
        assert projects.count(str(project)) == 1

    def test_skips_print_mode(self, project: Path) -> None:
        """--print / -p invocations (e.g. ACG) must not register sessions."""
        with mock.patch("nagori.hook_stop._is_print_mode", return_value=True):
            result = run_stop_hook(_make_payload(project))
        assert result == 0
        data = read(project)
        assert data["active"] == {}

    def test_registers_in_interactive_mode(self, project: Path) -> None:
        """Normal interactive sessions (not -p) still register as usual."""
        with mock.patch("nagori.hook_stop._is_print_mode", return_value=False):
            result = run_stop_hook(_make_payload(project))
        assert result == 0
        data = read(project)
        assert len(data["active"]) == 1

    def test_registers_claude_code_tool(self, project: Path) -> None:
        """When parent is Claude Code, tool='claude-code' is stored in registry."""
        with mock.patch("nagori.hook_stop._detect_agent", return_value=(os.getpid(), "claude-code")):
            run_stop_hook(_make_payload(project))
        data = read(project)
        entry = list(data["active"].values())[0]
        assert entry["tool"] == "claude-code"

    def test_registers_opencode_tool(self, project: Path) -> None:
        """When parent is OpenCode, tool='opencode' is stored in registry."""
        with mock.patch("nagori.hook_stop._detect_agent", return_value=(os.getpid(), "opencode")):
            run_stop_hook(_make_payload(project))
        data = read(project)
        entry = list(data["active"].values())[0]
        assert entry["tool"] == "opencode"


class TestDetectAgent:
    """Tests for _detect_agent() — pid + tool detection from parent process."""

    def _mock_ps(self, cmd_line: str) -> MagicMock:
        r = MagicMock()
        r.stdout = cmd_line + "\n"
        return r

    def test_direct_claude_binary(self) -> None:
        """Parent is the claude binary directly → claude-code."""
        with mock.patch("os.getppid", return_value=1234), \
             mock.patch("subprocess.run", return_value=self._mock_ps("/usr/local/bin/claude")):
            pid, tool = _detect_agent()
        assert pid == 1234
        assert tool == "claude-code"

    def test_node_wrapper_with_claude_arg(self) -> None:
        """Parent is 'node /path/to/claude' (typical npm install) → claude-code."""
        with mock.patch("os.getppid", return_value=1234), \
             mock.patch("subprocess.run", return_value=self._mock_ps(
                 "/usr/local/bin/node /usr/local/bin/claude --session abc"
             )):
            pid, tool = _detect_agent()
        assert pid == 1234
        assert tool == "claude-code"

    def test_opencode_binary(self) -> None:
        """Parent is the opencode binary → opencode."""
        with mock.patch("os.getppid", return_value=5678), \
             mock.patch("subprocess.run", return_value=self._mock_ps("/usr/local/bin/opencode run")):
            pid, tool = _detect_agent()
        assert pid == 5678
        assert tool == "opencode"

    def test_unrelated_parent_falls_back(self) -> None:
        """Parent is an unrelated process → falls back to (getpid(), 'claude-code')."""
        with mock.patch("os.getppid", return_value=1234), \
             mock.patch("os.getpid", return_value=9999), \
             mock.patch("subprocess.run", return_value=self._mock_ps("/bin/bash -c nagori update-registry")):
            pid, tool = _detect_agent()
        assert pid == 9999
        assert tool == "claude-code"

    def test_ppid_too_low_falls_back(self) -> None:
        """ppid ≤ 1 (init/no parent) → falls back to getpid()."""
        with mock.patch("os.getppid", return_value=1), \
             mock.patch("os.getpid", return_value=9999):
            pid, tool = _detect_agent()
        assert pid == 9999
        assert tool == "claude-code"

    def test_ps_timeout_falls_back(self) -> None:
        """subprocess.TimeoutExpired → graceful fallback."""
        import subprocess as _sp
        with mock.patch("os.getppid", return_value=1234), \
             mock.patch("os.getpid", return_value=9999), \
             mock.patch("subprocess.run", side_effect=_sp.TimeoutExpired("ps", 2)):
            pid, tool = _detect_agent()
        assert pid == 9999
        assert tool == "claude-code"

    def test_no_false_positive_on_path_with_claude_dirname(self) -> None:
        """Parent whose path contains 'claude' as a directory name is not misdetected."""
        # e.g. python running from /home/claude/myapp/
        with mock.patch("os.getppid", return_value=1234), \
             mock.patch("os.getpid", return_value=9999), \
             mock.patch("subprocess.run", return_value=self._mock_ps(
                 "/home/claude/myapp/venv/bin/python /home/claude/myapp/server.py"
             )):
            pid, tool = _detect_agent()
        # binary is "python", no claude/opencode match → fallback
        assert pid == 9999

    def test_no_false_positive_model_flag(self) -> None:
        """'--model claude-3-5-sonnet' in args does not confuse detection."""
        # node running some other app with --model claude-... arg
        with mock.patch("os.getppid", return_value=1234), \
             mock.patch("os.getpid", return_value=9999), \
             mock.patch("subprocess.run", return_value=self._mock_ps(
                 "/usr/bin/node /opt/myapp/server.js --model claude-3-5-sonnet"
             )):
            pid, tool = _detect_agent()
        # argv[1] is "server.js", not "claude" → fallback
        # (node wrapper checks basename of each arg for exact "claude" match)
        assert pid == 9999
