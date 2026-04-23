"""
Tests for nagori.search — archive search and result formatting.
"""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from nagori.search import (
    SearchResult,
    format_results,
    search_archive,
    _parse_terms,
    _score,
)


# --- helpers -----------------------------------------------------------------

def _make_session(
    archive_dir: Path,
    filename: str,
    session_id: str,
    label: str,
    ended_at: str,
    body: str,
    capture_type: str = "auto",
) -> Path:
    """Write a fake session archive file."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    content = (
        f"# Nagori — Short-Term Memory\n"
        f"**Session:** {session_id} | **Ended:** {ended_at} | "
        f"**Type:** {capture_type} | **Label:** {label}\n\n"
        f"---\n\n"
        f"## Recent Conversation\n{body}\n\n"
        f"## Next Steps\n- Continue\n"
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


# --- _parse_terms ------------------------------------------------------------


class TestParseTerms:
    def test_splits_on_whitespace(self) -> None:
        assert _parse_terms("auth refactor") == ["auth", "refactor"]

    def test_lowercases(self) -> None:
        assert _parse_terms("Auth Refactor") == ["auth", "refactor"]

    def test_empty_string(self) -> None:
        assert _parse_terms("") == []

    def test_multiple_spaces(self) -> None:
        assert _parse_terms("auth   refactor") == ["auth", "refactor"]


# --- _score ------------------------------------------------------------------


class TestScore:
    def test_counts_matches(self) -> None:
        content = "We worked on auth. Auth was done. refactor next."
        count, _ = _score(content, ["auth"])
        assert count == 2

    def test_case_insensitive(self) -> None:
        content = "Auth was fixed. AUTH confirmed."
        count, _ = _score(content, ["auth"])
        assert count == 2

    def test_multiple_terms(self) -> None:
        content = "auth refactor done. auth confirmed."
        count, _ = _score(content, ["auth", "refactor"])
        assert count == 3  # 2 auth + 1 refactor

    def test_no_match(self) -> None:
        count, snippets = _score("completely unrelated text", ["auth"])
        assert count == 0
        assert snippets == []

    def test_snippets_extracted(self) -> None:
        content = "## Recent Conversation\n- Fixed the auth bug\n- Refactored login\n"
        _, snippets = _score(content, ["auth"])
        assert any("auth" in s.lower() for s in snippets)

    def test_snippets_skip_headers(self) -> None:
        content = "# Auth Section\n- auth detail line\n"
        _, snippets = _score(content, ["auth"])
        assert not any(s.startswith("#") for s in snippets)

    def test_snippets_deduped(self) -> None:
        content = "- auth line\n- auth line\n"
        _, snippets = _score(content, ["auth"])
        assert snippets.count("- auth line") == 1


# --- search_archive ----------------------------------------------------------


class TestSearchArchive:
    def test_returns_empty_when_no_archive(self, project: Path) -> None:
        results = search_archive(project, "anything")
        assert results == []

    def test_returns_empty_for_blank_query(self, project: Path, archive_dir: Path) -> None:
        _make_session(archive_dir, "s1.md", "s1", "label", "2026-04-19T10:00:00Z", "body")
        results = search_archive(project, "")
        assert results == []

    def test_finds_matching_session(self, project: Path, archive_dir: Path) -> None:
        _make_session(
            archive_dir, "s1.md", "abc123", "auth refactor",
            "2026-04-19T10:00:00Z", "- Fixed the auth middleware bug"
        )
        results = search_archive(project, "auth middleware")
        assert len(results) == 1
        assert results[0].session_id == "abc123"

    def test_no_match_returns_empty(self, project: Path, archive_dir: Path) -> None:
        _make_session(
            archive_dir, "s1.md", "abc123", "auth refactor",
            "2026-04-19T10:00:00Z", "- Fixed the auth middleware bug"
        )
        results = search_archive(project, "completely unrelated xyz")
        assert results == []

    def test_ranked_by_match_count(self, project: Path, archive_dir: Path) -> None:
        _make_session(
            archive_dir, "2026-04-18-s1.md", "s1", "low match",
            "2026-04-18T10:00:00Z", "- auth once"
        )
        _make_session(
            archive_dir, "2026-04-19-s2.md", "s2", "high match",
            "2026-04-19T10:00:00Z", "- auth auth auth many times"
        )
        results = search_archive(project, "auth")
        assert results[0].session_id == "s2"  # more matches first

    def test_equal_match_ranked_by_recency(self, project: Path, archive_dir: Path) -> None:
        _make_session(
            archive_dir, "2026-04-17-s1.md", "s1", "older",
            "2026-04-17T10:00:00Z", "- auth fix"
        )
        _make_session(
            archive_dir, "2026-04-19-s2.md", "s2", "newer",
            "2026-04-19T10:00:00Z", "- auth fix"
        )
        results = search_archive(project, "auth")
        assert results[0].session_id == "s2"  # same count, newer wins

    def test_max_results_respected(self, project: Path, archive_dir: Path) -> None:
        for i in range(5):
            _make_session(
                archive_dir, f"s{i}.md", f"sess{i}", f"label{i}",
                f"2026-04-{10+i:02d}T10:00:00Z", "- auth fix"
            )
        results = search_archive(project, "auth", max_results=3)
        assert len(results) == 3

    def test_case_insensitive_search(self, project: Path, archive_dir: Path) -> None:
        _make_session(
            archive_dir, "s1.md", "abc", "label",
            "2026-04-19T10:00:00Z", "- Implemented OAuth2 login"
        )
        results = search_archive(project, "oauth2")
        assert len(results) == 1

    def test_result_fields_populated(self, project: Path, archive_dir: Path) -> None:
        _make_session(
            archive_dir, "s1.md", "full-uuid-here", "auth work",
            "2026-04-19T16:32:00Z", "- auth fix done", capture_type="on-demand"
        )
        results = search_archive(project, "auth")
        r = results[0]
        assert r.session_id == "full-uuid-here"
        assert r.label == "auth work"
        assert r.capture_type == "on-demand"
        assert r.ended_at is not None
        assert r.ended_at.year == 2026
        assert len(r.snippets) > 0

    def test_project_id_param_searches_specific_project(self, tmp_path: Path) -> None:
        """project_id= targets a specific project dir regardless of cwd."""
        from unittest.mock import patch
        from nagori.utils import nagori_sessions_dir

        nagori_home = tmp_path / ".nagori-home"
        nagori_home.mkdir(exist_ok=True)

        with patch("nagori.utils.NAGORI_ROOT", nagori_home):
            target = nagori_sessions_dir("target-proj") / "archive"
            target.mkdir(parents=True)
            _make_session(target, "s1.md", "target-sess", "auth work", "2026-04-19T10:00:00Z", "- auth fix")

            other = nagori_sessions_dir("other-proj") / "archive"
            other.mkdir(parents=True)
            _make_session(other, "s2.md", "other-sess", "unrelated", "2026-04-19T10:00:00Z", "- unrelated")

            results = search_archive(tmp_path, "auth", project_id="target-proj")

        assert len(results) == 1
        assert results[0].session_id == "target-sess"

    def test_all_projects_searches_every_dir(self, tmp_path: Path) -> None:
        """all_projects=True finds sessions across all projects."""
        from unittest.mock import patch
        from nagori.utils import nagori_sessions_dir

        nagori_home = tmp_path / ".nagori-home"
        nagori_home.mkdir(exist_ok=True)

        with patch("nagori.utils.NAGORI_ROOT", nagori_home):
            for pid, sid in (("proj-a", "sess-a"), ("proj-b", "sess-b")):
                d = nagori_sessions_dir(pid) / "archive"
                d.mkdir(parents=True)
                _make_session(d, f"{pid}.md", sid, "auth work", "2026-04-19T10:00:00Z", "- auth")

            results = search_archive(tmp_path, "auth", all_projects=True)

        session_ids = {r.session_id for r in results}
        assert "sess-a" in session_ids
        assert "sess-b" in session_ids

    def test_all_projects_populates_project_id(self, tmp_path: Path) -> None:
        """Results from all_projects search have project_id set."""
        from unittest.mock import patch
        from nagori.utils import nagori_sessions_dir

        nagori_home = tmp_path / ".nagori-home"
        nagori_home.mkdir(exist_ok=True)

        with patch("nagori.utils.NAGORI_ROOT", nagori_home):
            d = nagori_sessions_dir("my-proj") / "archive"
            d.mkdir(parents=True)
            _make_session(d, "s1.md", "s1", "auth", "2026-04-19T10:00:00Z", "- auth")
            results = search_archive(tmp_path, "auth", all_projects=True)

        assert results[0].project_id == "my-proj"


# --- format_results ----------------------------------------------------------


class TestFormatResults:
    def _make_result(self, session_id: str, label: str, count: int = 1) -> SearchResult:
        return SearchResult(
            path=Path("/fake/path.md"),
            session_id=session_id,
            label=label,
            ended_at=datetime(2026, 4, 19, 16, 0, tzinfo=timezone.utc),
            capture_type="auto",
            match_count=count,
            snippets=["a matching line"],
        )

    def test_empty_results(self) -> None:
        out = format_results([], "auth")
        assert 'No sessions found matching "auth"' in out

    def test_shows_count(self) -> None:
        results = [self._make_result("abc123", "auth work")]
        out = format_results(results, "auth")
        assert "Found 1 session" in out

    def test_shows_label_and_id(self) -> None:
        results = [self._make_result("abcdefgh", "auth refactor")]
        out = format_results(results, "auth")
        assert "auth refactor" in out
        assert "abcdefgh" in out

    def test_shows_snippet(self) -> None:
        results = [self._make_result("abc123", "auth work")]
        out = format_results(results, "auth")
        assert "a matching line" in out

    def test_load_hint_uses_first_result(self) -> None:
        results = [
            self._make_result("first-id", "first label"),
            self._make_result("second-id", "second label"),
        ]
        out = format_results(results, "auth")
        assert "first-id" in out
        assert "nagori load" in out

    def test_show_project_adds_project_tag(self) -> None:
        """show_project=True appends [project-id] to each result line."""
        r = SearchResult(
            path=Path("/fake.md"),
            session_id="abc123",
            label="auth work",
            ended_at=datetime(2026, 4, 19, 16, 0, tzinfo=timezone.utc),
            capture_type="auto",
            match_count=1,
            snippets=[],
            project_id="my-proj",
        )
        out = format_results([r], "auth", show_project=True)
        assert "[my-proj]" in out

    def test_show_project_load_hint_includes_project_flag(self) -> None:
        """show_project=True includes --project in the load hint."""
        r = SearchResult(
            path=Path("/fake.md"),
            session_id="abc123ef",
            label="auth work",
            ended_at=datetime(2026, 4, 19, 16, 0, tzinfo=timezone.utc),
            capture_type="auto",
            match_count=1,
            snippets=[],
            project_id="my-proj",
        )
        out = format_results([r], "auth", show_project=True)
        assert "--project my-proj" in out
