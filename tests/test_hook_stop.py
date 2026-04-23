"""
Tests for nagori.hook_stop.
"""

import json
import os
from pathlib import Path
from unittest import mock

import pytest

from nagori.hook_stop import run_stop_hook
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
