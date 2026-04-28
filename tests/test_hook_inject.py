"""
Tests for nagori.hook_inject.
"""

import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest import mock

import pytest

from nagori.hook_inject import run_inject_hook
from nagori.utils import format_age as _format_age, parse_ended_at as _parse_ended_at, parse_field as _parse_field_util


def _parse_label(content: str) -> str:
    return _parse_field_util(content, "Label") or "handoff"

# --- Unit tests for helper functions ---


class TestParseEndedAt:
    def test_parses_iso_with_z(self) -> None:
        content = "**Session:** s1 | **Ended:** 2026-04-19T16:32:00Z | **Type:** auto"
        dt = _parse_ended_at(content)
        assert dt is not None
        assert dt.year == 2026
        assert dt.tzinfo is not None

    def test_parses_iso_with_offset(self) -> None:
        content = "**Ended:** 2026-04-19T16:32:00+00:00"
        dt = _parse_ended_at(content)
        assert dt is not None

    def test_returns_none_when_missing(self) -> None:
        content = "# Nagori — Short-Term Memory\nNo ended field here."
        assert _parse_ended_at(content) is None

    def test_returns_none_on_bad_format(self) -> None:
        content = "**Ended:** not-a-date"
        assert _parse_ended_at(content) is None


class TestParseLabel:
    def test_parses_label(self) -> None:
        content = "**Session:** s1 | **Ended:** 2026-04-19T16:32:00Z | **Type:** auto | **Label:** auth refactor done"
        label = _parse_label(content)
        assert label == "auth refactor done"

    def test_returns_fallback_when_missing(self) -> None:
        content = "No label here"
        assert _parse_label(content) == "handoff"


class TestFormatAge:
    def test_seconds(self) -> None:
        assert _format_age(45) == "45s ago"

    def test_minutes(self) -> None:
        assert _format_age(90) == "1m ago"

    def test_hours(self) -> None:
        assert _format_age(7200) == "2h ago"

    def test_days(self) -> None:
        assert _format_age(172800) == "2d ago"


# --- Integration tests ---


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    (tmp_path / ".claude").mkdir()
    return tmp_path


def _write_short_term(project: Path, ended_at: datetime, label: str = "test label") -> None:
    from nagori.utils import nagori_sessions_dir, resolve_project_id
    project_id = resolve_project_id(project)
    sessions_dir = nagori_sessions_dir(project_id)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    ts = ended_at.isoformat(timespec="seconds").replace("+00:00", "Z")
    content = f"""\
# Nagori — Short-Term Memory
**Session:** s1 | **Ended:** {ts} | **Type:** auto | **Label:** {label}

---

## Recent Conversation
- Did some work

## Next Steps
- Continue
"""
    (sessions_dir / "SHORT_TERM.md").write_text(content)


class TestRunInjectHook:
    def _payload(self, project: Path) -> dict:
        return {"cwd": str(project), "hook_event_name": "UserPromptSubmit", "session_id": "s1"}

    def test_no_output_when_no_file(self, project: Path, capsys) -> None:
        result = run_inject_hook(self._payload(project))
        assert result == 0
        captured = capsys.readouterr()
        assert captured.out.strip() == ""

    def test_notice_mode_fresh_file(self, project: Path, capsys) -> None:
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor done")

        # Default mode is "notice"
        result = run_inject_hook(self._payload(project))
        assert result == 0
        captured = capsys.readouterr()
        assert captured.out.strip() != ""

        output = json.loads(captured.out)
        assert "hookSpecificOutput" in output
        ctx = output["hookSpecificOutput"]["additionalContext"]
        assert "auth refactor done" in ctx
        assert "nagori load" in ctx

    def test_full_mode_injects_entire_file(self, project: Path, capsys) -> None:
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor done")

        with mock.patch(
            "nagori.hook_inject._load_config",
            return_value={"auto_inject_mode": "full"},
        ):
            result = run_inject_hook(self._payload(project))
        assert result == 0
        captured = capsys.readouterr()
        output = json.loads(captured.out)
        assert "# Nagori — Short-Term Memory" in output["hookSpecificOutput"]["additionalContext"]

    def test_off_mode_no_output(self, project: Path, capsys) -> None:
        now = datetime.now(timezone.utc)
        _write_short_term(project, now)

        with mock.patch(
            "nagori.hook_inject._load_config",
            return_value={"auto_inject_mode": "off"},
        ):
            result = run_inject_hook(self._payload(project))
        assert result == 0
        captured = capsys.readouterr()
        assert captured.out.strip() == ""

    def test_stale_file_no_output(self, project: Path, capsys) -> None:
        stale_time = datetime.now(timezone.utc) - timedelta(days=2)
        _write_short_term(project, stale_time)

        result = run_inject_hook(self._payload(project))
        assert result == 0
        captured = capsys.readouterr()
        assert captured.out.strip() == ""

    def test_only_injects_once_per_session(self, project: Path, capsys) -> None:
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor done")

        # First call — should inject
        run_inject_hook(self._payload(project))
        first = capsys.readouterr().out.strip()
        assert first != ""

        # Second call with same session_id — should be silent
        run_inject_hook(self._payload(project))
        second = capsys.readouterr().out.strip()
        assert second == ""

    def test_different_session_injects_again(self, project: Path, capsys) -> None:
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor done")

        payload_a = {**self._payload(project), "session_id": "session-a"}
        payload_b = {**self._payload(project), "session_id": "session-b"}

        run_inject_hook(payload_a)
        capsys.readouterr()  # discard

        run_inject_hook(payload_b)
        second = capsys.readouterr().out.strip()
        assert second != ""  # different session — should inject

    def test_returns_zero_on_exception(self, project: Path, capsys) -> None:
        with mock.patch(
            "nagori.hook_inject._find_project", side_effect=RuntimeError("boom")
        ):
            result = run_inject_hook(self._payload(project))
        assert result == 0

    def test_skips_print_mode(self, project: Path, capsys) -> None:
        """--print / -p runs (e.g. ACG) must not inject context."""
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor done")

        with mock.patch("nagori.hook_inject._is_print_mode", return_value=True):
            result = run_inject_hook(self._payload(project))
        assert result == 0
        captured = capsys.readouterr()
        assert captured.out.strip() == ""

    def test_injects_in_interactive_mode(self, project: Path, capsys) -> None:
        """Normal interactive sessions still inject as usual."""
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor done")

        with mock.patch("nagori.hook_inject._is_print_mode", return_value=False):
            result = run_inject_hook(self._payload(project))
        assert result == 0
        captured = capsys.readouterr()
        assert captured.out.strip() != ""

    def test_injects_without_nagori_dir(self, project: Path, capsys) -> None:
        """Projects without .nagori/ dir are still injected (opt-out model)."""
        assert not (project / ".nagori").exists()
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor done")

        result = run_inject_hook(self._payload(project))
        assert result == 0
        captured = capsys.readouterr()
        assert captured.out.strip() != ""

    def test_skips_opted_out_project(self, project: Path, capsys) -> None:
        """Projects with nagori_enabled=false must not inject context."""
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor done")

        (project / ".nagori").mkdir()
        (project / ".nagori" / "config.json").write_text('{"nagori_enabled": false}')

        result = run_inject_hook(self._payload(project))
        assert result == 0
        captured = capsys.readouterr()
        assert captured.out.strip() == ""


class TestSweepInjectedMarkers:
    """Issue #12 — stale injection markers are cleaned up opportunistically."""

    def _payload(self, project: Path, session_id: str = "new-session") -> dict:
        return {"cwd": str(project), "hook_event_name": "UserPromptSubmit", "session_id": session_id}

    def test_old_markers_removed(self, project: Path, capsys) -> None:
        """Markers older than short_term_ttl_hours are deleted on next new injection."""
        from nagori.utils import nagori_state_dir, resolve_project_id
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "test")

        # Create a stale marker (mtime = 48 hours ago, TTL = 24h)
        state_dir = nagori_state_dir(resolve_project_id(project))
        state_dir.mkdir(parents=True, exist_ok=True)
        stale_marker = state_dir / ".injected-old-session"
        stale_marker.touch()
        # Set mtime to 48 h ago
        old_mtime = datetime.now(timezone.utc).timestamp() - 48 * 3600
        import os as _os
        _os.utime(stale_marker, (old_mtime, old_mtime))

        run_inject_hook(self._payload(project))

        assert not stale_marker.exists(), "stale marker should have been swept"

    def test_fresh_markers_kept(self, project: Path, capsys) -> None:
        """Markers newer than TTL are not removed."""
        from nagori.utils import nagori_state_dir, resolve_project_id
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "test")

        state_dir = nagori_state_dir(resolve_project_id(project))
        state_dir.mkdir(parents=True, exist_ok=True)
        fresh_marker = state_dir / ".injected-recent-session"
        fresh_marker.touch()
        # mtime is 'now' — well within the 24h TTL

        run_inject_hook(self._payload(project))

        assert fresh_marker.exists(), "fresh marker should not be swept"


class _SyncThread:
    """
    Synchronous drop-in for threading.Thread used in tests.

    Calls the target function immediately on start() so tests can assert
    against mock calls without racing the background thread.
    """
    def __init__(self, target=None, daemon=None, **kwargs):
        self._target = target

    def start(self):
        if self._target:
            self._target()


class TestRunInjectHookSync:
    """Tests for the sync pull + failure warning paths in run_inject_hook.

    UX #8: sync_pull() runs in a background thread (fire-and-forget).
    Tests patch threading.Thread with _SyncThread so the target runs
    synchronously and mock assertions are deterministic.
    """

    def _payload(self, project: Path) -> dict:
        return {"cwd": str(project), "hook_event_name": "UserPromptSubmit", "session_id": "s1"}

    def test_sync_pull_called_when_active(self, project: Path, capsys) -> None:
        """When sync is active, sync_pull() is called before reading SHORT_TERM.md."""
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor")

        with mock.patch("nagori.sync.is_sync_active", return_value=True), \
             mock.patch("nagori.sync.sync_pull") as mock_pull, \
             mock.patch("nagori.sync.record_sync_failure"), \
             mock.patch("threading.Thread", _SyncThread):
            run_inject_hook(self._payload(project))

        mock_pull.assert_called_once()

    def test_sync_pull_not_called_when_inactive(self, project: Path, capsys) -> None:
        """When sync is not active, sync_pull() must not be called."""
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor")

        with mock.patch("nagori.sync.is_sync_active", return_value=False), \
             mock.patch("nagori.sync.sync_pull") as mock_pull:
            run_inject_hook(self._payload(project))

        mock_pull.assert_not_called()

    def test_sync_pull_failure_recorded(self, project: Path, capsys) -> None:
        """When sync_pull() raises, the failure is recorded and hook continues."""
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor")

        with mock.patch("nagori.sync.is_sync_active", return_value=True), \
             mock.patch("nagori.sync.sync_pull", side_effect=RuntimeError("connection refused")), \
             mock.patch("nagori.sync.record_sync_failure") as mock_record, \
             mock.patch("threading.Thread", _SyncThread):
            result = run_inject_hook(self._payload(project))

        assert result == 0  # hook must not fail
        mock_record.assert_called_once()
        assert "connection refused" in str(mock_record.call_args)

    def test_sync_pull_failure_does_not_block_injection(self, project: Path, capsys) -> None:
        """Sync failure must not prevent context injection from happening."""
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor")

        with mock.patch("nagori.sync.is_sync_active", return_value=True), \
             mock.patch("nagori.sync.sync_pull", side_effect=RuntimeError("network down")), \
             mock.patch("nagori.sync.record_sync_failure"), \
             mock.patch("threading.Thread", _SyncThread):
            run_inject_hook(self._payload(project))

        captured = capsys.readouterr()
        assert captured.out.strip() != ""
        output = json.loads(captured.out)
        assert "auth refactor" in output["hookSpecificOutput"]["additionalContext"]

    def test_sync_pull_is_non_blocking(self, project: Path, capsys) -> None:
        """UX #8 — sync_pull runs in a daemon thread (fire-and-forget)."""
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor")

        spawned_threads = []
        original_thread = __import__("threading").Thread

        def capture_thread(**kwargs):
            t = original_thread(**kwargs)
            spawned_threads.append(t)
            return t

        with mock.patch("nagori.sync.is_sync_active", return_value=True), \
             mock.patch("nagori.sync.sync_pull"), \
             mock.patch("threading.Thread", side_effect=capture_thread):
            run_inject_hook(self._payload(project))

        # Verify that a daemon thread was spawned for the sync pull
        assert len(spawned_threads) >= 1
        assert spawned_threads[0].daemon is True

    def test_failure_warning_appended_to_notice(self, project: Path, capsys) -> None:
        """When sync failures exist and not suppressed, warning is appended to systemMessage."""
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor")

        with mock.patch("nagori.sync.is_sync_active", return_value=False), \
             mock.patch("nagori.sync.get_recent_failures",
                        return_value=[{"error": "push failed: auth required", "operation": "push"}]), \
             mock.patch("nagori.sync.is_sync_suppressed", return_value=False):
            run_inject_hook(self._payload(project))

        captured = capsys.readouterr()
        output = json.loads(captured.out)
        assert "⚠️" in output["systemMessage"]
        assert "push failed" in output["systemMessage"]
        assert "nagori sync status" in output["systemMessage"]

    def test_failure_warning_suppressed(self, project: Path, capsys) -> None:
        """When sync warnings are suppressed, no warning is added to systemMessage."""
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor")

        with mock.patch("nagori.sync.is_sync_active", return_value=False), \
             mock.patch("nagori.sync.get_recent_failures",
                        return_value=[{"error": "push failed", "operation": "push"}]), \
             mock.patch("nagori.sync.is_sync_suppressed", return_value=True):
            run_inject_hook(self._payload(project))

        captured = capsys.readouterr()
        output = json.loads(captured.out)
        assert "⚠️" not in output["systemMessage"]

    def test_no_warning_when_no_failures(self, project: Path, capsys) -> None:
        """Clean sync state — no warning appended to systemMessage."""
        now = datetime.now(timezone.utc)
        _write_short_term(project, now, "auth refactor")

        with mock.patch("nagori.sync.is_sync_active", return_value=False), \
             mock.patch("nagori.sync.get_recent_failures", return_value=[]), \
             mock.patch("nagori.sync.is_sync_suppressed", return_value=False):
            run_inject_hook(self._payload(project))

        captured = capsys.readouterr()
        output = json.loads(captured.out)
        assert "⚠️" not in output["systemMessage"]
