"""Tests for velix_agent.utils.paths."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from velix_agent.utils.paths import (
    ensure_parent_exists,
    expand_path,
    get_config_dir,
    get_data_dir,
    get_default_history_file,
    get_history_dir,
    resolve_safe_path,
)


class TestPlatformDirs:
    """Test that platformdirs-based helpers return sensible paths."""

    def test_config_dir_is_absolute(self) -> None:
        assert get_config_dir().is_absolute()

    def test_data_dir_is_absolute(self) -> None:
        assert get_data_dir().is_absolute()

    def test_history_dir_is_under_data_dir(self) -> None:
        history_dir = get_history_dir()
        data_dir = get_data_dir()
        assert str(history_dir).startswith(str(data_dir))

    def test_default_history_file_name(self) -> None:
        assert get_default_history_file().name == "repl_history"

    def test_default_history_file_is_under_history_dir(self) -> None:
        history_file = get_default_history_file()
        history_dir = get_history_dir()
        assert history_file.parent == history_dir

    def test_config_dir_contains_app_name(self) -> None:
        config_dir = get_config_dir()
        assert "velix-agent" in str(config_dir)


class TestExpandPath:
    """Test tilde expansion and resolution."""

    def test_expand_tilde(self) -> None:
        result = expand_path("~/something")
        assert "~" not in str(result)
        assert result.is_absolute()

    def test_expand_absolute_path(self) -> None:
        result = expand_path("/tmp/test")
        assert result == Path("/tmp/test").resolve()

    def test_expand_returns_path(self) -> None:
        result = expand_path("relative/path")
        assert isinstance(result, Path)
        assert result.is_absolute()


class TestEnsureParentExists:
    """Test safe parent-directory creation."""

    def test_creates_parent_directory(self, tmp_path: Path) -> None:
        target = tmp_path / "a" / "b" / "c" / "file.txt"
        result = ensure_parent_exists(target)
        assert result == target
        assert target.parent.exists()

    def test_idempotent_when_parent_exists(self, tmp_path: Path) -> None:
        target = tmp_path / "file.txt"
        ensure_parent_exists(target)
        ensure_parent_exists(target)  # Should not raise.
        assert target.parent.exists()

    def test_returns_original_path(self, tmp_path: Path) -> None:
        target = tmp_path / "sub" / "file.txt"
        result = ensure_parent_exists(target)
        assert result is target


class TestResolveSafePath:
    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        ws = tmp_path / "workspace"
        ws.mkdir()
        return ws

    def test_normal_file_inside_workspace(self, workspace: Path) -> None:
        (workspace / "file.txt").write_text("test")
        result = resolve_safe_path(workspace, "file.txt")
        assert result == workspace / "file.txt"

    def test_nested_path_inside_workspace(self, workspace: Path) -> None:
        nested = workspace / "nested" / "dir"
        nested.mkdir(parents=True)
        (nested / "file.txt").write_text("test")
        result = resolve_safe_path(workspace, "nested/dir/file.txt")
        assert result == nested / "file.txt"

    def test_parent_traversal_rejected(self, workspace: Path) -> None:
        with pytest.raises(PermissionError, match="outside the allowed workspace"):
            resolve_safe_path(workspace, "../outside.txt")

    def test_double_parent_traversal_rejected(self, workspace: Path) -> None:
        with pytest.raises(PermissionError, match="outside the allowed workspace"):
            resolve_safe_path(workspace, "../../outside.txt")

    def test_absolute_outside_path_rejected(self, workspace: Path, tmp_path: Path) -> None:
        outside = tmp_path / "outside.txt"
        with pytest.raises(PermissionError, match="outside the allowed workspace"):
            resolve_safe_path(workspace, str(outside))

    def test_existing_symlink_pointing_outside_workspace_rejected(
        self, workspace: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside.txt"
        outside.write_text("secret")
        symlink = workspace / "symlink.txt"
        os.symlink(str(outside), str(symlink))

        with pytest.raises(PermissionError, match="outside the allowed workspace"):
            resolve_safe_path(workspace, "symlink.txt")

    def test_symlink_pointing_inside_workspace_allowed(self, workspace: Path) -> None:
        inside = workspace / "inside.txt"
        inside.write_text("hello")
        symlink = workspace / "symlink.txt"
        os.symlink(str(inside), str(symlink))

        result = resolve_safe_path(workspace, "symlink.txt")
        assert result == inside.resolve()

    def test_symlink_loop_fails_closed(self, workspace: Path) -> None:
        loop_a = workspace / "loop_a"
        loop_b = workspace / "loop_b"
        try:
            loop_a.symlink_to(loop_b)
            loop_b.symlink_to(loop_a)
        except (OSError, NotImplementedError):
            pytest.skip("Symlinks not supported on this filesystem")

        with pytest.raises(PermissionError, match="Access denied: cannot resolve target path"):
            resolve_safe_path(workspace, "loop_a")

    def test_nonexistent_file_inside_workspace_allowed(self, workspace: Path) -> None:
        result = resolve_safe_path(workspace, "new_file.txt", is_write=True)
        assert result == workspace / "new_file.txt"

    def test_nonexistent_path_parent_outside_workspace_rejected(self, workspace: Path) -> None:
        with pytest.raises(PermissionError, match="outside the allowed workspace"):
            resolve_safe_path(workspace, "../nonexistent_dir/new_file.txt", is_write=True)

    def test_git_write_attempt_rejected(self, workspace: Path) -> None:
        git_dir = workspace / ".git"
        git_dir.mkdir()
        with pytest.raises(PermissionError, match=r"Cannot access protected \.git paths"):
            resolve_safe_path(workspace, ".git/config", is_write=True)

    def test_git_read_attempt_rejected(self, workspace: Path) -> None:
        git_dir = workspace / ".git"
        git_dir.mkdir()
        with pytest.raises(PermissionError, match=r"Cannot access protected \.git paths"):
            resolve_safe_path(workspace, ".git/config")


    def test_null_byte_injection_rejected(self, workspace: Path) -> None:
        with pytest.raises(PermissionError, match="null bytes"):
            resolve_safe_path(workspace, "file\x00.txt")

    def test_null_byte_in_directory_rejected(self, workspace: Path) -> None:
        with pytest.raises(PermissionError, match="null bytes"):
            resolve_safe_path(workspace, "sub\x00dir/file.txt")

    def test_sensitive_kube_rejected(self, workspace: Path) -> None:
        """Verify .kube is blocked (was missing from original list)."""
        home = Path.home()
        with pytest.raises(PermissionError, match="sensitive location"):
            resolve_safe_path(home, ".kube/config")

    def test_sensitive_gnupg_rejected(self, workspace: Path) -> None:
        """Verify .gnupg is blocked (was missing from original list)."""
        home = Path.home()
        with pytest.raises(PermissionError, match="sensitive location"):
            resolve_safe_path(home, ".gnupg/pubring.kbx")

    def test_sensitive_docker_rejected(self, workspace: Path) -> None:
        """Verify .docker is blocked (was missing from original list)."""
        home = Path.home()
        with pytest.raises(PermissionError, match="sensitive location"):
            resolve_safe_path(home, ".docker/config.json")

    def test_sensitive_azure_rejected(self, workspace: Path) -> None:
        """Verify .azure is blocked (was missing from original list)."""
        home = Path.home()
        with pytest.raises(PermissionError, match="sensitive location"):
            resolve_safe_path(home, ".azure/accessTokens.json")

    def test_sensitive_password_store_rejected(
        self, workspace: Path
    ) -> None:
        """Verify .password-store is blocked."""
        home = Path.home()
        with pytest.raises(PermissionError, match="sensitive location"):
            resolve_safe_path(home, ".password-store/site.gpg")

    def test_nested_git_rejected(self, workspace: Path) -> None:
        """Verify nested .git within subdirectories is blocked."""
        sub = workspace / "sub"
        sub.mkdir()
        git_sub = sub / ".git"
        git_sub.mkdir()
        with pytest.raises(
            PermissionError,
            match=r"Cannot access protected \.git paths",
        ):
            resolve_safe_path(workspace, "sub/.git/HEAD")
