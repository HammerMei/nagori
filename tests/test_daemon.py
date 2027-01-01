"""
Tests for nagori.daemon — _is_dead guards, _dedup_active, and related helpers.
"""

import subprocess
from pathlib import Path
from unittest import mock

import pytest

from nagori.daemon import _is_dead, _dedup_active, _resume_cwd
from nagori.registry import read, upsert_active


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    (tmp_path / ".claude").mkdir(parents=True)
    (tmp_path / ".nagori").mkdir()
    return tmp_path


class TestPromptFormat:
    """
    Issue #10 follow-up: str.format() does NOT re-parse substituted values,
    so braces inside session_id / ended_at / project path are safe as-is.
    """

    @pytest.fixture()
    def project(self, tmp_path: Path) -> Path:
        (tmp_path / ".claude").mkdir(parents=True)
        return tmp_path

    def _pending_item(self, session_id: str = "abc-123", ended_at: str = "2026-04-23T10:00:00Z") -> dict:
        return {
            "session_id": session_id,
            "transcript_path": "/fake/transcript.jsonl",
            "project": "/fake/project",
            "tool": "claude-code",
            "ended_at": ended_at,
            "retry_count": 0,
        }

    def test_session_id_with_braces_does_not_raise(self, project: Path) -> None:
        """Braces in session_id pass through str.format() literally — no KeyError."""
        item = self._pending_item(session_id="abc{broken}123")
        with mock.patch("nagori.daemon._summarize_claude_code") as mock_summ, \
             mock.patch("nagori.registry.mark_summarizing"), \
             mock.patch("nagori.registry.unmark_summarizing"), \
             mock.patch("nagori.sync.is_sync_active", return_value=False):
            from nagori.daemon import _summarize
            _summarize(project, item)
        mock_summ.assert_called_once()

    def test_ended_at_with_braces_does_not_raise(self, project: Path) -> None:
        """Braces in ended_at pass through str.format() literally — no KeyError."""
        item = self._pending_item(ended_at="{bad-timestamp}")
        with mock.patch("nagori.daemon._summarize_claude_code") as mock_summ, \
             mock.patch("nagori.registry.mark_summarizing"), \
             mock.patch("nagori.registry.unmark_summarizing"), \
             mock.patch("nagori.sync.is_sync_active", return_value=False):
            from nagori.daemon import _summarize
            _summarize(project, item)
        mock_summ.assert_called_once()

    def test_prompt_contains_original_values_unchanged(self, project: Path) -> None:
        """Values with braces appear unchanged (not double-escaped) in the prompt."""
        item = self._pending_item(session_id="id{x}1", ended_at="{ts}")
        captured: list[str] = []

        def capture(proj, it, prompt):
            captured.append(prompt)

        with mock.patch("nagori.daemon._summarize_claude_code", side_effect=capture), \
             mock.patch("nagori.registry.mark_summarizing"), \
             mock.patch("nagori.registry.unmark_summarizing"), \
             mock.patch("nagori.sync.is_sync_active", return_value=False):
            from nagori.daemon import _summarize
            _summarize(project, item)

        assert captured
        # Original values appear as-is — not corrupted to {{x}} or similar
        assert "id{x}1" in captured[0]
        assert "{ts}" in captured[0]


class TestEnsureSingleton:
    """Bug #1 — _ensure_singleton handles PermissionError / stale PID / corrupt file."""

    @pytest.fixture()
    def pid_file(self, tmp_path: Path):
        """Patch DAEMON_PID_FILE to a temp path so tests don't touch ~/.nagori/."""
        pid_path = tmp_path / "daemon.pid"
        with mock.patch("nagori.daemon.DAEMON_PID_FILE", pid_path):
            yield pid_path

    def test_no_pid_file_proceeds(self, pid_file: Path) -> None:
        """When no PID file exists, _ensure_singleton returns without calling sys.exit."""
        from nagori.daemon import _ensure_singleton
        _ensure_singleton()  # must not raise or exit

    def test_stale_pid_file_proceeds(self, pid_file: Path) -> None:
        """Stale PID (ProcessLookupError from os.kill) → unlink + re-claim → proceeds."""
        pid_file.write_text("999999")
        from nagori.daemon import _ensure_singleton
        with mock.patch("os.kill", side_effect=ProcessLookupError):
            _ensure_singleton()  # should not sys.exit
        # After handling stale PID, the file should still exist (re-claimed)
        assert pid_file.exists()

    def test_running_daemon_exits_0(self, pid_file: Path) -> None:
        """Live PID (os.kill succeeds) → sys.exit(0) so the new process yields."""
        pid_file.write_text("1234")
        from nagori.daemon import _ensure_singleton
        with mock.patch("os.kill", return_value=None), \
             pytest.raises(SystemExit) as exc_info:
            _ensure_singleton()
        assert exc_info.value.code == 0

    def test_different_user_daemon_exits_1(self, pid_file: Path) -> None:
        """Bug #1 — PermissionError (process owned by different user) → sys.exit(1)."""
        pid_file.write_text("1234")
        from nagori.daemon import _ensure_singleton
        with mock.patch("os.kill", side_effect=PermissionError), \
             pytest.raises(SystemExit) as exc_info:
            _ensure_singleton()
        assert exc_info.value.code == 1

    def test_corrupt_pid_file_proceeds(self, pid_file: Path) -> None:
        """PID file contains non-integer content → ValueError → daemon proceeds."""
        pid_file.write_text("not-a-pid\n")
        from nagori.daemon import _ensure_singleton
        _ensure_singleton()  # must not raise or exit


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


class TestSummarizeSync:
    """Tests for the sync push path inside _summarize()."""

    @pytest.fixture()
    def summarize_project(self, tmp_path: Path) -> Path:
        (tmp_path / ".claude").mkdir(parents=True)
        return tmp_path

    def _pending_item(self) -> dict:
        return {
            "session_id": "abc-123",
            "transcript_path": "/fake/transcript.jsonl",
            "project": "/fake/project",
            "tool": "claude-code",
            "ended_at": "2026-04-23T10:00:00Z",
            "retry_count": 0,
        }

    def _run_summarize(self, project, item, sync_active=False, push_raises=None):
        from nagori.daemon import _summarize

        # mark_summarizing/unmark_summarizing are imported locally inside _summarize,
        # so mock them at the registry source.
        push_patch = (
            mock.patch("nagori.sync.sync_push", side_effect=push_raises)
            if push_raises
            else mock.patch("nagori.sync.sync_push")
        )
        with mock.patch("nagori.daemon._summarize_claude_code"), \
             mock.patch("nagori.registry.mark_summarizing"), \
             mock.patch("nagori.registry.unmark_summarizing"), \
             mock.patch("nagori.sync.is_sync_active", return_value=sync_active), \
             push_patch as mock_push, \
             mock.patch("nagori.sync.record_sync_failure") as mock_record, \
             mock.patch("nagori.sync.clear_sync_failures") as mock_clear:
            _summarize(project, item)
            return mock_push, mock_record, mock_clear

    def test_sync_push_called_after_success(self, summarize_project: Path) -> None:
        """Successful summarization triggers sync_push when sync is active."""
        mock_push, _, _ = self._run_summarize(
            summarize_project, self._pending_item(), sync_active=True
        )
        mock_push.assert_called_once()

    def test_sync_push_not_called_when_inactive(self, summarize_project: Path) -> None:
        """When sync is not active, sync_push must not be called."""
        mock_push, _, _ = self._run_summarize(
            summarize_project, self._pending_item(), sync_active=False
        )
        mock_push.assert_not_called()

    def test_sync_clear_called_on_push_success(self, summarize_project: Path) -> None:
        """Successful push clears the failure log."""
        _, _, mock_clear = self._run_summarize(
            summarize_project, self._pending_item(), sync_active=True
        )
        mock_clear.assert_called_once()

    def test_sync_failure_recorded_on_push_error(self, summarize_project: Path) -> None:
        """When sync_push raises, the failure is recorded and summarization still succeeds."""
        mock_push, mock_record, mock_clear = self._run_summarize(
            summarize_project,
            self._pending_item(),
            sync_active=True,
            push_raises=RuntimeError("network unreachable"),
        )
        mock_push.assert_called_once()
        mock_record.assert_called_once()
        assert "network unreachable" in str(mock_record.call_args)
        mock_clear.assert_not_called()

    def test_sync_not_called_on_summarization_failure(self, summarize_project: Path) -> None:
        """When summarization itself fails, sync_push must not be called."""
        from nagori.daemon import _summarize

        item = self._pending_item()
        with mock.patch("nagori.daemon._summarize_claude_code",
                        side_effect=RuntimeError("claude not found")), \
             mock.patch("nagori.registry.mark_summarizing"), \
             mock.patch("nagori.registry.unmark_summarizing"), \
             mock.patch("nagori.registry.push_pending"), \
             mock.patch("nagori.sync.is_sync_active", return_value=True), \
             mock.patch("nagori.sync.sync_push") as mock_push:
            _summarize(summarize_project, item)

        mock_push.assert_not_called()


class TestSummarizeLLMValidation:
    """Bug #3 — validate LLM stdout before writing SHORT_TERM.md."""

    @pytest.fixture()
    def project(self, tmp_path: Path) -> Path:
        (tmp_path / ".claude").mkdir(parents=True)
        return tmp_path

    def _item(self) -> dict:
        return {
            "session_id": "abc-123",
            "transcript_path": "/fake/transcript.jsonl",
            "project": "/fake/project",
            "tool": "claude-code",
            "ended_at": "2026-04-23T10:00:00Z",
            "retry_count": 0,
        }

    def _mock_result(self, stdout: str, returncode: int = 0) -> mock.MagicMock:
        r = mock.MagicMock()
        r.returncode = returncode
        r.stdout = stdout
        r.stderr = ""
        return r

    def test_valid_content_written_to_short_term(self, project: Path) -> None:
        """Valid output (starts with '# Nagori') is written to SHORT_TERM.md."""
        from nagori.daemon import _summarize_claude_code

        valid_content = (
            "# Nagori — Short-Term Memory\n"
            "**Session:** abc-123 | **Ended:** 2026-04-23T10:00:00Z | "
            "**Type:** auto | **Label:** test session\n"
        )
        with mock.patch("nagori.daemon._get_claude_bin", return_value="claude"), \
             mock.patch("subprocess.run", return_value=self._mock_result(valid_content)):
            _summarize_claude_code(project, self._item(), "prompt")

        from nagori.utils import nagori_sessions_dir, resolve_project_id
        short_term = nagori_sessions_dir(resolve_project_id(project)) / "SHORT_TERM.md"
        assert short_term.exists()
        assert short_term.read_text().startswith("# Nagori")

    def test_empty_content_raises(self, project: Path) -> None:
        """Empty LLM output raises RuntimeError — no file written."""
        from nagori.daemon import _summarize_claude_code

        with mock.patch("nagori.daemon._get_claude_bin", return_value="claude"), \
             mock.patch("subprocess.run", return_value=self._mock_result("")), \
             pytest.raises(RuntimeError, match="empty output"):
            _summarize_claude_code(project, self._item(), "prompt")

    def test_non_nagori_content_raises_for_claude_code(self, project: Path) -> None:
        """Bug #3 — content not starting with '# Nagori' raises RuntimeError."""
        from nagori.daemon import _summarize_claude_code

        garbage = "Sure! Here's your summary:\n\n## Recent Conversation\n- did stuff"
        with mock.patch("nagori.daemon._get_claude_bin", return_value="claude"), \
             mock.patch("subprocess.run", return_value=self._mock_result(garbage)), \
             pytest.raises(RuntimeError, match="doesn't look like a nagori summary"):
            _summarize_claude_code(project, self._item(), "prompt")

    def test_non_nagori_content_raises_for_opencode(self, project: Path) -> None:
        """Bug #3 (opencode path) — same validation applies."""
        from nagori.daemon import _summarize_opencode

        item = {**self._item(), "tool": "opencode"}
        garbage = "Here is the handoff summary you requested."
        with mock.patch("subprocess.run", return_value=self._mock_result(garbage)), \
             pytest.raises(RuntimeError, match="doesn't look like a nagori summary"):
            _summarize_opencode(project, item, "prompt")

    def test_non_zero_exit_raises(self, project: Path) -> None:
        """Non-zero claude exit code raises RuntimeError regardless of stdout."""
        from nagori.daemon import _summarize_claude_code

        with mock.patch("nagori.daemon._get_claude_bin", return_value="claude"), \
             mock.patch("subprocess.run",
                        return_value=self._mock_result("# Nagori …", returncode=1)), \
             pytest.raises(RuntimeError, match="exit 1"):
            _summarize_claude_code(project, self._item(), "prompt")

    def test_claude_uses_configured_model(self, project: Path) -> None:
        """summarization_model config key overrides the default 'haiku' for Claude Code."""
        from nagori.daemon import _summarize_claude_code

        valid_content = "# Nagori — Short-Term Memory\n**Session:** abc-123 | **Ended:** 2026-04-23T10:00:00Z | **Type:** auto | **Label:** test\n"
        captured: list[list[str]] = []

        def capture_run(cmd, **_kw):
            captured.append(cmd)
            return self._mock_result(valid_content)

        with mock.patch("nagori.daemon._get_claude_bin", return_value="claude"), \
             mock.patch("nagori.utils.load_global_config", return_value={"claude_summarization_model": "claude-sonnet-4-5"}), \
             mock.patch("subprocess.run", side_effect=capture_run):
            _summarize_claude_code(project, self._item(), "prompt")

        assert "--model" in captured[0]
        assert captured[0][captured[0].index("--model") + 1] == "claude-sonnet-4-5"

    def test_claude_defaults_to_haiku_when_model_not_configured(self, project: Path) -> None:
        """When summarization_model is absent, Claude Code falls back to 'haiku'."""
        from nagori.daemon import _summarize_claude_code

        valid_content = "# Nagori — Short-Term Memory\n**Session:** abc-123 | **Ended:** 2026-04-23T10:00:00Z | **Type:** auto | **Label:** test\n"
        captured: list[list[str]] = []

        def capture_run(cmd, **_kw):
            captured.append(cmd)
            return self._mock_result(valid_content)

        with mock.patch("nagori.daemon._get_claude_bin", return_value="claude"), \
             mock.patch("nagori.utils.load_global_config", return_value={}), \
             mock.patch("subprocess.run", side_effect=capture_run):
            _summarize_claude_code(project, self._item(), "prompt")

        assert "--model" in captured[0]
        assert captured[0][captured[0].index("--model") + 1] == "haiku"

    def test_opencode_passes_model_when_configured(self, project: Path) -> None:
        """When summarization_model is set, opencode run receives --model."""
        from nagori.daemon import _summarize_opencode

        valid_content = "# Nagori — Short-Term Memory\n**Session:** abc-123 | **Ended:** 2026-04-23T10:00:00Z | **Type:** auto | **Label:** test\n"
        captured: list[list[str]] = []

        def capture_run(cmd, **_kw):
            captured.append(cmd)
            return self._mock_result(valid_content)

        item = {**self._item(), "tool": "opencode", "session_id": "sess-oc"}
        with mock.patch("nagori.utils.load_global_config", return_value={"opencode_summarization_model": "claude-haiku-4-5"}), \
             mock.patch("subprocess.run", side_effect=capture_run):
            _summarize_opencode(project, item, "prompt")

        assert "--model" in captured[0]
        assert captured[0][captured[0].index("--model") + 1] == "claude-haiku-4-5"

    def test_opencode_omits_model_when_not_configured(self, project: Path) -> None:
        """When summarization_model is absent, opencode run gets no --model flag."""
        from nagori.daemon import _summarize_opencode

        valid_content = "# Nagori — Short-Term Memory\n**Session:** abc-123 | **Ended:** 2026-04-23T10:00:00Z | **Type:** auto | **Label:** test\n"
        captured: list[list[str]] = []

        def capture_run(cmd, **_kw):
            captured.append(cmd)
            return self._mock_result(valid_content)

        item = {**self._item(), "tool": "opencode", "session_id": "sess-oc"}
        with mock.patch("nagori.utils.load_global_config", return_value={}), \
             mock.patch("subprocess.run", side_effect=capture_run):
            _summarize_opencode(project, item, "prompt")

        assert "--model" not in captured[0]

    def test_bad_output_causes_retry_in_summarize(self, project: Path) -> None:
        """When LLM validation fails, _summarize re-queues for retry."""
        from nagori.daemon import _summarize

        item = self._item()
        garbage_result = self._mock_result("Oops, I forgot the format.")
        with mock.patch("nagori.daemon._get_claude_bin", return_value="claude"), \
             mock.patch("subprocess.run", return_value=garbage_result), \
             mock.patch("nagori.registry.mark_summarizing"), \
             mock.patch("nagori.registry.unmark_summarizing"), \
             mock.patch("nagori.registry.push_pending") as mock_push_pending, \
             mock.patch("nagori.sync.is_sync_active", return_value=False):
            _summarize(project, item)

        # Should be re-queued (retry_count 0 < MAX_RETRIES 3)
        mock_push_pending.assert_called_once()
        requeued = mock_push_pending.call_args[0][1]
        assert requeued["retry_count"] == 1


# ---------------------------------------------------------------------------
# _is_transcript_too_small / min_transcript_size_bytes
# ---------------------------------------------------------------------------


class TestCustomLabel:
    """Custom session label is injected into the summarization prompt."""

    def _item(self, custom_label: str = "") -> dict:
        base = {
            "session_id": "abc-123",
            "transcript_path": "/fake/t.jsonl",
            "project": "/fake/project",
            "tool": "claude-code",
            "ended_at": "2026-04-30T10:00:00Z",
            "retry_count": 0,
        }
        if custom_label:
            base["custom_label"] = custom_label
        return base

    def _mock_result(self, stdout: str, returncode: int = 0) -> mock.MagicMock:
        r = mock.MagicMock()
        r.returncode = returncode
        r.stdout = stdout
        r.stderr = ""
        return r

    def test_custom_label_appears_in_prompt(self, tmp_path: Path) -> None:
        """When custom_label is set, it is injected verbatim into the prompt."""
        from nagori.daemon import _summarize

        project = tmp_path / "proj"
        project.mkdir()
        item = {**self._item("auth refactor"), "project": str(project)}

        valid_content = "# Nagori — Short-Term Memory\n**Session:** abc-123 | **Ended:** 2026-04-30T10:00:00Z | **Type:** auto | **Label:** auth refactor\n"
        prompts_seen: list[str] = []

        def capture(cmd, **_kw):
            # The prompt is the last positional arg to claude --print
            prompts_seen.append(cmd[cmd.index("--print") + 1])
            return self._mock_result(valid_content)

        with mock.patch("nagori.daemon._get_claude_bin", return_value="claude"), \
             mock.patch("subprocess.run", side_effect=capture), \
             mock.patch("nagori.registry.mark_summarizing"), \
             mock.patch("nagori.registry.unmark_summarizing"), \
             mock.patch("nagori.sync.is_sync_active", return_value=False):
            _summarize(project, item)

        assert len(prompts_seen) == 1
        assert "auth refactor" in prompts_seen[0]
        assert "use this label exactly" in prompts_seen[0]

    def test_no_custom_label_uses_placeholder(self, tmp_path: Path) -> None:
        """Without custom_label the prompt asks the LLM to generate a description."""
        from nagori.daemon import _summarize

        project = tmp_path / "proj"
        project.mkdir()
        item = {**self._item(), "project": str(project)}

        valid_content = "# Nagori — Short-Term Memory\n**Session:** abc-123 | **Ended:** 2026-04-30T10:00:00Z | **Type:** auto | **Label:** some label\n"
        prompts_seen: list[str] = []

        def capture(cmd, **_kw):
            prompts_seen.append(cmd[cmd.index("--print") + 1])
            return self._mock_result(valid_content)

        with mock.patch("nagori.daemon._get_claude_bin", return_value="claude"), \
             mock.patch("subprocess.run", side_effect=capture), \
             mock.patch("nagori.registry.mark_summarizing"), \
             mock.patch("nagori.registry.unmark_summarizing"), \
             mock.patch("nagori.sync.is_sync_active", return_value=False):
            _summarize(project, item)

        assert "<3-5 word description>" in prompts_seen[0]
        assert "use this label exactly" not in prompts_seen[0]


class TestTranscriptSizeCheck:
    def _item(self, transcript_path: str = "") -> dict:
        return {
            "session_id": "abc-123",
            "transcript_path": transcript_path,
            "tool": "claude-code",
            "ended_at": "2026-04-23T10:00:00Z",
            "retry_count": 0,
        }

    def test_disabled_when_min_is_zero(self, tmp_path: Path) -> None:
        """min_transcript_size_bytes=0 (default) never skips."""
        from nagori.daemon import _is_transcript_too_small

        small = tmp_path / "small.jsonl"
        small.write_text("x")  # 1 byte
        with mock.patch("nagori.utils.load_global_config", return_value={}):
            assert _is_transcript_too_small(self._item(str(small))) is False

    def test_skips_when_transcript_below_threshold(self, tmp_path: Path) -> None:
        from nagori.daemon import _is_transcript_too_small

        small = tmp_path / "small.jsonl"
        small.write_bytes(b"x" * 100)
        with mock.patch("nagori.utils.load_global_config", return_value={"min_transcript_size_bytes": 5000}):
            assert _is_transcript_too_small(self._item(str(small))) is True

    def test_passes_when_transcript_at_or_above_threshold(self, tmp_path: Path) -> None:
        from nagori.daemon import _is_transcript_too_small

        big = tmp_path / "big.jsonl"
        big.write_bytes(b"x" * 5000)
        with mock.patch("nagori.utils.load_global_config", return_value={"min_transcript_size_bytes": 5000}):
            assert _is_transcript_too_small(self._item(str(big))) is False

    def test_no_skip_when_transcript_path_empty(self) -> None:
        """OpenCode sessions have no transcript_path — never skipped by size."""
        from nagori.daemon import _is_transcript_too_small

        with mock.patch("nagori.utils.load_global_config", return_value={"min_transcript_size_bytes": 5000}):
            assert _is_transcript_too_small(self._item("")) is False

    def test_no_skip_when_transcript_missing(self, tmp_path: Path) -> None:
        """If the file doesn't exist (e.g. already cleaned up), don't skip."""
        from nagori.daemon import _is_transcript_too_small

        missing = tmp_path / "gone.jsonl"
        with mock.patch("nagori.utils.load_global_config", return_value={"min_transcript_size_bytes": 5000}):
            assert _is_transcript_too_small(self._item(str(missing))) is False

    def test_opencode_skips_when_message_data_below_threshold(self) -> None:
        """OpenCode sessions use SQLite message size instead of a file."""
        from nagori.daemon import _is_transcript_too_small

        item = {
            "session_id": "oc-sess",
            "transcript_path": "",
            "tool": "opencode",
        }
        with mock.patch("nagori.utils.load_global_config", return_value={"min_transcript_size_bytes": 5000}), \
             mock.patch("nagori.hook_opencode._get_opencode_message_size", return_value=200):
            assert _is_transcript_too_small(item) is True

    def test_opencode_passes_when_message_data_above_threshold(self) -> None:
        from nagori.daemon import _is_transcript_too_small

        item = {
            "session_id": "oc-sess",
            "transcript_path": "",
            "tool": "opencode",
        }
        with mock.patch("nagori.utils.load_global_config", return_value={"min_transcript_size_bytes": 5000}), \
             mock.patch("nagori.hook_opencode._get_opencode_message_size", return_value=50000):
            assert _is_transcript_too_small(item) is False

    def test_opencode_no_skip_when_db_unavailable(self) -> None:
        """If SQLite is unavailable, don't skip — let summarization attempt it."""
        from nagori.daemon import _is_transcript_too_small

        item = {
            "session_id": "oc-sess",
            "transcript_path": "",
            "tool": "opencode",
        }
        with mock.patch("nagori.utils.load_global_config", return_value={"min_transcript_size_bytes": 5000}), \
             mock.patch("nagori.hook_opencode._get_opencode_message_size", return_value=None):
            assert _is_transcript_too_small(item) is False

    def test_summarize_skips_small_transcript(self, tmp_path: Path) -> None:
        """_summarize returns early without calling the LLM when transcript is too small."""
        from nagori.daemon import _summarize

        project = tmp_path / "proj"
        project.mkdir()
        small = tmp_path / "small.jsonl"
        small.write_bytes(b"x" * 100)

        item = {**self._item(str(small)), "project": str(project)}
        with mock.patch("nagori.utils.load_global_config", return_value={"min_transcript_size_bytes": 5000}), \
             mock.patch("nagori.registry.mark_summarizing") as mock_mark, \
             mock.patch("nagori.daemon._get_claude_bin", return_value="claude"), \
             mock.patch("subprocess.run") as mock_run:
            _summarize(project, item)

        # LLM must NOT have been called
        mock_run.assert_not_called()
        # mark_summarizing must NOT have been called (we return before it)
        mock_mark.assert_not_called()


# ---------------------------------------------------------------------------
# _resume_cwd — project-scoped --resume cwd derivation
# ---------------------------------------------------------------------------


class TestResumeCwd:
    """
    _resume_cwd derives the cwd for `claude --resume` from transcript_path.

    Claude --resume is project-scoped: it only finds a session if the cwd maps
    to the same project key as the JSONL.  The JSONL path encodes the original
    project key, so we reverse it to get the correct cwd.
    """

    def _item(self, transcript_path: str = "") -> dict:
        return {"session_id": "abc", "transcript_path": transcript_path}

    def test_returns_fallback_when_no_transcript(self, tmp_path: Path) -> None:
        result = _resume_cwd(self._item(""), tmp_path)
        assert result == tmp_path

    def test_returns_fallback_when_no_projects_marker(self, tmp_path: Path) -> None:
        result = _resume_cwd(self._item("/some/random/path/session.jsonl"), tmp_path)
        assert result == tmp_path

    def test_returns_fallback_when_key_has_no_leading_dash(self, tmp_path: Path) -> None:
        transcript = f"/Users/alice/.claude/projects/BADKEY/abc.jsonl"
        result = _resume_cwd(self._item(transcript), tmp_path)
        assert result == tmp_path

    def test_derives_correct_cwd_when_dir_exists(self, tmp_path: Path) -> None:
        # Use a path with NO dashes in any component so the reversal is unambiguous.
        # We mock Path.is_dir so we don't need an actual filesystem path.
        target = Path("/Users/alice/workspace/assistant")  # no dashes in any component
        key = "-Users-alice-workspace-assistant"
        transcript = f"/Users/alice/.claude/projects/{key}/session.jsonl"
        with mock.patch.object(Path, "is_dir", lambda self: self == target):
            result = _resume_cwd(self._item(transcript), Path("/fallback"))
        assert result == target

    def test_falls_back_when_reversed_dir_missing(self, tmp_path: Path) -> None:
        # Key that reverses to a non-existent path (is_dir returns False for all)
        transcript = "/Users/alice/.claude/projects/-does-not-exist-at-all/abc.jsonl"
        with mock.patch.object(Path, "is_dir", return_value=False):
            result = _resume_cwd(self._item(transcript), tmp_path)
        assert result == tmp_path

    def test_real_world_example(self, tmp_path: Path) -> None:
        """
        Reproduce the actual bug: session created in /workspace/assistant
        but registered under /workspace/nagori.

        _resume_cwd must return the assistant path (derived from transcript),
        NOT the nagori fallback.
        """
        # Use clean paths with no dashes so the reversal is unambiguous.
        assistant_dir = Path("/Users/alice/workspace/assistant")
        nagori_dir = Path("/Users/alice/workspace/nagori")

        key = "-Users-alice-workspace-assistant"
        transcript = f"/Users/alice/.claude/projects/{key}/3c314a21-abc.jsonl"

        # Only assistant_dir.is_dir() → True
        with mock.patch.object(Path, "is_dir", lambda self: self == assistant_dir):
            result = _resume_cwd(self._item(transcript), nagori_dir)
        assert result == assistant_dir
