"""
Tests for setup.py — hook injection into settings.json.
"""

import json
from pathlib import Path

import pytest

# Import from setup.py (not a package — import directly)
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from install import (
    NAGORI_HOOK_INJECT,
    NAGORI_HOOK_STOP,
    _add_hook,
    _group_contains_nagori,
    _read_settings,
    _write_settings,
    _update_gitignore,
    GITIGNORE_ENTRIES,
)


class TestAddHook:
    def test_adds_to_empty_event(self) -> None:
        hooks = {}
        _add_hook(hooks, "Stop", NAGORI_HOOK_STOP)
        assert "Stop" in hooks
        assert len(hooks["Stop"]) == 1
        assert hooks["Stop"][0]["hooks"][0]["command"] == NAGORI_HOOK_STOP

    def test_idempotent(self) -> None:
        hooks = {}
        _add_hook(hooks, "Stop", NAGORI_HOOK_STOP)
        _add_hook(hooks, "Stop", NAGORI_HOOK_STOP)
        assert len(hooks["Stop"]) == 1

    def test_preserves_existing_hooks(self) -> None:
        hooks = {
            "Stop": [
                {"hooks": [{"type": "command", "command": "existing-command"}]}
            ]
        }
        _add_hook(hooks, "Stop", NAGORI_HOOK_STOP)
        assert len(hooks["Stop"]) == 2
        cmds = [h["command"] for group in hooks["Stop"] for h in group.get("hooks", [])]
        assert "existing-command" in cmds
        assert NAGORI_HOOK_STOP in cmds

    def test_adds_both_hooks_independently(self) -> None:
        hooks = {}
        _add_hook(hooks, "Stop", NAGORI_HOOK_STOP)
        _add_hook(hooks, "UserPromptSubmit", NAGORI_HOOK_INJECT)
        assert "Stop" in hooks
        assert "UserPromptSubmit" in hooks


class TestGroupContainsNagori:
    def test_detects_stop_hook(self) -> None:
        group = {"hooks": [{"type": "command", "command": NAGORI_HOOK_STOP}]}
        assert _group_contains_nagori(group) is True

    def test_detects_inject_hook(self) -> None:
        group = {"hooks": [{"type": "command", "command": NAGORI_HOOK_INJECT}]}
        assert _group_contains_nagori(group) is True

    def test_false_for_other_commands(self) -> None:
        group = {"hooks": [{"type": "command", "command": "other-command"}]}
        assert _group_contains_nagori(group) is False


class TestSettingsReadWrite:
    def test_roundtrip(self, tmp_path: Path) -> None:
        settings_path = tmp_path / "settings.json"
        data = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "cmd"}]}]}}
        _write_settings(settings_path, data)
        result = _read_settings(settings_path)
        assert result == data

    def test_read_missing_returns_empty(self, tmp_path: Path) -> None:
        result = _read_settings(tmp_path / "nonexistent.json")
        assert result == {}

    def test_atomic_write(self, tmp_path: Path) -> None:
        """After write, no tmp file should be left behind."""
        settings_path = tmp_path / "settings.json"
        _write_settings(settings_path, {"key": "val"})
        tmp_files = list(tmp_path.glob(".settings-*.tmp"))
        assert not tmp_files


class TestUpdateGitignore:
    def test_adds_entries(self, tmp_path: Path) -> None:
        # In Phase 2, GITIGNORE_ENTRIES is empty — no entries to add.
        # _update_gitignore is a no-op when called with add=True and no entries.
        _update_gitignore(tmp_path, add=True)
        gi = tmp_path / ".gitignore"
        if GITIGNORE_ENTRIES:
            content = gi.read_text()
            for entry in GITIGNORE_ENTRIES:
                assert entry in content
        else:
            # Nothing to write — gitignore should not be created
            assert not gi.exists()

    def test_idempotent_add(self, tmp_path: Path) -> None:
        _update_gitignore(tmp_path, add=True)
        _update_gitignore(tmp_path, add=True)
        gi = tmp_path / ".gitignore"
        if GITIGNORE_ENTRIES and gi.exists():
            content = gi.read_text()
            for entry in GITIGNORE_ENTRIES:
                assert content.count(entry) == 1

    def test_removes_entries(self, tmp_path: Path) -> None:
        _update_gitignore(tmp_path, add=True)
        _update_gitignore(tmp_path, add=False)
        gi = tmp_path / ".gitignore"
        if gi.exists():
            content = gi.read_text()
            for entry in GITIGNORE_ENTRIES:
                assert entry not in content

    def test_preserves_other_entries(self, tmp_path: Path) -> None:
        gi = tmp_path / ".gitignore"
        gi.write_text("node_modules/\n.DS_Store\n")
        _update_gitignore(tmp_path, add=True)
        _update_gitignore(tmp_path, add=False)
        content = gi.read_text()
        assert "node_modules/" in content
        assert ".DS_Store" in content
