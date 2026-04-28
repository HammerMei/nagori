"""
Tests for nagori.registry — flock, atomic write, PID-keyed operations.
"""

import json
import os
import threading
import time
from pathlib import Path

import pytest

from nagori.registry import (
    _empty_registry,
    lock_path,
    mark_dead,
    mark_summarizing,
    move_to_failed,
    pop_pending,
    read,
    registry_path,
    set_skip_capture,
    unmark_summarizing,
    upsert_active,
)


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    """A temporary project directory with .claude/ and .nagori/."""
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".nagori").mkdir()
    return tmp_path


class TestRead:
    def test_empty_when_missing(self, project: Path) -> None:
        data = read(project)
        assert data["active"] == {}
        assert data["pending_summary"] == []
        assert data["summarizing"] == []

    def test_reads_existing(self, project: Path) -> None:
        rpath = registry_path(project)
        rpath.parent.mkdir(parents=True, exist_ok=True)
        rpath.write_text(json.dumps({"active": {"1": {}}, "pending_summary": []}))
        data = read(project)
        assert "1" in data["active"]

    def test_handles_malformed_json(self, project: Path) -> None:
        rpath = registry_path(project)
        rpath.parent.mkdir(parents=True, exist_ok=True)
        rpath.write_text("not-json{{{")
        data = read(project)
        assert data["active"] == {}
        assert data["pending_summary"] == []


class TestUpsertActive:
    def test_creates_new_entry(self, project: Path) -> None:
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        data = read(project)
        assert "1000" in data["active"]
        entry = data["active"]["1000"]
        assert entry["session_id"] == "s1"
        assert entry["pid"] == 1000
        assert entry["skip_capture"] is False

    def test_updates_last_seen_for_same_session(self, project: Path) -> None:
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        time.sleep(0.01)
        first = read(project)["active"]["1000"]["last_seen"]

        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        second = read(project)["active"]["1000"]["last_seen"]
        # last_seen should be updated (or same if within same second)
        assert second >= first

    def test_moves_old_session_to_pending_on_id_change(self, project: Path) -> None:
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        upsert_active(project, pid=1000, session_id="s2", transcript_path="/t/s2.jsonl")

        data = read(project)
        # Old session should be in pending_summary
        assert any(e["session_id"] == "s1" for e in data["pending_summary"])
        # New session in active
        assert data["active"]["1000"]["session_id"] == "s2"

    def test_skip_capture_on_session_id_change_not_queued(self, project: Path) -> None:
        """skip_capture=True on old session should prevent it being queued on /clear."""
        from nagori.registry import _registry_lock, _write_atomic
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        with _registry_lock(project):
            data = read(project)
            data["active"]["1000"]["skip_capture"] = True
            _write_atomic(project, data)

        # Simulate /clear — new session_id on same PID
        upsert_active(project, pid=1000, session_id="s2", transcript_path="/t/s2.jsonl")

        data = read(project)
        assert not any(e["session_id"] == "s1" for e in data["pending_summary"])
        assert data["active"]["1000"]["session_id"] == "s2"

    def test_pid_key_stored_as_string(self, project: Path) -> None:
        upsert_active(project, pid=12345, session_id="s1", transcript_path="/t/s1.jsonl")
        data = read(project)
        assert "12345" in data["active"]
        assert 12345 not in data["active"]


class TestMarkDead:
    def test_moves_to_pending(self, project: Path) -> None:
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        result = mark_dead(project, 1000)
        assert result is True

        data = read(project)
        assert "1000" not in data["active"]
        assert any(e["session_id"] == "s1" for e in data["pending_summary"])

    def test_skip_capture_removes_without_queuing(self, project: Path) -> None:
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        # Manually set skip_capture in registry
        from nagori.registry import _registry_lock, _write_atomic

        with _registry_lock(project):
            data = read(project)
            data["active"]["1000"]["skip_capture"] = True
            _write_atomic(project, data)

        mark_dead(project, 1000)
        data = read(project)
        assert "1000" not in data["active"]
        assert not any(e["session_id"] == "s1" for e in data["pending_summary"])

    def test_returns_false_for_missing_pid(self, project: Path) -> None:
        result = mark_dead(project, 9999)
        assert result is False

    def test_no_duplicate_in_pending_when_same_session_marked_dead_twice(
        self, project: Path
    ) -> None:
        """Two registry entries with the same session_id should only produce one pending item."""
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        upsert_active(project, pid=1001, session_id="s1", transcript_path="/t/s1.jsonl")
        mark_dead(project, 1000)
        mark_dead(project, 1001)

        data = read(project)
        session_ids = [e["session_id"] for e in data["pending_summary"]]
        assert session_ids.count("s1") == 1


class TestPopPending:
    def test_dequeues_in_order(self, project: Path) -> None:
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        upsert_active(project, pid=1001, session_id="s2", transcript_path="/t/s2.jsonl")
        mark_dead(project, 1000)
        mark_dead(project, 1001)

        first = pop_pending(project)
        second = pop_pending(project)
        third = pop_pending(project)

        assert first["session_id"] == "s1"
        assert second["session_id"] == "s2"
        assert third is None

    def test_returns_none_when_empty(self, project: Path) -> None:
        assert pop_pending(project) is None


class TestSetSkipCapture:
    def test_sets_true(self, project: Path) -> None:
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        # set_skip_capture looks up by cwd; project IS the cwd
        session_id = set_skip_capture(project, project, value=True)
        assert session_id == "s1"
        data = read(project)
        assert data["active"]["1000"]["skip_capture"] is True

    def test_sets_false(self, project: Path) -> None:
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        set_skip_capture(project, project, value=True)
        session_id = set_skip_capture(project, project, value=False)
        assert session_id == "s1"
        data = read(project)
        assert data["active"]["1000"]["skip_capture"] is False

    def test_returns_none_when_no_entry(self, project: Path) -> None:
        result = set_skip_capture(project, project, value=True)
        assert result is None


class TestMarkSummarizing:
    def test_prevents_upsert_while_summarizing(self, project: Path) -> None:
        mark_summarizing(project, "s1")
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        data = read(project)
        assert "1000" not in data["active"]

    def test_allows_upsert_after_unmark(self, project: Path) -> None:
        mark_summarizing(project, "s1")
        unmark_summarizing(project, "s1")
        upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")
        data = read(project)
        assert "1000" in data["active"]

    def test_idempotent_mark(self, project: Path) -> None:
        mark_summarizing(project, "s1")
        mark_summarizing(project, "s1")
        data = read(project)
        assert data["summarizing"].count("s1") == 1

    def test_unmark_nonexistent_is_noop(self, project: Path) -> None:
        unmark_summarizing(project, "nonexistent")  # Should not raise


class TestMoveToFailed:
    def test_appends_to_dlq(self, project: Path) -> None:
        item = {"session_id": "s1", "retry_count": 3}
        move_to_failed(project, item)

        data = read(project)
        assert data.get("pending_summary_failed")
        assert data["pending_summary_failed"][0]["session_id"] == "s1"


class TestUpsertActiveRetry:
    """Issue #7 — upsert_active retries on TimeoutError instead of silently dropping."""

    def test_succeeds_on_second_attempt(self, project: Path) -> None:
        """If the lock times out once, the retry succeeds and session is registered."""
        call_count = 0
        original_lock = __import__("nagori.registry", fromlist=["_registry_lock"])._registry_lock

        def flaky_lock(proj):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise TimeoutError("simulated lock timeout")
            return original_lock(proj)

        import time as _time
        with __import__("unittest.mock", fromlist=["patch"]).patch(
            "nagori.registry._registry_lock", side_effect=flaky_lock
        ), __import__("unittest.mock", fromlist=["patch"]).patch(
            "nagori.registry.time.sleep"
        ):
            upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")

        data = read(project)
        assert "1000" in data["active"]

    def test_logs_error_after_all_retries_exhausted(self, project: Path, caplog) -> None:
        """When all retries fail, an ERROR is logged (session not silently dropped)."""
        import logging

        with __import__("unittest.mock", fromlist=["patch"]).patch(
            "nagori.registry._registry_lock", side_effect=TimeoutError("always busy")
        ), __import__("unittest.mock", fromlist=["patch"]).patch(
            "nagori.registry.time.sleep"
        ), caplog.at_level(logging.ERROR, logger="nagori.registry"):
            upsert_active(
                project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl",
                _retries=2,
            )

        assert any("registration dropped" in r.message for r in caplog.records)

    def test_no_retry_on_other_exceptions(self, project: Path) -> None:
        """Non-TimeoutError exceptions propagate immediately (no retry)."""
        call_count = 0

        def boom(proj):
            nonlocal call_count
            call_count += 1
            raise OSError("disk full")

        with __import__("unittest.mock", fromlist=["patch"]).patch(
            "nagori.registry._registry_lock", side_effect=boom
        ), pytest.raises(OSError, match="disk full"):
            upsert_active(project, pid=1000, session_id="s1", transcript_path="/t/s1.jsonl")

        assert call_count == 1  # no retry


class TestConcurrency:
    def test_concurrent_upserts_no_corruption(self, project: Path) -> None:
        """Multiple threads writing simultaneously should not corrupt registry."""
        errors: list[Exception] = []

        def writer(pid: int) -> None:
            try:
                for _ in range(10):
                    upsert_active(
                        project,
                        pid=pid,
                        session_id=f"s{pid}",
                        transcript_path=f"/t/s{pid}.jsonl",
                    )
                    time.sleep(0.001)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"Concurrent write errors: {errors}"
        data = read(project)
        assert "active" in data
        assert "pending_summary" in data
        # Should be able to parse without error
        for entry in data["active"].values():
            assert "session_id" in entry
