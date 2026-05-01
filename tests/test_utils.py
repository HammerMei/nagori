"""
Tests for nagori.utils — resolve_project_id, load_global_config cache, and helpers.
"""

import json
from pathlib import Path
from unittest import mock

import pytest

import nagori.utils as _utils_mod
from nagori.utils import resolve_project_id, slugify


class TestLoadGlobalConfigCache:
    """Issue #14 — load_global_config must cache per NAGORI_ROOT path."""

    def test_returns_config_contents(self, isolate_nagori_root: Path) -> None:
        from nagori.utils import load_global_config
        (isolate_nagori_root / "config.json").write_text(
            json.dumps({"short_term_ttl_hours": 48})
        )
        cfg = load_global_config()
        assert cfg["short_term_ttl_hours"] == 48

    def test_result_is_cached(self, isolate_nagori_root: Path) -> None:
        """Second call returns same object without re-reading disk."""
        from nagori.utils import load_global_config
        (isolate_nagori_root / "config.json").write_text(json.dumps({"k": "v"}))
        first = load_global_config()
        # Overwrite the file on disk — cached result should still be the first read
        (isolate_nagori_root / "config.json").write_text(json.dumps({"k": "changed"}))
        second = load_global_config()
        assert second is first  # same object = cache hit

    def test_cache_invalidates_when_nagori_root_changes(self, tmp_path: Path) -> None:
        """Patching NAGORI_ROOT to a new path triggers a fresh read."""
        from nagori.utils import load_global_config

        root_a = tmp_path / "root_a"
        root_b = tmp_path / "root_b"
        root_a.mkdir()
        root_b.mkdir()
        (root_a / "config.json").write_text(json.dumps({"src": "a"}))
        (root_b / "config.json").write_text(json.dumps({"src": "b"}))

        with mock.patch.object(_utils_mod, "NAGORI_ROOT", root_a):
            _utils_mod._global_config_cache = None  # clear any leftover cache
            cfg_a = load_global_config()

        with mock.patch.object(_utils_mod, "NAGORI_ROOT", root_b):
            cfg_b = load_global_config()

        assert cfg_a["src"] == "a"
        assert cfg_b["src"] == "b"

    def test_missing_config_returns_empty_dict(self, isolate_nagori_root: Path) -> None:
        from nagori.utils import load_global_config
        # No config.json written
        assert load_global_config() == {}


class TestSlugify:
    def test_lowercases(self) -> None:
        assert slugify("MyApp") == "myapp"

    def test_replaces_special_chars_with_hyphen(self) -> None:
        assert slugify("my app/project") == "my-app-project"

    def test_strips_leading_trailing_hyphens(self) -> None:
        assert slugify("/myapp/") == "myapp"

    def test_empty_string_returns_unknown(self) -> None:
        assert slugify("") == "unknown"

    def test_only_special_chars_returns_unknown(self) -> None:
        assert slugify("///") == "unknown"


class TestResolveProjectId:
    """Tests for resolve_project_id — priority order and collision safety."""

    # ── Priority 1: explicit per-project override ────────────────────────────

    def test_explicit_project_id_wins(self, tmp_path: Path) -> None:
        """Per-project config project_id takes precedence over everything."""
        result = resolve_project_id(
            tmp_path,
            project_config={"project_id": "my-custom-id"},
            global_config={},
        )
        assert result == "my-custom-id"

    def test_explicit_id_overrides_base_dirs(self, tmp_path: Path) -> None:
        result = resolve_project_id(
            tmp_path,
            project_config={"project_id": "override"},
            global_config={"project_base_dirs": [str(tmp_path.parent)]},
        )
        assert result == "override"

    # ── Priority 2: project_base_dirs ────────────────────────────────────────

    def test_project_base_dirs_relative_slug(self, tmp_path: Path) -> None:
        """When project is under a base dir, the ID is the relative path slug."""
        project = tmp_path / "workspace" / "myapp"
        project.mkdir(parents=True)
        result = resolve_project_id(
            project,
            project_config={},
            global_config={"project_base_dirs": [str(tmp_path)]},
        )
        assert result == "workspace-myapp"

    def test_project_base_dirs_direct_child(self, tmp_path: Path) -> None:
        """Project directly under a base dir → just the basename."""
        project = tmp_path / "myapp"
        project.mkdir()
        result = resolve_project_id(
            project,
            project_config={},
            global_config={"project_base_dirs": [str(tmp_path)]},
        )
        assert result == "myapp"

    def test_project_base_dirs_skips_non_matching(self, tmp_path: Path) -> None:
        """Non-matching base dirs are skipped, falls through to home-relative."""
        project = tmp_path / "myapp"
        project.mkdir()
        other_base = tmp_path / "other"
        other_base.mkdir()

        with mock.patch("nagori.utils.Path.home", return_value=tmp_path):
            result = resolve_project_id(
                project,
                project_config={},
                global_config={"project_base_dirs": [str(other_base)]},
            )
        # No base_dirs match → falls to home-relative → "myapp"
        assert result == "myapp"

    # ── Priority 3: relative-to-home (Issue #3 fix) ──────────────────────────

    def test_same_basename_different_parent_no_collision(self, tmp_path: Path) -> None:
        """Issue #3 — two projects with same name in different dirs get distinct IDs."""
        work_myapp = tmp_path / "work" / "myapp"
        personal_myapp = tmp_path / "personal" / "myapp"
        work_myapp.mkdir(parents=True)
        personal_myapp.mkdir(parents=True)

        with mock.patch("nagori.utils.Path.home", return_value=tmp_path):
            id_work = resolve_project_id(work_myapp, project_config={}, global_config={})
            id_personal = resolve_project_id(personal_myapp, project_config={}, global_config={})

        assert id_work != id_personal
        assert id_work == "work-myapp"
        assert id_personal == "personal-myapp"

    def test_project_directly_in_home_stays_clean(self, tmp_path: Path) -> None:
        """~/myapp (top-level in home) → 'myapp', same as the old basename default."""
        project = tmp_path / "myapp"
        project.mkdir()

        with mock.patch("nagori.utils.Path.home", return_value=tmp_path):
            result = resolve_project_id(project, project_config={}, global_config={})

        assert result == "myapp"

    def test_nested_project_includes_parent_dirs(self, tmp_path: Path) -> None:
        """~/workspace/company/project → 'workspace-company-project'."""
        project = tmp_path / "workspace" / "company" / "project"
        project.mkdir(parents=True)

        with mock.patch("nagori.utils.Path.home", return_value=tmp_path):
            result = resolve_project_id(project, project_config={}, global_config={})

        assert result == "workspace-company-project"

    # ── Priority 4: full path slug for outside-home projects ─────────────────

    def test_outside_home_uses_full_path_slug(self, tmp_path: Path) -> None:
        """Projects outside home fall through to full path slug."""
        project = tmp_path / "myapp"
        project.mkdir()
        other_home = tmp_path / "other-home"
        other_home.mkdir()

        with mock.patch("nagori.utils.Path.home", return_value=other_home):
            result = resolve_project_id(project, project_config={}, global_config={})

        # Full path slug — contains the tmp_path components
        assert "myapp" in result
        assert result != "myapp"  # not just the basename

    # ── Collision regression tests ────────────────────────────────────────────

    def test_collision_scenario_multiple_workspaces(self, tmp_path: Path) -> None:
        """Classic collision: ~/work/api and ~/side/api must get different IDs."""
        work_api = tmp_path / "work" / "api"
        side_api = tmp_path / "side" / "api"
        work_api.mkdir(parents=True)
        side_api.mkdir(parents=True)

        with mock.patch("nagori.utils.Path.home", return_value=tmp_path):
            id1 = resolve_project_id(work_api, project_config={}, global_config={})
            id2 = resolve_project_id(side_api, project_config={}, global_config={})

        assert id1 == "work-api"
        assert id2 == "side-api"
        assert id1 != id2
