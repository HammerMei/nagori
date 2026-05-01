"""
Tests for nagori.hook_opencode — oc-register logic.
"""

from __future__ import annotations

import json
import platform
import sqlite3
from pathlib import Path
from unittest import mock

import pytest

import nagori.hook_opencode as _oc_mod
from nagori.hook_opencode import run_oc_register, _get_session_directory, _opencode_db_path


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_opencode_db(tmp_path: Path, rows: list[tuple[str, str]]) -> Path:
    """Create a minimal OpenCode SQLite DB with a session table."""
    db = tmp_path / "opencode.db"
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT)"
        )
        conn.executemany("INSERT INTO session VALUES (?, ?)", rows)
    return db


# ---------------------------------------------------------------------------
# _opencode_db_path
# ---------------------------------------------------------------------------


class TestOpencodeDbPath:
    def test_macos_prefers_library_when_it_exists(self) -> None:
        with (
            mock.patch("platform.system", return_value="Darwin"),
            mock.patch.object(Path, "exists", return_value=True),
        ):
            p = _opencode_db_path()
        # First candidate on macOS is the Library path
        assert "Library" in str(p)
        assert "Application Support" in str(p)
        assert p.name == "opencode.db"

    def test_macos_falls_back_to_xdg_when_library_missing(self) -> None:
        library_path = (
            Path.home() / "Library" / "Application Support" / "opencode" / "opencode.db"
        )
        xdg_path = Path.home() / ".local" / "share" / "opencode" / "opencode.db"

        def exists_side_effect(self_path: Path) -> bool:
            return self_path == xdg_path

        with (
            mock.patch("platform.system", return_value="Darwin"),
            mock.patch.object(Path, "exists", exists_side_effect),
        ):
            p = _opencode_db_path()
        assert ".local/share" in str(p)
        assert p.name == "opencode.db"

    def test_macos_returns_library_default_when_neither_exists(self) -> None:
        with (
            mock.patch("platform.system", return_value="Darwin"),
            mock.patch.object(Path, "exists", return_value=False),
        ):
            p = _opencode_db_path()
        # Falls back to first candidate (Library path)
        assert "Library" in str(p)
        assert p.name == "opencode.db"

    def test_linux_path(self) -> None:
        with (
            mock.patch("platform.system", return_value="Linux"),
            mock.patch.object(Path, "exists", return_value=False),
        ):
            p = _opencode_db_path()
        assert ".local/share" in str(p)
        assert p.name == "opencode.db"


# ---------------------------------------------------------------------------
# _get_session_directory
# ---------------------------------------------------------------------------


class TestGetSessionDirectory:
    def test_returns_directory_for_known_session(self, tmp_path: Path) -> None:
        db = _make_opencode_db(tmp_path, [("sess-abc", "/home/user/myapp")])
        with mock.patch.object(_oc_mod, "_opencode_db_path", return_value=db):
            result = _get_session_directory("sess-abc")
        assert result == "/home/user/myapp"

    def test_returns_none_for_unknown_session(self, tmp_path: Path) -> None:
        db = _make_opencode_db(tmp_path, [("sess-abc", "/home/user/myapp")])
        with mock.patch.object(_oc_mod, "_opencode_db_path", return_value=db):
            result = _get_session_directory("sess-nonexistent")
        assert result is None

    def test_returns_none_when_db_missing(self, tmp_path: Path) -> None:
        missing = tmp_path / "nonexistent.db"
        with mock.patch.object(_oc_mod, "_opencode_db_path", return_value=missing):
            result = _get_session_directory("sess-abc")
        assert result is None

    def test_returns_none_on_sqlite_error(self, tmp_path: Path) -> None:
        # Corrupt DB file
        corrupt = tmp_path / "opencode.db"
        corrupt.write_bytes(b"not a sqlite database")
        with mock.patch.object(_oc_mod, "_opencode_db_path", return_value=corrupt):
            result = _get_session_directory("sess-abc")
        assert result is None


# ---------------------------------------------------------------------------
# _get_opencode_message_size
# ---------------------------------------------------------------------------


def _make_opencode_db_with_messages(tmp_path: Path, session_id: str, messages: list[str]) -> Path:
    """Create an OpenCode SQLite DB with session + message rows."""
    db = tmp_path / "opencode.db"
    with sqlite3.connect(str(db)) as conn:
        conn.execute("CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT)")
        conn.execute("INSERT INTO session VALUES (?, ?)", (session_id, "/fake/dir"))
        conn.execute(
            "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, "
            "time_created INTEGER, time_updated INTEGER, data TEXT)"
        )
        for i, data in enumerate(messages):
            conn.execute(
                "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
                (f"msg-{i}", session_id, i, i, data),
            )
    return db


class TestGetOpencodeMessageSize:
    def test_returns_total_data_length(self, tmp_path: Path) -> None:
        import nagori.hook_opencode as _oc_mod
        from nagori.hook_opencode import _get_opencode_message_size

        db = _make_opencode_db_with_messages(tmp_path, "sess-1", ["hello", "world!!"])
        with mock.patch.object(_oc_mod, "_opencode_db_path", return_value=db):
            size = _get_opencode_message_size("sess-1")
        # "hello" = 5, "world!!" = 7 → total = 12
        assert size == 12

    def test_returns_zero_for_session_with_no_messages(self, tmp_path: Path) -> None:
        import nagori.hook_opencode as _oc_mod
        from nagori.hook_opencode import _get_opencode_message_size

        db = _make_opencode_db_with_messages(tmp_path, "sess-empty", [])
        with mock.patch.object(_oc_mod, "_opencode_db_path", return_value=db):
            size = _get_opencode_message_size("sess-empty")
        assert size == 0

    def test_returns_none_when_db_missing(self, tmp_path: Path) -> None:
        import nagori.hook_opencode as _oc_mod
        from nagori.hook_opencode import _get_opencode_message_size

        missing = tmp_path / "nope.db"
        with mock.patch.object(_oc_mod, "_opencode_db_path", return_value=missing):
            assert _get_opencode_message_size("sess-1") is None


# ---------------------------------------------------------------------------
# run_oc_register
# ---------------------------------------------------------------------------


class TestRunOcRegister:
    def _make_db_and_project(self, tmp_path: Path) -> tuple[Path, Path]:
        """Create a fake OpenCode DB and a project directory."""
        project = tmp_path / "myapp"
        project.mkdir()
        db = _make_opencode_db(tmp_path, [("sess-xyz", str(project))])
        return db, project

    def test_success_registers_session(self, tmp_path: Path, isolate_nagori_root: Path) -> None:
        db, project = self._make_db_and_project(tmp_path)

        upserted: list[dict] = []

        def fake_upsert(project, pid, session_id, transcript_path, tool, cwd=None, **_kw):
            upserted.append({"project": project, "pid": pid, "session_id": session_id, "tool": tool})

        with (
            mock.patch.object(_oc_mod, "_opencode_db_path", return_value=db),
            mock.patch("nagori.utils.is_project_enabled", return_value=True),
            mock.patch("nagori.registry.upsert_active", side_effect=fake_upsert),
            mock.patch("nagori.hook_stop._update_projects_index"),
        ):
            rc = run_oc_register("sess-xyz", pid=12345)

        assert rc == 0
        assert len(upserted) == 1
        assert upserted[0]["session_id"] == "sess-xyz"
        assert upserted[0]["pid"] == 12345
        assert upserted[0]["tool"] == "opencode"

    def test_empty_session_id_returns_zero(self, tmp_path: Path) -> None:
        rc = run_oc_register("", pid=1234)
        assert rc == 0

    def test_db_not_found_returns_zero(self, tmp_path: Path) -> None:
        missing = tmp_path / "nonexistent.db"
        with mock.patch.object(_oc_mod, "_opencode_db_path", return_value=missing):
            rc = run_oc_register("sess-abc", pid=1234)
        assert rc == 0

    def test_session_not_in_db_returns_zero(self, tmp_path: Path) -> None:
        db = _make_opencode_db(tmp_path, [])
        with mock.patch.object(_oc_mod, "_opencode_db_path", return_value=db):
            rc = run_oc_register("sess-unknown", pid=1234)
        assert rc == 0

    def test_disabled_project_skips_upsert(self, tmp_path: Path, isolate_nagori_root: Path) -> None:
        db, project = self._make_db_and_project(tmp_path)

        upserted: list = []
        with (
            mock.patch.object(_oc_mod, "_opencode_db_path", return_value=db),
            mock.patch("nagori.utils.is_project_enabled", return_value=False),
            mock.patch("nagori.registry.upsert_active", side_effect=upserted.append),
        ):
            rc = run_oc_register("sess-xyz", pid=1234)

        assert rc == 0
        assert upserted == []

    def test_upsert_exception_returns_zero(self, tmp_path: Path, isolate_nagori_root: Path) -> None:
        """Exceptions inside upsert_active must not propagate — hook must never crash OpenCode."""
        db, project = self._make_db_and_project(tmp_path)

        with (
            mock.patch.object(_oc_mod, "_opencode_db_path", return_value=db),
            mock.patch("nagori.utils.is_project_enabled", return_value=True),
            mock.patch("nagori.registry.upsert_active", side_effect=RuntimeError("boom")),
        ):
            rc = run_oc_register("sess-xyz", pid=1234)

        assert rc == 0

    def test_summarizing_session_not_added_to_active(
        self, tmp_path: Path, isolate_nagori_root: Path
    ) -> None:
        """
        When daemon is summarizing a session, upsert_active's summarizing[] guard
        silently skips the registration.  Verify end-to-end: oc-register returns 0
        and the session does NOT appear in the registry's active map.
        """
        db, project = self._make_db_and_project(tmp_path)

        # Mark the session as summarizing via the real registry
        from nagori.registry import mark_summarizing, read
        mark_summarizing(project, "sess-xyz")

        with (
            mock.patch.object(_oc_mod, "_opencode_db_path", return_value=db),
            mock.patch("nagori.utils.is_project_enabled", return_value=True),
            mock.patch("nagori.hook_stop._update_projects_index"),
        ):
            # Use the real upsert_active — no mock — so the summarizing[] guard runs
            rc = run_oc_register("sess-xyz", pid=1234)

        assert rc == 0
        # Session must NOT appear in active map because it was in summarizing[]
        data = read(project)
        assert all(
            entry.get("session_id") != "sess-xyz"
            for entry in data["active"].values()
        )


# ---------------------------------------------------------------------------
# CLI integration — oc-register subcommand
# ---------------------------------------------------------------------------


class TestOcRegisterCli:
    def test_cli_calls_run_oc_register(self, tmp_path: Path) -> None:
        """nagori oc-register wires through to run_oc_register."""
        called: list = []

        def fake_run(session_id: str, pid: int) -> int:
            called.append((session_id, pid))
            return 0

        import sys
        from unittest.mock import patch

        with patch("nagori.hook_opencode.run_oc_register", side_effect=fake_run):
            import nagori.cli as cli_mod
            args = cli_mod.main.__module__  # just to ensure import works

            # Parse and dispatch manually
            import argparse
            # Re-use the real parser by invoking main with patched sys.argv
            with patch.object(
                sys, "argv",
                ["nagori", "oc-register", "--session-id", "s123", "--pid", "9999"],
            ):
                with pytest.raises(SystemExit) as exc:
                    cli_mod.main()
                assert exc.value.code == 0

        assert called == [("s123", 9999)]
