"""
Tests for nagori.daemon — _is_dead guards, _dedup_active, and related helpers.
"""

from pathlib import Path
from unittest import mock

import pytest

from nagori.daemon import _is_dead, _dedup_active
from nagori.registry import read, upsert_active


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    (tmp_path / ".claude").mkdir(parents=True)
    (tmp_path / ".nagori").mkdir()
    return tmp_path


class TestIsDead:
    def test_zero_pid_is_dead(self) -> None:
        """pid=0 would signal the whole process group — must be treated as dead."""
        assert _is_dead(0, "claude-code") is True

    def test_negative_pid_is_dead(self) -> None:
        assert _is_dead(-1, "claude-code") is True

    def test_current_process_is_alive(self) -> None:
        import os
        from unittest.mock import patch, MagicMock
        # Patch subprocess.run so the ps name check sees "claude" in the command
        mock_result = MagicMock()
        mock_result.stdout = "/usr/local/bin/claude --session abc\n"
        with patch("subprocess.run", return_value=mock_result):
            assert _is_dead(os.getpid(), "claude-code") is False

    def test_nonexistent_pid_is_dead(self) -> None:
        # PID 2^22 is extremely unlikely to exist
        assert _is_dead(4194304, "claude-code") is True


class TestDedupActive:
    def test_single_entry_unchanged(self, project: Path) -> None:
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        _dedup_active(project)
        data = read(project)
        assert "1000" in data["active"]

    def test_removes_duplicate_session_ids_keeps_most_recent(self, project: Path) -> None:
        """When two PIDs share a session_id, the one with the later last_seen survives."""
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        upsert_active(project, pid=1001, session_id="s1", transcript_path="/t/s1.jsonl")

        data = read(project)
        assert len(data["active"]) == 2  # both present before dedup

        _dedup_active(project)
        data = read(project)
        assert len(data["active"]) == 1
        # The survivor should be the last-registered (most recent last_seen)
        survivor = list(data["active"].values())[0]
        assert survivor["session_id"] == "s1"

    def test_dedup_does_not_affect_pending_summary(self, project: Path) -> None:
        """Removed duplicates should NOT be queued for summarization."""
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        upsert_active(project, pid=1001, session_id="s1", transcript_path="/t/s1.jsonl")
        _dedup_active(project)
        data = read(project)
        assert data["pending_summary"] == []

    def test_different_session_ids_both_kept(self, project: Path) -> None:
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        upsert_active(project, pid=1001, session_id="s2", transcript_path="/t/s2.jsonl")
        _dedup_active(project)
        data = read(project)
        assert len(data["active"]) == 2

    def test_noop_on_empty_active(self, project: Path) -> None:
        _dedup_active(project)  # should not raise
        data = read(project)
        assert data["active"] == {}
