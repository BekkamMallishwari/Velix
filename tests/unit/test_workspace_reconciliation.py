"""
Unit tests for shadow workspace reconciliation: diffing, transactional apply,
conflict detection, rollback, and lifecycle management.
"""

from __future__ import annotations

import os
import typing
from pathlib import Path
from unittest.mock import patch

import pytest

from velix_agent.workspace.models import (
    ApplyFailedError,
    ConflictError,
    FileChangeType,
)
from velix_agent.workspace.reconciliation import (
    apply_changes,
    diff_workspaces,
    snapshot_workspace,
)
from velix_agent.workspace.seeder import seed_shadow
from velix_agent.workspace.session import ShadowWorkspaceManager


def test_seeder_excludes_venv_node_modules_and_env(tmp_path: Path) -> None:
    """Verify seeder excludes .git, .venv, node_modules, caches, and .env files."""
    host = tmp_path / "host"
    host.mkdir()

    # Project files
    (host / "src").mkdir()
    (host / "src" / "app.py").write_text("print('app')")
    (host / "README.md").write_text("# Readme")

    # Excluded directories
    (host / ".git").mkdir()
    (host / ".git" / "config").write_text("git config")
    (host / ".venv").mkdir()
    (host / ".venv" / "bin").mkdir()
    (host / ".venv" / "bin" / "python").write_text("fake python")
    (host / "node_modules").mkdir()
    (host / "node_modules" / "package").mkdir()
    (host / "node_modules" / "package" / "index.js").write_text("fake js")
    (host / "__pycache__").mkdir()
    (host / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"bytecode")
    (host / ".ssh").mkdir()
    (host / ".ssh" / "id_rsa").write_text("secret key")

    # Excluded files
    (host / ".env").write_text("SECRET=123")
    (host / ".env.local").write_text("LOCAL=456")

    res = seed_shadow(host)
    shadow = res.shadow_root

    try:
        # Kept
        assert (shadow / "src" / "app.py").exists()
        assert (shadow / "README.md").exists()

        # Excluded
        assert not (shadow / ".git").exists()
        assert not (shadow / ".venv").exists()
        assert not (shadow / "node_modules").exists()
        assert not (shadow / "__pycache__").exists()
        assert not (shadow / ".ssh").exists()
        assert not (shadow / ".env").exists()
        assert not (shadow / ".env.local").exists()
    finally:
        from velix_agent.workspace.seeder import reliable_rmtree

        reliable_rmtree(shadow)


def test_seeder_excludes_nested_config_pem_key_and_credentials(tmp_path: Path) -> None:
    """Verify seeder excludes nested .config, .env variants, .pem, .key, and credentials."""
    host = tmp_path / "host"
    host.mkdir()

    # Legitimate project files
    (host / "pyproject.toml").write_text("[project]\nname = 'test'\n")
    (host / "config.py").write_text("DEBUG = True\n")
    (host / "src" / "config").mkdir(parents=True)
    (host / "src" / "config" / "settings.py").write_text("SETTINGS = {}\n")

    # Nested credential & config directories
    (host / ".config").mkdir()
    (host / ".config" / "gcloud").mkdir()
    (host / ".config" / "gcloud" / "credentials.db").write_text("cred")
    (host / "sub" / "folder" / ".config").mkdir(parents=True)
    (host / "sub" / "folder" / ".config" / "token.json").write_text("tok")
    (host / "certs").mkdir()
    (host / "certs" / "server.pem").write_text("pem data")
    (host / "certs" / "nested").mkdir()
    (host / "certs" / "nested" / "client.key").write_text("key data")
    (host / ".aws").mkdir()
    (host / ".aws" / "credentials").write_text("aws creds")
    (host / "nested" / ".kube").mkdir(parents=True)
    (host / "nested" / ".kube" / "config").write_text("kube config")
    (host / "deep" / "path" / ".ssh").mkdir(parents=True)
    (host / "deep" / "path" / ".ssh" / "id_rsa").write_text("ssh rsa key")
    (host / "sub" / "id_ed25519").write_text("ed25519 key")
    (host / "keys" / "id_ecdsa").parent.mkdir(parents=True, exist_ok=True)
    (host / "keys" / "id_ecdsa").write_text("ecdsa key")
    (host / "id_dsa").write_text("dsa key")
    (host / ".netrc").write_text("machine example.com password pass")
    (host / "nested" / ".gnupg").mkdir(parents=True)
    (host / "nested" / ".gnupg" / "secring.gpg").write_text("gpg data")
    (host / "nested" / ".gpg").mkdir(parents=True)
    (host / "nested" / ".gpg" / "key.gpg").write_text("gpg data")
    (host / "user" / ".azure").mkdir(parents=True)
    (host / "user" / ".azure" / "tokens.json").write_text("azure data")
    (host / "app" / ".docker").mkdir(parents=True)
    (host / "app" / ".docker" / "config.json").write_text("docker config")
    (host / "store" / ".password-store").mkdir(parents=True)
    (host / "store" / ".password-store" / "site.gpg").write_text("pass")
    (host / ".env.staging").write_text("STAGING=1")
    (host / "deploy").mkdir(parents=True, exist_ok=True)
    (host / "deploy" / ".env.production").write_text("PROD=1")

    res = seed_shadow(host)
    shadow = res.shadow_root

    try:
        # Kept
        assert (shadow / "pyproject.toml").exists()
        assert (shadow / "config.py").exists()
        assert (shadow / "src" / "config" / "settings.py").exists()

        # Excluded directories
        assert not (shadow / ".config").exists()
        assert not (shadow / "sub" / "folder" / ".config").exists()
        assert not (shadow / ".aws").exists()
        assert not (shadow / "nested" / ".kube").exists()
        assert not (shadow / "deep" / "path" / ".ssh").exists()
        assert not (shadow / "nested" / ".gnupg").exists()
        assert not (shadow / "nested" / ".gpg").exists()
        assert not (shadow / "user" / ".azure").exists()
        assert not (shadow / "app" / ".docker").exists()
        assert not (shadow / "store" / ".password-store").exists()

        # Excluded files
        assert not (shadow / "certs" / "server.pem").exists()
        assert not (shadow / "certs" / "nested" / "client.key").exists()
        assert not (shadow / ".env.staging").exists()
        assert not (shadow / "deploy" / ".env.production").exists()
        assert not (shadow / ".netrc").exists()
        assert not (shadow / "sub" / "id_ed25519").exists()
        assert not (shadow / "keys" / "id_ecdsa").exists()
        assert not (shadow / "id_dsa").exists()
    finally:
        from velix_agent.workspace.seeder import reliable_rmtree

        reliable_rmtree(shadow)


def test_diff_workspaces_added_modified_deleted(tmp_path: Path) -> None:
    """Verify diff engine detects added, modified, and deleted files with unified diffs."""
    host = tmp_path / "host"
    shadow = tmp_path / "shadow"
    host.mkdir()
    shadow.mkdir()

    # Common modified file
    (host / "mod.txt").write_text("line 1\nline 2\n")
    (shadow / "mod.txt").write_text("line 1\nline 2 modified\n")

    # Deleted file (in host, not in shadow)
    (host / "del.txt").write_text("to be deleted\n")

    # Added file (in shadow, not in host)
    (shadow / "add.txt").write_text("new file content\n")

    # Unmodified file
    (host / "same.txt").write_text("no change\n")
    (shadow / "same.txt").write_text("no change\n")

    diff = diff_workspaces(host, shadow)

    assert diff.has_changes()
    assert diff.added_count == 1
    assert diff.modified_count == 1
    assert diff.deleted_count == 1

    changes_by_path = {c.rel_path: c for c in diff.changes}

    assert "add.txt" in changes_by_path
    assert changes_by_path["add.txt"].change_type == FileChangeType.ADDED
    assert "+new file content" in changes_by_path["add.txt"].diff_text

    assert "del.txt" in changes_by_path
    assert changes_by_path["del.txt"].change_type == FileChangeType.DELETED
    assert "-to be deleted" in changes_by_path["del.txt"].diff_text

    assert "mod.txt" in changes_by_path
    assert changes_by_path["mod.txt"].change_type == FileChangeType.MODIFIED
    assert "+line 2 modified" in changes_by_path["mod.txt"].diff_text

    assert "same.txt" not in changes_by_path


def test_diff_workspaces_binary_file_detection(tmp_path: Path) -> None:
    """Verify binary files are detected and reported cleanly without utf-8 decode corruption."""
    host = tmp_path / "host"
    shadow = tmp_path / "shadow"
    host.mkdir()
    shadow.mkdir()

    # Binary modified
    (host / "data.bin").write_bytes(b"\x00\x01\x02\x03ORIGINAL")
    (shadow / "data.bin").write_bytes(b"\x00\x01\x02\x03MODIFIED")

    # Binary added
    (shadow / "new.bin").write_bytes(b"\x00\xFF\xFE\xFD")

    diff = diff_workspaces(host, shadow)
    changes_by_path = {c.rel_path: c for c in diff.changes}

    assert changes_by_path["data.bin"].is_binary
    assert "Binary files a/data.bin and b/data.bin differ" in changes_by_path["data.bin"].diff_text

    assert changes_by_path["new.bin"].is_binary
    assert "Binary file added: new.bin" in changes_by_path["new.bin"].diff_text


def test_diff_workspaces_large_file_bounding(tmp_path: Path) -> None:
    """Verify large files produce size warnings rather than blowing up memory."""
    host = tmp_path / "host"
    shadow = tmp_path / "shadow"
    host.mkdir()
    shadow.mkdir()

    (host / "huge.txt").write_text("A" * 100)
    (shadow / "huge.txt").write_text("B" * 100)

    # Use a small limit of 50 bytes for test
    diff = diff_workspaces(host, shadow, max_diff_file_size=50)
    change = diff.changes[0]
    assert "exceeds diff size limit" in change.diff_text


def test_apply_changes_success(tmp_path: Path) -> None:
    """Verify transactional apply successfully transfers additions, modifications, and deletions."""
    host = tmp_path / "host"
    shadow = tmp_path / "shadow"
    host.mkdir()
    shadow.mkdir()

    (host / "keep.txt").write_text("keep original")
    (host / "mod.txt").write_text("v1")
    (host / "remove.txt").write_text("remove me")

    (shadow / "keep.txt").write_text("keep original")
    (shadow / "mod.txt").write_text("v2")
    (shadow / "nested" / "new.txt").parent.mkdir(parents=True)
    (shadow / "nested" / "new.txt").write_text("nested new file")

    baseline = snapshot_workspace(host)

    result = apply_changes(host, shadow, baseline_snapshot=baseline)

    assert result.success is True
    assert "mod.txt" in result.applied_files
    assert "nested/new.txt" in result.applied_files
    assert "remove.txt" in result.applied_files

    # Assert host workspace updated
    assert (host / "mod.txt").read_text() == "v2"
    assert (host / "nested" / "new.txt").read_text() == "nested new file"
    assert not (host / "remove.txt").exists()
    assert (host / "keep.txt").read_text() == "keep original"


def test_apply_changes_detects_concurrent_modification(tmp_path: Path) -> None:
    """Verify apply aborts if a host file was modified concurrently after snapshot."""
    host = tmp_path / "host"
    shadow = tmp_path / "shadow"
    host.mkdir()
    shadow.mkdir()

    (host / "file.txt").write_text("baseline content")
    (shadow / "file.txt").write_text("shadow content")

    baseline = snapshot_workspace(host)

    # Concurrent external edit on host
    (host / "file.txt").write_text("external concurrent edit")

    with pytest.raises(ConflictError, match="modified externally"):
        apply_changes(host, shadow, baseline_snapshot=baseline)

    # Verify host file remained the concurrent edit (not overwritten)
    assert (host / "file.txt").read_text() == "external concurrent edit"


def test_apply_changes_rollback_on_failure(tmp_path: Path) -> None:
    """Verify that if an error occurs mid-apply, all changes are cleanly rolled back."""
    host = tmp_path / "host"
    shadow = tmp_path / "shadow"
    host.mkdir()
    shadow.mkdir()

    (host / "a.txt").write_text("a original")
    (host / "b.txt").write_text("b original")

    (shadow / "a.txt").write_text("a modified")
    (shadow / "b.txt").write_text("b modified")
    (shadow / "c_new.txt").write_text("c brand new")

    baseline = snapshot_workspace(host)

    # Mock shutil.copy2 to fail specifically when applying b.txt (writing .velix_tmp_b.txt)
    orig_copy2 = __import__("shutil").copy2

    def mock_copy2(src, dst, *args, **kwargs):
        if ".velix_tmp_b.txt" in str(dst):
            raise OSError("Simulated disk error writing b.txt")
        return orig_copy2(src, dst, *args, **kwargs)

    with (
        patch("shutil.copy2", side_effect=mock_copy2),
        pytest.raises(ApplyFailedError, match="All changes were rolled back"),
    ):
        apply_changes(host, shadow, baseline_snapshot=baseline)

    # Verify pristine original state in host!
    assert (host / "a.txt").read_text() == "a original"
    assert (host / "b.txt").read_text() == "b original"
    assert not (host / "c_new.txt").exists()


def test_apply_changes_rollback_restores_all_backed_up_files_on_unlink_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify rollback restores all backed-up files when failure occurs during unlink/replace."""
    host = tmp_path / "host"
    shadow = tmp_path / "shadow"
    host.mkdir()
    shadow.mkdir()

    (host / "f1.txt").write_text("f1 original")
    (host / "f2.txt").write_text("f2 original")
    (host / "del.txt").write_text("del original")

    (shadow / "f1.txt").write_text("f1 modified")
    (shadow / "f2.txt").write_text("f2 modified")
    # del.txt absent in shadow, so will be deleted

    orig_unlink = Path.unlink

    def mock_unlink(self: Path, *args: typing.Any, **kwargs: typing.Any) -> None:
        if self.name == "del.txt":
            raise OSError("Simulated permission error on unlink")
        orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", mock_unlink)

    with pytest.raises(ApplyFailedError, match="All changes were rolled back"):
        apply_changes(host, shadow)

    monkeypatch.undo()

    # Verify all files in host remain at original contents
    assert (host / "f1.txt").read_text() == "f1 original"
    assert (host / "f2.txt").read_text() == "f2 original"
    assert (host / "del.txt").read_text() == "del original"


def test_apply_changes_blocks_symlink_escape(tmp_path: Path) -> None:
    """Verify apply refuses to copy an escaping symlink from shadow into host."""
    host = tmp_path / "host"
    shadow = tmp_path / "shadow"
    host.mkdir()
    shadow.mkdir()

    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET")

    # Create an escaping symlink in shadow
    os.symlink(secret, shadow / "leak_link")

    with pytest.raises(PermissionError, match="Cannot apply unsafe symlink"):
        apply_changes(host, shadow)

    assert not (host / "leak_link").exists()


def test_apply_changes_blocks_git_symlink(tmp_path: Path) -> None:
    """Verify apply refuses to copy a symlink targeting .git metadata."""
    host = tmp_path / "host"
    shadow = tmp_path / "shadow"
    host.mkdir()
    shadow.mkdir()

    os.symlink(".git/config", shadow / "git_link")

    with pytest.raises(PermissionError, match="Cannot apply unsafe symlink"):
        apply_changes(host, shadow)


def test_shadow_manager_lifecycle(tmp_path: Path) -> None:
    """Verify ShadowWorkspaceManager lifecycle: create, diff, apply, discard."""
    host = tmp_path / "host"
    host.mkdir()
    (host / "main.py").write_text("print('hello')")

    mgr = ShadowWorkspaceManager(host)
    assert not mgr.is_active()

    shadow_root = mgr.create_shadow()
    assert mgr.is_active()
    assert shadow_root.exists()
    assert (shadow_root / "main.py").read_text() == "print('hello')"

    # Modify in shadow
    (shadow_root / "main.py").write_text("print('hello world')")
    (shadow_root / "test.py").write_text("assert True")

    # Check diff
    diff = mgr.get_diff()
    assert diff.has_changes()
    assert diff.modified_count == 1
    assert diff.added_count == 1

    # Require confirmation to apply
    with pytest.raises(ValueError, match="Confirmation required"):
        mgr.apply(confirm=False)

    # Apply with confirmation
    res = mgr.apply(confirm=True)
    assert res.success is True
    assert (host / "main.py").read_text() == "print('hello world')"
    assert (host / "test.py").read_text() == "assert True"

    # Discard cleans up
    assert mgr.discard() is True
    assert not mgr.is_active()
    assert not shadow_root.exists()
    # Host remains intact
    assert (host / "main.py").exists()


def test_shadow_discard_retains_metadata_on_rmtree_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify discard does not clear stored path or metadata if reliable_rmtree fails."""
    host = tmp_path / "host"
    host.mkdir()
    (host / "app.py").write_text("code")

    mgr = ShadowWorkspaceManager(host)
    shadow = mgr.create_shadow()
    assert mgr.is_active()
    assert mgr.shadow_root is not None
    assert mgr.seed_result is not None
    assert mgr.baseline_snapshot

    # Simulate rmtree failure
    monkeypatch.setattr("velix_agent.workspace.session.reliable_rmtree", lambda p: False)

    success = mgr.discard()
    assert success is False
    # Stored path and metadata must NOT be cleared when removal fails
    assert mgr.shadow_root == shadow
    assert mgr.seed_result is not None
    assert bool(mgr.baseline_snapshot) is True

    # Now restore real rmtree and discard cleanly
    monkeypatch.undo()
    assert mgr.discard() is True
    assert mgr.shadow_root is None
    assert mgr.seed_result is None
    assert not mgr.baseline_snapshot


def test_shadow_create_aborts_if_existing_shadow_cannot_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify create_shadow aborts if an active existing shadow cannot be removed."""
    host = tmp_path / "host"
    host.mkdir()
    (host / "app.py").write_text("code")

    mgr = ShadowWorkspaceManager(host)
    shadow1 = mgr.create_shadow()
    assert mgr.is_active()

    # Simulate discard/rmtree failure on the existing shadow
    monkeypatch.setattr("velix_agent.workspace.session.reliable_rmtree", lambda p: False)

    with pytest.raises(RuntimeError, match="failed to remove existing shadow"):
        mgr.create_shadow()

    # Ensure existing shadow reference was not lost
    assert mgr.shadow_root == shadow1

    # Restore real rmtree and clean up
    monkeypatch.undo()
    assert mgr.discard() is True


def test_apply_changes_blocks_path_traversal(tmp_path: Path) -> None:
    """Verify apply refuses to apply changes containing path traversal (..) components."""
    from velix_agent.workspace.models import FileDiff

    host = tmp_path / "host"
    shadow = tmp_path / "shadow"
    host.mkdir()
    shadow.mkdir()

    # Artificially construct a malicious WorkspaceDiff
    evil_diff = [
        FileDiff(
            rel_path="../escaped.txt",
            change_type=FileChangeType.ADDED,
        )
    ]

    with (
        patch(
            "velix_agent.workspace.reconciliation.diff_workspaces",
            return_value=__import__(
                "velix_agent.workspace.models", fromlist=["WorkspaceDiff"]
            ).WorkspaceDiff(changes=evil_diff),
        ),
        pytest.raises(PermissionError, match="outside the allowed workspace"),
    ):
        apply_changes(host, shadow)


def test_apply_changes_blocks_git_directory_injection(tmp_path: Path) -> None:
    """Verify apply refuses to apply changes targeting .git directory."""
    from velix_agent.workspace.models import FileDiff

    host = tmp_path / "host"
    shadow = tmp_path / "shadow"
    host.mkdir()
    shadow.mkdir()

    git_diff = [
        FileDiff(
            rel_path=".git/hooks/pre-commit",
            change_type=FileChangeType.ADDED,
        )
    ]

    with (
        patch(
            "velix_agent.workspace.reconciliation.diff_workspaces",
            return_value=__import__(
                "velix_agent.workspace.models", fromlist=["WorkspaceDiff"]
            ).WorkspaceDiff(changes=git_diff),
        ),
        pytest.raises(PermissionError, match=r"\.git"),
    ):
        apply_changes(host, shadow)


def test_seeding_fails_closed_when_platform_unsupported(tmp_path: Path) -> None:
    """Verify seeding refuses to run and fails closed when secure capabilities are missing."""
    host = tmp_path / "host"
    host.mkdir()
    (host / "app.py").write_text("print('ok')")

    with (
        patch(
            "velix_agent.workspace.seeder.check_platform_support",
            return_value=(False, "Unsupported platform missing O_NOFOLLOW / dir_fd"),
        ),
        pytest.raises(OSError, match="Platform cannot safely execute shadow seeding"),
    ):
        seed_shadow(host)
