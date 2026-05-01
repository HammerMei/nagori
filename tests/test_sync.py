"""
Tests for nagori/sync.py — git-based session sync.

All tests are isolated via the autouse fixture in conftest.py
(patches nagori.utils.NAGORI_ROOT → tmp_path/.nagori-home).
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from nagori.sync import (
    _failures_path,
    _parse_duration,
    _sessions_dir,
    clear_sync_failures,
    get_recent_failures,
    get_sync_config,
    is_sync_active,
    is_sync_suppressed,
    record_sync_failure,
    suppress_warnings,
    sync_status_text,
    unsuppress_warnings,
)


# ── Config helpers ────────────────────────────────────────────────────────────


class TestGetSyncConfig:
    def test_defaults_when_no_config(self, isolate_nagori_root: Path) -> None:
        cfg = get_sync_config()
        assert cfg["enabled"] is False
        assert cfg["remote"] is None
        assert cfg["suppress_until"] is None

    def test_reads_enabled_and_remote(self, isolate_nagori_root: Path) -> None:
        (isolate_nagori_root / "config.json").write_text(
            json.dumps({"sync_enabled": True, "sync_remote": "git@github.com:u/repo.git"})
        )
        cfg = get_sync_config()
        assert cfg["enabled"] is True
        assert cfg["remote"] == "git@github.com:u/repo.git"

    def test_reads_suppress_until(self, isolate_nagori_root: Path) -> None:
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        (isolate_nagori_root / "config.json").write_text(
            json.dumps({"sync_suppress_until": future})
        )
        cfg = get_sync_config()
        assert cfg["suppress_until"] == future


class TestIsSyncActive:
    def test_inactive_by_default(self, isolate_nagori_root: Path) -> None:
        assert is_sync_active() is False

    def test_inactive_without_remote(self, isolate_nagori_root: Path) -> None:
        (isolate_nagori_root / "config.json").write_text(json.dumps({"sync_enabled": True}))
        assert is_sync_active() is False

    def test_active_when_enabled_with_remote(self, isolate_nagori_root: Path) -> None:
        (isolate_nagori_root / "config.json").write_text(
            json.dumps({"sync_enabled": True, "sync_remote": "git@github.com:u/r.git"})
        )
        assert is_sync_active() is True

    def test_inactive_when_suppressed(self, isolate_nagori_root: Path) -> None:
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        (isolate_nagori_root / "config.json").write_text(
            json.dumps({
                "sync_enabled": True,
                "sync_remote": "git@github.com:u/r.git",
                "sync_suppress_until": future,
            })
        )
        assert is_sync_active() is False

    def test_active_after_suppression_expires(self, isolate_nagori_root: Path) -> None:
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        (isolate_nagori_root / "config.json").write_text(
            json.dumps({
                "sync_enabled": True,
                "sync_remote": "git@github.com:u/r.git",
                "sync_suppress_until": past,
            })
        )
        assert is_sync_active() is True


class TestIsSyncSuppressed:
    def test_not_suppressed_by_default(self, isolate_nagori_root: Path) -> None:
        assert is_sync_suppressed() is False

    def test_suppressed_with_future_timestamp(self, isolate_nagori_root: Path) -> None:
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        (isolate_nagori_root / "config.json").write_text(
            json.dumps({"sync_suppress_until": future})
        )
        assert is_sync_suppressed() is True

    def test_not_suppressed_with_past_timestamp(self, isolate_nagori_root: Path) -> None:
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        (isolate_nagori_root / "config.json").write_text(
            json.dumps({"sync_suppress_until": past})
        )
        assert is_sync_suppressed() is False

    def test_naive_datetime_treated_as_utc(self, isolate_nagori_root: Path) -> None:
        """Bug #2 — naive ISO timestamp (no tz suffix) must not raise TypeError.

        +24h is used so the timestamp is in the future regardless of local UTC offset
        (worst case UTC-12: local+24h treated as UTC is still UTC+12h from now).
        """
        from datetime import datetime as _dt
        future_naive = (_dt.now() + timedelta(hours=24)).isoformat()
        assert "+" not in future_naive and future_naive[-1] != "Z"  # confirm it's naive
        (isolate_nagori_root / "config.json").write_text(
            json.dumps({"sync_suppress_until": future_naive})
        )
        # Must not raise TypeError; naive datetime is treated as UTC → suppressed
        assert is_sync_suppressed() is True

    def test_corrupt_suppress_until_returns_false(self, isolate_nagori_root: Path) -> None:
        """Malformed suppress_until timestamp is ignored gracefully (returns False)."""
        (isolate_nagori_root / "config.json").write_text(
            json.dumps({"sync_suppress_until": "not-a-date"})
        )
        assert is_sync_suppressed() is False


# ── Failure tracking ──────────────────────────────────────────────────────────


class TestFailureTracking:
    def test_record_and_retrieve(self, isolate_nagori_root: Path) -> None:
        record_sync_failure("push failed: connection refused", operation="push")
        failures = get_recent_failures()
        assert len(failures) == 1
        assert failures[0]["error"] == "push failed: connection refused"
        assert failures[0]["operation"] == "push"

    def test_multiple_failures_newest_first(self, isolate_nagori_root: Path) -> None:
        record_sync_failure("error A")
        record_sync_failure("error B")
        record_sync_failure("error C")
        failures = get_recent_failures()
        assert failures[0]["error"] == "error C"
        assert failures[1]["error"] == "error B"

    def test_max_count_respected(self, isolate_nagori_root: Path) -> None:
        for i in range(10):
            record_sync_failure(f"error {i}")
        failures = get_recent_failures(max_count=3)
        assert len(failures) == 3

    def test_clear_removes_all(self, isolate_nagori_root: Path) -> None:
        record_sync_failure("error A")
        record_sync_failure("error B")
        clear_sync_failures()
        assert get_recent_failures() == []

    def test_clear_noop_when_no_failures(self, isolate_nagori_root: Path) -> None:
        clear_sync_failures()  # should not raise
        assert get_recent_failures() == []

    def test_long_error_truncated(self, isolate_nagori_root: Path) -> None:
        long_error = "x" * 600
        record_sync_failure(long_error)
        failures = get_recent_failures()
        assert len(failures[0]["error"]) <= 500

    def test_max_failures_rotates_old(self, isolate_nagori_root: Path) -> None:
        from nagori.sync import MAX_FAILURES

        for i in range(MAX_FAILURES + 5):
            record_sync_failure(f"error {i}")
        all_failures = get_recent_failures(max_count=MAX_FAILURES + 10)
        assert len(all_failures) <= MAX_FAILURES


# ── Suppress / unsuppress ─────────────────────────────────────────────────────


class TestSuppressWarnings:
    def test_suppress_hours(self, isolate_nagori_root: Path) -> None:
        until = suppress_warnings("2h")
        assert is_sync_suppressed() is True
        diff = until - datetime.now(timezone.utc)
        assert 1.9 * 3600 < diff.total_seconds() < 2.1 * 3600

    def test_suppress_days(self, isolate_nagori_root: Path) -> None:
        until = suppress_warnings("7d")
        diff = until - datetime.now(timezone.utc)
        assert 6.9 * 86400 < diff.total_seconds() < 7.1 * 86400

    def test_suppress_minutes(self, isolate_nagori_root: Path) -> None:
        until = suppress_warnings("30m")
        diff = until - datetime.now(timezone.utc)
        assert 29 * 60 < diff.total_seconds() < 31 * 60

    def test_invalid_duration_raises(self, isolate_nagori_root: Path) -> None:
        with pytest.raises(ValueError, match="Unknown duration"):
            suppress_warnings("2weeks")

    def test_unsuppress_clears(self, isolate_nagori_root: Path) -> None:
        suppress_warnings("24h")
        assert is_sync_suppressed() is True
        unsuppress_warnings()
        assert is_sync_suppressed() is False

    def test_unsuppress_noop_when_not_set(self, isolate_nagori_root: Path) -> None:
        unsuppress_warnings()  # should not raise
        assert is_sync_suppressed() is False


# ── Duration parsing ──────────────────────────────────────────────────────────


class TestParseDuration:
    def test_hours(self) -> None:
        result = _parse_duration("24h")
        expected = datetime.now(timezone.utc) + timedelta(hours=24)
        assert abs((result - expected).total_seconds()) < 2

    def test_days(self) -> None:
        result = _parse_duration("7d")
        expected = datetime.now(timezone.utc) + timedelta(days=7)
        assert abs((result - expected).total_seconds()) < 2

    def test_minutes(self) -> None:
        result = _parse_duration("30m")
        expected = datetime.now(timezone.utc) + timedelta(minutes=30)
        assert abs((result - expected).total_seconds()) < 2

    def test_float_hours(self) -> None:
        result = _parse_duration("1.5h")
        expected = datetime.now(timezone.utc) + timedelta(hours=1.5)
        assert abs((result - expected).total_seconds()) < 2

    @pytest.mark.parametrize("bad", ["1week", "2", "abc", ""])
    def test_invalid_raises(self, bad: str) -> None:
        with pytest.raises(ValueError):
            _parse_duration(bad)


# ── Status text ───────────────────────────────────────────────────────────────


class TestSyncStatusText:
    def test_disabled_by_default(self, isolate_nagori_root: Path) -> None:
        text = sync_status_text()
        assert "disabled" in text

    def test_enabled_shows_remote(self, isolate_nagori_root: Path) -> None:
        (isolate_nagori_root / "config.json").write_text(
            json.dumps({
                "sync_enabled": True,
                "sync_remote": "git@github.com:u/sessions.git",
            })
        )
        text = sync_status_text()
        assert "git@github.com:u/sessions.git" in text
        assert "No recent failures" in text

    def test_shows_failures(self, isolate_nagori_root: Path) -> None:
        (isolate_nagori_root / "config.json").write_text(
            json.dumps({"sync_enabled": True, "sync_remote": "git@github.com:u/s.git"})
        )
        record_sync_failure("connection refused", operation="push")
        text = sync_status_text()
        assert "connection refused" in text
        assert "push" in text

    def test_shows_suppression(self, isolate_nagori_root: Path) -> None:
        suppress_warnings("24h")
        text = sync_status_text()
        assert "suppressed until" in text.lower()


# ── Git operations (mocked) ───────────────────────────────────────────────────


class TestSyncPush:
    def test_raises_when_not_git_repo(self, isolate_nagori_root: Path) -> None:
        from nagori.sync import sync_push

        sessions = isolate_nagori_root / "sessions"
        sessions.mkdir(exist_ok=True)
        # No .git directory — should raise
        with pytest.raises(RuntimeError, match="not a git repo"):
            sync_push()

    def test_calls_git_in_order(self, isolate_nagori_root: Path) -> None:
        from nagori.sync import sync_push

        sessions = isolate_nagori_root / "sessions"
        sessions.mkdir(exist_ok=True)
        (sessions / ".git").mkdir()

        git_calls = []

        def fake_git(args, cwd):
            git_calls.append(args)
            if args == ["status", "--porcelain"]:
                return "M SHORT_TERM.md\n"
            return ""

        with patch("nagori.sync._git", side_effect=fake_git):
            sync_push()

        assert git_calls[0] == ["add", "-A"]
        assert git_calls[1] == ["status", "--porcelain"]
        assert git_calls[2] == ["commit", "-m", "nagori: sync sessions"]
        assert git_calls[3] == ["pull", "--rebase"]
        assert git_calls[4] == ["push"]

    def test_skips_commit_when_clean(self, isolate_nagori_root: Path) -> None:
        from nagori.sync import sync_push

        sessions = isolate_nagori_root / "sessions"
        sessions.mkdir(exist_ok=True)
        (sessions / ".git").mkdir()

        git_calls = []

        def fake_git(args, cwd):
            git_calls.append(args)
            return ""  # status --porcelain returns empty → nothing to commit

        with patch("nagori.sync._git", side_effect=fake_git):
            sync_push()

        assert ["commit", "-m", "nagori: sync sessions"] not in git_calls
        assert ["push"] in git_calls


class TestSyncPull:
    def test_noop_when_not_git_repo(self, isolate_nagori_root: Path) -> None:
        from nagori.sync import sync_pull

        sessions = isolate_nagori_root / "sessions"
        sessions.mkdir(exist_ok=True)
        # No .git → silent no-op, no exception
        sync_pull()  # should not raise

    def test_calls_pull_rebase(self, isolate_nagori_root: Path) -> None:
        from nagori.sync import sync_pull

        sessions = isolate_nagori_root / "sessions"
        sessions.mkdir(exist_ok=True)
        (sessions / ".git").mkdir()

        with patch("nagori.sync._git") as mock_git:
            mock_git.return_value = ""
            sync_pull()
            mock_git.assert_called_once_with(["pull", "--rebase"], sessions)


# ── Issue #8: _write_json tmpfile cleanup ────────────────────────────────────


class TestWriteJson:
    """Issue #8 — _write_json must not leak temp files on exception."""

    def test_writes_file_normally(self, isolate_nagori_root: Path) -> None:
        from nagori.sync import _write_json
        target = isolate_nagori_root / "test.json"
        _write_json(target, {"key": "value"})
        assert target.exists()
        import json as _json
        assert _json.loads(target.read_text()) == {"key": "value"}

    def test_cleans_up_tmpfile_on_exception(self, isolate_nagori_root: Path) -> None:
        from nagori.sync import _write_json
        target = isolate_nagori_root / "test.json"

        before = set(isolate_nagori_root.glob("*.tmp"))
        with patch("os.replace", side_effect=OSError("disk full")), \
             pytest.raises(OSError, match="disk full"):
            _write_json(target, {"key": "value"})

        after = set(isolate_nagori_root.glob("*.tmp"))
        assert before == after, "temp file was not cleaned up after exception"


# ── Issue #4: rebase abort on conflict ───────────────────────────────────────


class TestRebaseAbortOnConflict:
    """Issue #4 — repo must not be left mid-rebase after a pull --rebase conflict."""

    def _setup_sessions(self, root: Path) -> Path:
        sessions = root / "sessions"
        sessions.mkdir(exist_ok=True)
        (sessions / ".git").mkdir()
        return sessions

    # ── sync_push ────────────────────────────────────────────────────────────

    def test_push_aborts_rebase_on_conflict(self, isolate_nagori_root: Path) -> None:
        """When pull --rebase fails and leaves rebase state, sync_push aborts it."""
        from nagori.sync import sync_push

        sessions = self._setup_sessions(isolate_nagori_root)
        git_calls = []

        def fake_git(args, cwd):
            git_calls.append(args)
            if args == ["pull", "--rebase"]:
                # Simulate git leaving rebase-merge/ on conflict (real git behaviour)
                (cwd / ".git" / "rebase-merge").mkdir(exist_ok=True)
                raise RuntimeError("CONFLICT — could not apply abc1234")
            return ""

        with pytest.raises(RuntimeError, match="CONFLICT"):
            with patch("nagori.sync._git", side_effect=fake_git):
                sync_push()

        assert ["rebase", "--abort"] in git_calls

    def test_push_re_raises_after_abort(self, isolate_nagori_root: Path) -> None:
        """The original RuntimeError is re-raised so the caller can record failure."""
        from nagori.sync import sync_push

        sessions = self._setup_sessions(isolate_nagori_root)

        def fake_git(args, cwd):
            if args == ["pull", "--rebase"]:
                (cwd / ".git" / "rebase-merge").mkdir(exist_ok=True)
                raise RuntimeError("network error")
            return ""

        with patch("nagori.sync._git", side_effect=fake_git), \
             pytest.raises(RuntimeError, match="network error"):
            sync_push()

    def test_push_cleans_stale_rebase_before_starting(self, isolate_nagori_root: Path) -> None:
        """If a rebase-merge dir is present from a prior crash, it is aborted before sync."""
        from nagori.sync import sync_push

        sessions = self._setup_sessions(isolate_nagori_root)
        # Simulate a stale in-progress rebase left by a previous crash
        (sessions / ".git" / "rebase-merge").mkdir()

        git_calls = []

        def fake_git(args, cwd):
            git_calls.append(args)
            return ""

        with patch("nagori.sync._git", side_effect=fake_git):
            sync_push()

        # rebase --abort must come first, before add / commit / pull
        assert git_calls[0] == ["rebase", "--abort"]

    def test_push_skips_abort_when_no_rebase_in_progress(self, isolate_nagori_root: Path) -> None:
        """Normal (clean) push path does not call rebase --abort."""
        from nagori.sync import sync_push

        sessions = self._setup_sessions(isolate_nagori_root)
        git_calls = []

        def fake_git(args, cwd):
            git_calls.append(args)
            return ""

        with patch("nagori.sync._git", side_effect=fake_git):
            sync_push()

        assert ["rebase", "--abort"] not in git_calls

    # ── sync_pull ────────────────────────────────────────────────────────────

    def test_pull_aborts_rebase_on_conflict(self, isolate_nagori_root: Path) -> None:
        """sync_pull calls rebase --abort when pull --rebase fails."""
        from nagori.sync import sync_pull

        sessions = self._setup_sessions(isolate_nagori_root)
        git_calls = []

        def fake_git(args, cwd):
            git_calls.append(args)
            if args == ["pull", "--rebase"]:
                (cwd / ".git" / "rebase-merge").mkdir(exist_ok=True)
                raise RuntimeError("CONFLICT")
            return ""

        with pytest.raises(RuntimeError, match="CONFLICT"):
            with patch("nagori.sync._git", side_effect=fake_git):
                sync_pull()

        assert ["rebase", "--abort"] in git_calls

    def test_pull_cleans_stale_rebase_before_starting(self, isolate_nagori_root: Path) -> None:
        """sync_pull cleans a leftover rebase-apply dir before pulling."""
        from nagori.sync import sync_pull

        sessions = self._setup_sessions(isolate_nagori_root)
        (sessions / ".git" / "rebase-apply").mkdir()

        git_calls = []

        def fake_git(args, cwd):
            git_calls.append(args)
            return ""

        with patch("nagori.sync._git", side_effect=fake_git):
            sync_pull()

        assert git_calls[0] == ["rebase", "--abort"]
