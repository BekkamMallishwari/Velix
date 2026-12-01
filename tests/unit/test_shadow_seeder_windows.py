"""Adversarial and security tests for Windows shadow seeder implementation."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from velix_agent.workspace.models import SeedErrorKind, SeedResult
from velix_agent.workspace.seeder import (
    FILE_ATTRIBUTE_REPARSE_POINT,
    _seed_inner,
    check_platform_support,
    classify_symlink,
    safe_open_regular,
    safe_open_regular_windows,
    seed_shadow,
    validate_windows_relative_path,
)

# ---------------------------------------------------------------------------
# Adversarial Path Validation Tests (Upfront Pre-Filesystem Checks)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_path",
    [
        # Examples explicitly mandated in prompt:
        r"..\outside.txt",
        r"C:\outside.txt",
        "C:/outside.txt",
        r"\\server\share\file.txt",
        "//server/share/file.txt",
        r"\\?\C:\outside.txt",
        "//?/C:/outside.txt",
        r"\\.\COM1",
        r"\??\C:\outside.txt",
        "file.txt:alternate_stream",
        "file.txt:stream:$DATA",
        # Rooted paths
        r"\outside.txt",
        "/outside.txt",
        r"\Windows\System32\cmd.exe",
        # Drive-relative paths
        "C:outside.txt",
        "d:notes.txt",
        # Traversal paths
        r"foo\..\bar.txt",
        "foo/../bar.txt",
        r"..\..\etc\passwd",
        r".\file.txt",
        "foo/./bar.txt",
        # Ambiguous and consecutive separators
        "foo//bar.txt",
        r"foo\\bar.txt",
        r"foo\/bar.txt",
        r"foo/\bar.txt",
        "foo///bar.txt",
        # Trailing / leading slashes
        "folder/",
        r"folder\\",
        # Trailing dots and spaces (Win32 API namespace aliasing)
        "file.txt.",
        "file.txt ",
        "file.txt..",
        "file.txt. ",
        r"folder. \file.txt",
        r"folder \file.txt",
        # Leading spaces in components
        r" folder\file.txt",
        " file.txt",
        # Reserved DOS device names (bare and with extensions)
        "CON",
        "con",
        "PRN",
        "prn",
        "AUX",
        "aux",
        "NUL",
        "nul",
        "COM1",
        "com1",
        "COM9",
        "LPT1",
        "lpt1",
        "LPT9",
        "CON.txt",
        "aux.json",
        "nul.tar.gz",
        "COM1.dat",
        r"sub\CON\file.txt",
        r"sub\nul.txt",
        # Invalid Windows component characters
        'file<name>.txt',
        'file>name.txt',
        'file"name.txt',
        "file|name.txt",
        "file?name.txt",
        "file*name.txt",
        "file\x01name.txt",
        "file\x1fname.txt",
    ],
)
def test_validate_windows_relative_path_rejects_adversarial_paths(bad_path: str) -> None:
    """Every adversarial, absolute, rooted, UNC, device, or invalid path must be rejected."""
    with pytest.raises(ValueError):
        validate_windows_relative_path(bad_path)


@pytest.mark.parametrize(
    ("valid_path", "expected_parts"),
    [
        ("file.txt", ("file.txt",)),
        ("dir/file.txt", ("dir", "file.txt")),
        (r"dir\file.txt", ("dir", "file.txt")),
        (r"a\b\c\document.pdf", ("a", "b", "c", "document.pdf")),
        ("a/b/c/document.pdf", ("a", "b", "c", "document.pdf")),
        ("file-name_v1.0.txt", ("file-name_v1.0.txt",)),
    ],
)
def test_validate_windows_relative_path_accepts_valid_paths(
    valid_path: str, expected_parts: tuple[str, ...]
) -> None:
    """Valid relative Windows paths must be correctly parsed into component tuples."""
    assert validate_windows_relative_path(valid_path) == expected_parts


# ---------------------------------------------------------------------------
# safe_open_regular_windows Pre-Open Reparse-Point & Traversal Rejection Tests
# ---------------------------------------------------------------------------


def test_safe_open_windows_rejects_adversarial_inputs_before_fs_access(tmp_path: Path) -> None:
    """safe_open_regular_windows must reject invalid paths before touching the filesystem."""
    for bad in [
        r"..\outside.txt",
        r"C:\outside.txt",
        "C:/outside.txt",
        r"\\server\share\file.txt",
        r"\\?\C:\outside.txt",
        "file.txt:alternate_stream",
        "CON",
        "file.txt.",
        "foo//bar.txt",
    ]:
        with pytest.raises(ValueError):
            safe_open_regular_windows(tmp_path, bad)


def test_safe_open_windows_rejects_symlink_component(tmp_path: Path) -> None:
    """Intermediate directory symlink must be rejected during pre-open traversal."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"sensitive data")

    symlink_dir = ws / "sym_dir"
    try:
        symlink_dir.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks not supported in this environment")

    with pytest.raises(OSError, match=r"reparse point / symlink"):
        safe_open_regular_windows(ws, "sym_dir/secret.txt")


def test_safe_open_windows_rejects_reparse_point_attribute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Directories with FILE_ATTRIBUTE_REPARSE_POINT (junction/mount) must be rejected."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    sub = ws / "sub"
    sub.mkdir()
    target_file = sub / "file.txt"
    target_file.write_bytes(b"content")

    real_lstat = os.lstat

    def mock_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        st = real_lstat(path, *args, **kwargs)
        if str(path).endswith("sub"):
            # Simulate a junction/mount point with reparse attribute
            mock_st = MagicMock(spec=st)
            for attr in dir(st):
                if not attr.startswith("__"):
                    setattr(mock_st, attr, getattr(st, attr))
            mock_st.st_file_attributes = FILE_ATTRIBUTE_REPARSE_POINT
            mock_st.st_mode = st.st_mode
            return mock_st
        return st

    monkeypatch.setattr(os, "lstat", mock_lstat)
    monkeypatch.setattr(Path, "lstat", mock_lstat)

    with pytest.raises(OSError, match=r"reparse point / symlink"):
        safe_open_regular_windows(ws, "sub/file.txt")


# ---------------------------------------------------------------------------
# TOCTOU Race Condition & Handle Canonical Path Verification Tests
# ---------------------------------------------------------------------------


def test_safe_open_windows_toctou_handle_target_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    If a directory or file is swapped during a TOCTOU race (simulated via pre_open_hook),
    GetFinalPathNameByHandleW canonical path verification must detect and reject the escape.
    """
    ws = tmp_path / "workspace"
    ws.mkdir()
    sub = ws / "sub"
    sub.mkdir()
    target_file = sub / "file.txt"
    target_file.write_bytes(b"normal content")

    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "file.txt"
    outside_file.write_bytes(b"stolen content")

    def race_hook(rel_path: str) -> None:
        # Simulate an attacker swapping the directory at hook time
        pass

    # Mock handle retrieval and final path query to return an outside canonical path
    mock_msvcrt = MagicMock()
    mock_msvcrt.get_osfhandle.return_value = 1234
    monkeypatch.setitem(sys.modules, "msvcrt", mock_msvcrt)

    monkeypatch.setattr(
        "velix_agent.workspace.seeder._get_final_path_windows",
        lambda handle: str(outside_file.resolve()),
    )

    with pytest.raises(OSError, match=r"(resolves outside workspace root|does not match expected)"):
        safe_open_regular_windows(ws, "sub/file.txt", pre_open_hook=race_hook)


def test_safe_open_windows_toctou_directory_inode_swap_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    If an intermediate directory is replaced with another directory during pre_open_hook,
    post-open TOCTOU re-check must detect the inode/identity change and abort.
    """
    ws = tmp_path / "workspace"
    ws.mkdir()
    sub = ws / "sub"
    sub.mkdir()
    target_file = sub / "file.txt"
    target_file.write_bytes(b"content")

    def swap_hook(rel_path: str) -> None:
        # Rename sub to sub_old so its inode cannot be reused, then create a fresh sub
        sub.rename(ws / "sub_old")
        new_sub = ws / "sub"
        new_sub.mkdir()
        new_target = new_sub / "file.txt"
        new_target.write_bytes(b"swapped content")

    mock_msvcrt = MagicMock()
    mock_msvcrt.get_osfhandle.return_value = 1234
    monkeypatch.setitem(sys.modules, "msvcrt", mock_msvcrt)

    monkeypatch.setattr(
        "velix_agent.workspace.seeder._get_final_path_windows",
        lambda handle: str((ws / "sub" / "file.txt").resolve()),
    )

    with pytest.raises(OSError, match=r"TOCTOU"):
        safe_open_regular_windows(ws, "sub/file.txt", pre_open_hook=swap_hook)


def test_safe_open_windows_toctou_leaf_file_identity_swap_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    If the leaf file is replaced with another file during pre_open_hook,
    post-open fstat vs pre-open snapshot check must detect the identity change.
    """
    ws = tmp_path / "workspace"
    ws.mkdir()
    sub = ws / "sub"
    sub.mkdir()
    target_file = sub / "file.txt"
    target_file.write_bytes(b"original content")

    def swap_leaf_hook(rel_path: str) -> None:
        # Rename original file so its inode cannot be reused, then create a new file
        target_file.rename(sub / "file_old.txt")
        new_target = sub / "file.txt"
        new_target.write_bytes(b"swapped content")

    mock_msvcrt = MagicMock()
    mock_msvcrt.get_osfhandle.return_value = 1234
    monkeypatch.setitem(sys.modules, "msvcrt", mock_msvcrt)

    monkeypatch.setattr(
        "velix_agent.workspace.seeder._get_final_path_windows",
        lambda handle: str((ws / "sub" / "file.txt").resolve()),
    )

    with pytest.raises(OSError, match=r"TOCTOU"):
        safe_open_regular_windows(ws, "sub/file.txt", pre_open_hook=swap_leaf_hook)


# ---------------------------------------------------------------------------
# Fail-Closed Tests (Guarantees Missing or Unsupported)
# ---------------------------------------------------------------------------


def test_check_platform_support_windows_fails_closed_when_kernel32_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If GetFinalPathNameByHandleW is missing on Windows, check_platform_support fails closed."""
    monkeypatch.setattr(sys, "platform", "win32")
    mock_msvcrt = MagicMock()
    mock_msvcrt.get_osfhandle = MagicMock()
    monkeypatch.setitem(sys.modules, "msvcrt", mock_msvcrt)

    mock_ctypes = MagicMock()
    mock_ctypes.windll.kernel32 = MagicMock(spec=[])  # No GetFinalPathNameByHandleW
    monkeypatch.setitem(sys.modules, "ctypes", mock_ctypes)

    supported, reason = check_platform_support()
    assert not supported
    assert "missing GetFinalPathNameByHandleW" in reason


def test_check_platform_support_windows_fails_closed_when_msvcrt_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Windows, if msvcrt.get_osfhandle is missing, check_platform_support must fail closed."""
    monkeypatch.setattr(sys, "platform", "win32")
    mock_msvcrt = MagicMock(spec=[])  # No get_osfhandle
    monkeypatch.setitem(sys.modules, "msvcrt", mock_msvcrt)

    supported, reason = check_platform_support()
    assert not supported
    assert "missing msvcrt.get_osfhandle" in reason


def test_safe_open_windows_fails_closed_when_msvcrt_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """safe_open_regular_windows must raise OSError if msvcrt.get_osfhandle is unavailable."""
    ws = tmp_path / "ws"
    ws.mkdir()
    f = ws / "file.txt"
    f.write_bytes(b"hello")

    mock_msvcrt = MagicMock(spec=[])  # Missing get_osfhandle
    monkeypatch.setitem(sys.modules, "msvcrt", mock_msvcrt)

    with pytest.raises(OSError, match=r"msvcrt\.get_osfhandle is unavailable"):
        safe_open_regular_windows(ws, "file.txt")


# ---------------------------------------------------------------------------
# classify_symlink Windows Path Escapes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "unsafe_target",
    [
        r"C:\outside\secret.txt",
        "C:/outside/secret.txt",
        r"\\server\share\file.txt",
        r"\Windows\System32\cmd.exe",
        "file.txt:stream",
        r"..\..\outside.txt",
    ],
)
def test_classify_symlink_rejects_windows_escapes(
    unsafe_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """classify_symlink must mark Windows absolute, drive, UNC, or colon targets as unsafe."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    link = ws / "bad_link"
    monkeypatch.setattr(os, "readlink", lambda path: unsafe_target)

    is_safe, _target_str, _is_git = classify_symlink(link, ws)
    assert not is_safe


# ---------------------------------------------------------------------------
# Positive Execution (Valid Regular File in Workspace)
# ---------------------------------------------------------------------------


def test_safe_open_windows_successful_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid, non-symlink regular file within workspace root must be opened and readable."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    sub = ws / "nested" / "dir"
    sub.mkdir(parents=True)
    target = sub / "valid.txt"
    target.write_bytes(b"hello from safe windows open")

    # Mock msvcrt and final path query to return the genuine resolved target
    mock_msvcrt = MagicMock()
    mock_msvcrt.get_osfhandle.return_value = 999
    monkeypatch.setitem(sys.modules, "msvcrt", mock_msvcrt)

    monkeypatch.setattr(
        "velix_agent.workspace.seeder._get_final_path_windows",
        lambda handle: str(target.resolve()),
    )

    file_obj, st = safe_open_regular_windows(ws, "nested/dir/valid.txt")
    with file_obj:
        content = file_obj.read()
    assert content == b"hello from safe windows open"
    assert stat.S_ISREG(st.st_mode)


# ---------------------------------------------------------------------------
# Hardlink Escape Protection Tests
# ---------------------------------------------------------------------------


def test_safe_open_windows_rejects_hardlink_escape(tmp_path: Path) -> None:
    """Hardlinked files (st_nlink > 1) must be rejected to prevent NTFS hardlink escapes."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_file.write_bytes(b"outside secret")

    hardlink = ws / "hardlink.txt"
    try:
        os.link(outside_file, hardlink)
    except (OSError, NotImplementedError):
        pytest.skip("Hardlinks not supported in this environment")

    with pytest.raises(OSError, match=r"Hardlinked file rejected"):
        safe_open_regular_windows(ws, "hardlink.txt")


def test_safe_open_regular_rejects_hardlink_escape(tmp_path: Path) -> None:
    """safe_open_regular must reject hardlinked files (st_nlink > 1) on POSIX and Windows."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_file.write_bytes(b"outside secret")

    hardlink = ws / "hardlink.txt"
    try:
        os.link(outside_file, hardlink)
    except (OSError, NotImplementedError):
        pytest.skip("Hardlinks not supported in this environment")

    with pytest.raises(OSError, match=r"Hardlinked file rejected"):
        safe_open_regular(ws, "hardlink.txt")


# ---------------------------------------------------------------------------
# NTFS Junction, Reparse Point & Relative Path Validation in _seed_inner
# ---------------------------------------------------------------------------


def test_seed_inner_rejects_windows_junction_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_seed_inner must detect junctions / reparse-point directories and never traverse them."""
    ws = (tmp_path / "workspace").resolve()
    ws.mkdir()
    (ws / "normal.txt").write_bytes(b"safe")
    junc_dir = ws / "junc_dir"
    junc_dir.mkdir()
    (junc_dir / "secret.txt").write_bytes(b"should not be copied")

    shadow = tmp_path / "shadow"
    shadow.mkdir()

    monkeypatch.setattr(
        os.path,
        "isjunction",
        lambda p: Path(p).name == "junc_dir",
        raising=False,
    )

    result = SeedResult(shadow_root=shadow)
    _seed_inner(ws, shadow, result, max_files=100, max_bytes=1024 * 1024)

    assert (shadow / "normal.txt").exists()
    assert not (shadow / "junc_dir").exists()
    assert not (shadow / "junc_dir" / "secret.txt").exists()
    assert any(
        e.rel_path == "junc_dir" and e.kind == SeedErrorKind.SYMLINK_ESCAPING
        for e in result.errors
    )


def test_seed_inner_junction_fails_closed_on_lstat_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If lstat fails on a subdirectory, _seed_inner must fail closed and not traverse it."""
    ws = (tmp_path / "workspace").resolve()
    ws.mkdir()
    (ws / "ok.txt").write_bytes(b"ok")
    bad_dir = ws / "unreadable_dir"
    bad_dir.mkdir()
    (bad_dir / "secret.txt").write_bytes(b"secret")

    shadow = tmp_path / "shadow"
    shadow.mkdir()

    real_lstat = Path.lstat

    def mock_lstat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self.name == "unreadable_dir":
            raise OSError("Simulated lstat permission error")
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", mock_lstat)

    result = SeedResult(shadow_root=shadow)
    _seed_inner(ws, shadow, result, max_files=100, max_bytes=1024 * 1024)

    assert (shadow / "ok.txt").exists()
    assert not (shadow / "unreadable_dir").exists()
    assert not (shadow / "unreadable_dir" / "secret.txt").exists()
    assert any(
        e.rel_path == "unreadable_dir" and e.kind == SeedErrorKind.READ_ERROR
        for e in result.errors
    )


def test_seed_inner_rejects_invalid_windows_dir_before_mkdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows, invalid relative directory paths must be rejected before mkdir."""
    ws = (tmp_path / "workspace").resolve()
    ws.mkdir()
    shadow = tmp_path / "shadow"
    shadow.mkdir()

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        os,
        "walk",
        lambda *_args, **_kwargs: [
            (str(ws), ["CON"], []),
            (str(ws / "CON"), [], []),
        ],
    )

    result = SeedResult(shadow_root=shadow)
    _seed_inner(ws, shadow, result, max_files=100, max_bytes=1024 * 1024)

    assert not (shadow / "CON").exists()
    assert any(
        e.rel_path == "CON" and e.kind == SeedErrorKind.PATH_TRAVERSAL
        for e in result.errors
    )


def test_seed_inner_rejects_invalid_windows_symlink_before_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows, invalid relative symlink paths must be rejected before os.symlink."""
    ws = (tmp_path / "workspace").resolve()
    ws.mkdir()
    bad_link = ws / "CON"
    bad_link.symlink_to("target.txt")

    shadow = tmp_path / "shadow"
    shadow.mkdir()

    symlink_called = False

    def spy_symlink(*_args: Any, **_kwargs: Any) -> None:
        nonlocal symlink_called
        symlink_called = True

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "symlink", spy_symlink)

    result = SeedResult(shadow_root=shadow)
    _seed_inner(ws, shadow, result, max_files=100, max_bytes=1024 * 1024)

    assert not symlink_called
    assert any(
        e.rel_path == "CON" and e.kind == SeedErrorKind.PATH_TRAVERSAL
        for e in result.errors
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native NTFS junction test")
def test_seed_shadow_native_windows_junction_rejected(tmp_path: Path) -> None:
    """Native Windows NTFS junction directories must not be traversed by seed_shadow."""
    import subprocess

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "safe.txt").write_bytes(b"safe")

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"outside secret")

    junc = ws / "junc_escape"
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junc), str(outside)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"Could not create NTFS junction: {proc.stderr}")

    res = seed_shadow(ws, tmp_dir=tmp_path)
    assert (res.shadow_root / "safe.txt").exists()
    assert not (res.shadow_root / "junc_escape").exists()
    assert not (res.shadow_root / "junc_escape" / "secret.txt").exists()
    assert any(
        e.rel_path == "junc_escape" and e.kind == SeedErrorKind.SYMLINK_ESCAPING
        for e in res.errors
    )
