"""
Tests for nagori.archive — list_sessions, format_list, resolve_session.
"""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from nagori.archive import (
    SessionEntry,
    format_list,
    list_sessions,
    resolve_session,
)


# --- helpers -----------------------------------------------------------------


def _make_session(
    archive_dir: Path,
    filename: str,
    session_id: str = "abc-123",
    label: str = "test label",
    ended_at: str = "2026-04-19T10:00:00Z",
    capture_type: str = "auto",
    significant: str | None = None,  # "yes", "no", or None (field absent)
) -> Path:
    archive_dir.mkdir(parents=True, exist_ok=True)
    sig_field = f" | **Significant:** {significant}" if significant is not None else ""
    content = (
        f"# Nagori — Short-Term Memory\n"
        f"**Session:** {session_id} | **Ended:** {ended_at} | "
        f"**Type:** {capture_type} | **Label:** {label}{sig_field}\n\n"
        f"---\n\n## Recent Conversation\n- Did some work\n\n## Next Steps\n- Continue\n"
    )
    path = archive_dir / filename
    path.write_text(content)
    return path


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".nagori").mkdir()
    return tmp_path


@pytest.fixture()
def archive_dir(project: Path) -> Path:
    from nagori.utils import nagori_sessions_dir, resolve_project_id
    project_id = resolve_project_id(project)
    d = nagori_sessions_dir(project_id) / "archive"
    d.mkdir(parents=True)
    return d


# --- list_sessions -----------------------------------------------------------


class TestListSessions:
    def test_empty_when_no_archive(self, project: Path) -> None:
        assert list_sessions(project) == []

    def test_empty_when_no_md_files(self, project: Path, archive_dir: Path) -> None:
        (archive_dir / "README.txt").write_text("not a session")
        assert list_sessions(project) == []

    def test_returns_entries(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "2026-04-19-s1.md", session_id="abc-123", label="auth work")
        entries = list_sessions(project)
        assert len(entries) == 1
        assert entries[0].session_id == "abc-123"
        assert entries[0].label == "auth work"

    def test_sorted_most_recent_first(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "2026-04-17-s1.md", session_id="old", ended_at="2026-04-17T10:00:00Z")
        _make_session(archive_dir, "2026-04-19-s2.md", session_id="new", ended_at="2026-04-19T10:00:00Z")
        entries = list_sessions(project)
        assert entries[0].session_id == "new"
        assert entries[1].session_id == "old"

    def test_index_is_1_based(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "2026-04-19-s1.md")
        _make_session(archive_dir, "2026-04-18-s2.md")
        entries = list_sessions(project)
        assert entries[0].index == 1
        assert entries[1].index == 2

    def test_limit_respected(self, project: Path, archive_dir: Path) -> None:
        for i in range(5):
            _make_session(archive_dir, f"2026-04-{10+i:02d}-s{i}.md", session_id=f"s{i}")
        entries = list_sessions(project, limit=3)
        assert len(entries) == 3

    def test_capture_type_parsed(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "s1.md", capture_type="on-demand")
        entries = list_sessions(project)
        assert entries[0].capture_type == "on-demand"

    def test_significant_yes_parsed(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "s1.md", significant="yes")
        entries = list_sessions(project)
        assert entries[0].significant is True

    def test_significant_no_parsed(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "s1.md", significant="no")
        # trivial sessions are hidden by default
        entries = list_sessions(project)
        assert entries == []

    def test_significant_no_visible_with_include_trivial(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "s1.md", significant="no")
        entries = list_sessions(project, include_trivial=True)
        assert len(entries) == 1
        assert entries[0].significant is False

    def test_significant_absent_shown_by_default(self, project: Path, archive_dir: Path) -> None:
        """Old sessions without the Significant field are shown by default (backward compat)."""
        _make_session(archive_dir, "s1.md")  # no significant= field
        entries = list_sessions(project)
        assert len(entries) == 1
        assert entries[0].significant is None

    def test_file_size_bytes_populated(self, project: Path, archive_dir: Path) -> None:
        path = _make_session(archive_dir, "s1.md")
        entries = list_sessions(project)
        assert entries[0].file_size_bytes == path.stat().st_size
        assert entries[0].file_size_bytes > 0

    def test_project_id_sets_field(self, project: Path, archive_dir: Path) -> None:
        """When project_id is given, entries have project_id set."""
        from nagori.utils import resolve_project_id
        pid = resolve_project_id(project)
        _make_session(archive_dir, "s1.md")
        entries = list_sessions(project, project_id=pid)
        assert entries[0].project_id == pid

    def test_all_projects_aggregates_sessions(self, tmp_path: Path) -> None:
        """all_projects=True scans all project dirs under NAGORI_ROOT/sessions/."""
        from unittest.mock import patch
        from nagori.utils import nagori_sessions_dir

        nagori_home = tmp_path / ".nagori-home"
        nagori_home.mkdir(exist_ok=True)

        with patch("nagori.utils.NAGORI_ROOT", nagori_home):
            # Create two separate project session dirs
            for pid in ("proj-a", "proj-b"):
                d = nagori_sessions_dir(pid) / "archive"
                d.mkdir(parents=True)
                _make_session(d, f"{pid}.md", session_id=pid, ended_at="2026-04-19T10:00:00Z")

            entries = list_sessions(tmp_path, all_projects=True)

        session_ids = {e.session_id for e in entries}
        assert "proj-a" in session_ids
        assert "proj-b" in session_ids

    def test_all_projects_sets_project_id_field(self, tmp_path: Path) -> None:
        """Entries from all_projects=True have project_id populated."""
        from unittest.mock import patch
        from nagori.utils import nagori_sessions_dir

        nagori_home = tmp_path / ".nagori-home"
        nagori_home.mkdir(exist_ok=True)

        with patch("nagori.utils.NAGORI_ROOT", nagori_home):
            d = nagori_sessions_dir("my-project") / "archive"
            d.mkdir(parents=True)
            _make_session(d, "s1.md")
            entries = list_sessions(tmp_path, all_projects=True)

        assert entries[0].project_id == "my-project"


# --- resolve_session ---------------------------------------------------------


class TestResolveSession:
    def _entries(self) -> list[SessionEntry]:
        dt = datetime(2026, 4, 19, 10, tzinfo=timezone.utc)
        return [
            SessionEntry(1, Path("a.md"), "abcdef12", "auth refactor", dt, "auto"),
            SessionEntry(2, Path("b.md"), "deadbeef", "ui redesign", dt, "auto"),
            SessionEntry(3, Path("c.md"), "cafebabe", "api cleanup", dt, "on-demand"),
        ]

    def test_by_index(self) -> None:
        entries = self._entries()
        assert resolve_session(entries, "2").session_id == "deadbeef"

    def test_by_session_id_prefix(self) -> None:
        entries = self._entries()
        assert resolve_session(entries, "dead").session_id == "deadbeef"

    def test_by_label_substring(self) -> None:
        entries = self._entries()
        assert resolve_session(entries, "api").session_id == "cafebabe"

    def test_label_case_insensitive(self) -> None:
        entries = self._entries()
        assert resolve_session(entries, "AUTH").session_id == "abcdef12"

    def test_returns_none_for_no_match(self) -> None:
        assert resolve_session(self._entries(), "zzz") is None

    def test_returns_none_for_out_of_range_index(self) -> None:
        assert resolve_session(self._entries(), "99") is None

    def test_multiple_label_matches_returns_most_recent(self) -> None:
        dt = datetime(2026, 4, 19, 10, tzinfo=timezone.utc)
        entries = [
            SessionEntry(1, Path("a.md"), "first-id", "auth work v2", dt, "auto"),
            SessionEntry(2, Path("b.md"), "second-id", "auth work v1", dt, "auto"),
        ]
        result = resolve_session(entries, "auth")
        assert result.session_id == "first-id"  # index 1 = most recent

    def test_out_of_range_digit_falls_through_to_label(self) -> None:
        """A number larger than list size should fall through to label/ID search."""
        dt = datetime(2026, 4, 19, 10, tzinfo=timezone.utc)
        entries = [
            SessionEntry(1, Path("a.md"), "deadbeef", "feature 2024", dt, "auto"),
        ]
        # "2024" is out of range as an index (only 1 entry) but matches the label
        result = resolve_session(entries, "2024")
        assert result is not None
        assert result.session_id == "deadbeef"


# --- format_list -------------------------------------------------------------


class TestFormatList:
    def test_empty(self, project: Path) -> None:
        out = format_list([], project)
        assert "No session archives" in out
        assert "/handoff" in out

    def test_shows_sessions(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "s1.md", session_id="abcdef12", label="auth work")
        entries = list_sessions(project)
        out = format_list(entries, project)
        assert "auth work" in out
        assert "abcdef12" in out
        assert "[ 1]" in out  # right-justified index

    def test_shows_show_session_hint(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "s1.md")
        entries = list_sessions(project)
        out = format_list(entries, project)
        assert "nagori load" in out

    def test_show_project_includes_project_tag(self, project: Path, archive_dir: Path) -> None:
        """show_project=True adds [project-id] tag to each line."""
        from nagori.utils import resolve_project_id
        pid = resolve_project_id(project)
        _make_session(archive_dir, "s1.md")
        entries = list_sessions(project, project_id=pid)
        out = format_list(entries, project, show_project=True)
        assert f"[{pid}]" in out

    def test_shows_current_handoff_when_present(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "s1.md")
        # Write a SHORT_TERM.md to the new location
        from nagori.utils import nagori_sessions_dir, resolve_project_id
        from datetime import timezone
        project_id = resolve_project_id(project)
        sessions_dir = nagori_sessions_dir(project_id)
        sessions_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        ts = now.isoformat(timespec="seconds").replace("+00:00", "Z")
        (sessions_dir / "SHORT_TERM.md").write_text(
            f"# Nagori — Short-Term Memory\n"
            f"**Session:** s1 | **Ended:** {ts} | **Type:** auto | **Label:** my label\n"
        )
        entries = list_sessions(project)
        out = format_list(entries, project)
        assert "Current handoff: my label" in out

    def test_shows_file_size(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "s1.md")
        entries = list_sessions(project)
        out = format_list(entries, project)
        # Size should appear in the capture_info field (e.g. "auto, 150B" or "auto, 1.2KB")
        assert "auto," in out  # comma separates type from size

    def test_trivial_tag_shown_for_significant_false(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "s1.md", significant="no")
        entries = list_sessions(project, include_trivial=True)
        out = format_list(entries, project)
        assert "[trivial]" in out

    def test_no_trivial_tag_for_significant_yes(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "s1.md", significant="yes")
        entries = list_sessions(project)
        out = format_list(entries, project)
        assert "[trivial]" not in out

    def test_no_trivial_tag_for_absent_significant(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "s1.md")  # no Significant field
        entries = list_sessions(project)
        out = format_list(entries, project)
        assert "[trivial]" not in out
