"""
Production-grade Shadow Workspace Seeder for VelixAgent.

Creates an isolated shadow copy of a host workspace in a fresh temporary directory
without modifying the host workspace. Traverses component-by-component using
directory file descriptors and O_NOFOLLOW to mitigate TOCTOU races and symlink
traversals.
"""

from __future__ import annotations

import contextlib
import fnmatch
import os
import shutil
import stat
import sys
import tempfile
import unicodedata
from collections.abc import Callable
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import IO, Any

from velix_agent.core.logging import get_logger
from velix_agent.workspace.models import (
    SeedError,
    SeedErrorKind,
    SeedLimitExceeded,
    SeedResult,
)

logger = get_logger("workspace.seeder")

DEFAULT_MAX_FILES: int = 100_000
DEFAULT_MAX_BYTES: int = 2 * 1024 * 1024 * 1024  # 2 GiB

_GIT_EXACT: str = ".git"
_GIT_CASEFOLD: str = ".git"

DEFAULT_EXCLUDED_DIRS: set[str] = {
    ".git",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".cache",
    ".tox",
    "dist",
    "build",
    ".ssh",
    ".aws",
    ".kube",
    ".gnupg",
    ".gpg",
    ".azure",
    ".docker",
    ".password-store",
    ".config",
}

DEFAULT_EXCLUDED_FILE_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    ".netrc",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "*.pem",
    "*.key",
    "*.pyc",
    "*.pyo",
    "*.pyd",
)


def is_excluded_dir(name: str) -> bool:
    """Return True if directory should be excluded from shadow workspace seeding."""
    if is_git_name(name):
        return True
    lower = name.lower()
    return lower in DEFAULT_EXCLUDED_DIRS or lower.endswith(".egg-info")


def is_excluded_file(name: str) -> bool:
    """Return True if file should be excluded from shadow workspace seeding."""
    if is_git_name(name):
        return True
    lower = name.lower()
    if lower in DEFAULT_EXCLUDED_DIRS:
        return True
    return any(fnmatch.fnmatch(lower, pat) for pat in DEFAULT_EXCLUDED_FILE_PATTERNS)



def reliable_rmtree(root: Path | str) -> bool:
    """
    Reliably remove a directory tree, recovering from permission restrictions
    on read-only directories or files.

    Guarantees:
      - Symlinks inside the tree are unlinked without recursing into external targets.
      - Read-only files/directories inside the tree are granted write permissions to allow deletion.
      - Returns True if the directory was cleanly removed, False if any items remained.
    """
    root_path = Path(root).resolve()
    if not root_path.exists() and not root_path.is_symlink():
        return True

    def _on_exc(fn: Callable[[str], Any], path: str, exc: Any) -> None:
        p_obj = Path(path)
        try:
            # Only chmod if the path is not a symlink, to never affect an external target
            if not p_obj.is_symlink():
                os.chmod(path, stat.S_IRWXU)
        except OSError:
            pass

        parent = os.path.dirname(path)
        if parent:
            try:
                parent_obj = Path(parent)
                if not parent_obj.is_symlink():
                    os.chmod(parent, stat.S_IRWXU)
            except OSError:
                pass

        try:
            fn(path)
        except OSError as e:
            logger.warning("reliable_rmtree: retry failed for %s: %s", path, e)

    try:
        shutil.rmtree(str(root_path), onexc=_on_exc)
    except TypeError:
        # Fallback for Python < 3.12 without onexc keyword
        def _onerror(fn: Callable[[str], Any], path: str, exc_info: Any) -> None:
            _on_exc(fn, path, exc_info[1] if isinstance(exc_info, tuple) else exc_info)

        shutil.rmtree(str(root_path), onerror=_onerror)
    except Exception as e:
        logger.warning("reliable_rmtree: error removing %s: %s", root_path, e)

    if root_path.exists() or root_path.is_symlink():
        logger.error("reliable_rmtree: failed to completely remove directory: %s", root_path)
        return False
    return True


def check_platform_support() -> tuple[bool, str]:
    """
    Check if the host platform supports directory-FD traversal or Windows-native handle validation.

    Returns (is_supported, details).
    On POSIX (Linux, macOS), supports_dir_fd, O_NOFOLLOW, O_DIRECTORY, and O_CLOEXEC
    must all be available for secure traversal.
    On Windows (win32), kernel32.GetFinalPathNameByHandleW must be available.
    """
    if sys.platform == "win32":
        try:
            import ctypes
            import msvcrt

            if not hasattr(msvcrt, "get_osfhandle"):
                return False, "Windows missing msvcrt.get_osfhandle"
            windll = getattr(ctypes, "windll", None)
            if windll is None or not hasattr(windll, "kernel32"):
                return False, "Windows missing ctypes.windll.kernel32"
            if hasattr(windll.kernel32, "GetFinalPathNameByHandleW"):
                return True, "Windows GetFinalPathNameByHandleW reparse verification supported"
            return False, "Windows missing GetFinalPathNameByHandleW in kernel32"
        except Exception as exc:
            return False, f"Windows platform check failed: {exc}"

    missing = []
    if not (hasattr(os, "supports_dir_fd") and os.open in os.supports_dir_fd):
        missing.append("dir_fd in os.open")
    if not hasattr(os, "O_NOFOLLOW"):
        missing.append("O_NOFOLLOW")
    if not hasattr(os, "O_DIRECTORY"):
        missing.append("O_DIRECTORY")
    if not hasattr(os, "O_CLOEXEC"):
        missing.append("O_CLOEXEC")

    if missing:
        return False, f"Missing required platform capabilities: {', '.join(missing)}"
    return True, "POSIX directory-FD and O_NOFOLLOW traversal supported"


def is_git_name(name: str) -> bool:
    """
    Return True if this directory/file name matches or aliases a .git metadata name.

    Checks:
      1. Exact match (".git").
      2. Case-folded variants (".GIT", ".Git", etc.).
      3. All standard Unicode normalization forms (NFC, NFD, NFKC, NFKD).
      4. Trailing dots and spaces on case-insensitive / Windows-compatible filesystems.
    """
    if name == _GIT_EXACT:
        return True

    stripped = name.rstrip(". ")
    if stripped == _GIT_EXACT:
        return True

    for form in ("NFC", "NFD", "NFKC", "NFKD"):
        normalized = unicodedata.normalize(form, name).casefold()
        if normalized == _GIT_CASEFOLD or normalized.rstrip(". ") == _GIT_CASEFOLD:
            return True

    return False


def classify_symlink(
    link_abs_path: Path,
    workspace_root: Path,
) -> tuple[bool, str, bool]:
    """
    Classify a symlink's target as internal (safe) or escaping/git-targeting (unsafe).

    Returns (is_safe, target_str, is_git).
    is_safe is True iff the target is strictly internal to workspace_root and
    neither the target string nor the normalized destination touches .git or nested
    Git metadata.

    Strategy: pure path arithmetic — no filesystem calls on the target.
    """
    try:
        target_str = os.readlink(link_abs_path)
    except OSError:
        return False, "", False

    if not target_str or "\0" in target_str:
        return False, target_str, False

    if os.path.isabs(target_str):
        return False, target_str, False

    win_target = PureWindowsPath(target_str)
    if win_target.is_absolute() or bool(win_target.drive) or bool(win_target.root):
        return False, target_str, False
    if target_str.startswith(("\\\\", "//")):
        return False, target_str, False
    if ":" in target_str:
        return False, target_str, False
    if any(is_git_name(p) for p in win_target.parts):
        return False, target_str, True

    target_posix = PurePosixPath(target_str)
    if any(is_git_name(p) for p in target_posix.parts):
        return False, target_str, True

    norm_target = target_str.replace("\\", "/")
    link_parent = link_abs_path.parent
    candidate_str = os.path.normpath(str(link_parent / norm_target))
    candidate_abs = Path(candidate_str)

    try:
        candidate_rel = candidate_abs.relative_to(workspace_root)
    except ValueError:
        return False, target_str, False

    if any(is_git_name(p) for p in candidate_rel.parts):
        return False, target_str, True

    return True, target_str, False


FILE_ATTRIBUTE_REPARSE_POINT: int = 0x400

_DOS_DEVICE_NAMES: frozenset[str] = frozenset({
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_INVALID_WIN_CHARS: frozenset[str] = frozenset('<>:"|?*')


def validate_windows_relative_path(rel_path_str: str) -> tuple[str, ...]:
    """
    Validate that rel_path_str is a strictly relative, safe Windows path.

    Rejects:
      - Absolute, rooted (e.g. \\out.txt, /out.txt), or drive paths (C:\\..., C:/..., C:...)
      - UNC paths (\\\\server\\share), device paths (\\\\?\\..., \\\\.\\..., \\??\\...)
      - Alternate data streams and colons (e.g. file.txt:stream)
      - Ambiguous, redundant, or mixed consecutive separators (//, \\\\, \\/, /\\)
      - Trailing or leading slashes
      - Directory traversal components (., .., empty parts)
      - Invalid Windows component characters (<>:"|?* or ASCII control characters)
      - Components with trailing dots or spaces
      - Components with leading spaces
      - DOS device names (CON, PRN, AUX, NUL, COM1-9, LPT1-9)

    Returns tuple of validated path component strings.
    """
    if not rel_path_str or not isinstance(rel_path_str, str) or "\0" in rel_path_str:
        raise ValueError(f"Invalid relative path: {rel_path_str!r}")

    if ":" in rel_path_str:
        raise ValueError(
            f"Path contains invalid character ':' or alternate data stream: {rel_path_str!r}"
        )

    norm_start = rel_path_str.replace("/", "\\")
    if norm_start.startswith(("\\\\", "\\??\\", "\\\\?\\", "\\\\.\\")):
        raise ValueError(f"Path is absolute, UNC, or device path: {rel_path_str!r}")

    if rel_path_str.startswith(("/", "\\")):
        raise ValueError(f"Path is rooted or absolute, got: {rel_path_str!r}")

    if rel_path_str.endswith(("/", "\\")):
        raise ValueError(f"Path contains trailing slash: {rel_path_str!r}")

    if any(comb in rel_path_str for comb in ("//", "\\\\", "\\/", "/\\")):
        raise ValueError(
            f"Path contains ambiguous or consecutive separators: {rel_path_str!r}"
        )

    raw_segments = rel_path_str.replace("/", "\\").split("\\")
    if any(seg in (".", "..", "") for seg in raw_segments):
        raise ValueError(f"Path contains directory traversal component: {rel_path_str!r}")

    win_p = PureWindowsPath(rel_path_str)
    posix_p = PurePosixPath(rel_path_str)

    if win_p.is_absolute() or posix_p.is_absolute():
        raise ValueError(f"Path must be relative, got: {rel_path_str!r}")

    if win_p.drive:
        raise ValueError(f"Path is drive-qualified or UNC, got: {rel_path_str!r}")

    if win_p.root or posix_p.root:
        raise ValueError(f"Path is rooted, got: {rel_path_str!r}")

    if win_p.anchor or posix_p.anchor:
        raise ValueError(f"Path has anchor {win_p.anchor!r}: {rel_path_str!r}")

    parts = win_p.parts
    if not parts or any(p in (".", "..", "") for p in parts):
        raise ValueError(f"Path contains directory traversal component: {rel_path_str!r}")

    if any(p in (".", "..", "") for p in posix_p.parts):
        raise ValueError(f"Path contains directory traversal component: {rel_path_str!r}")

    for part in parts:
        if part.endswith(".") or part.endswith(" "):
            raise ValueError(f"Path component contains trailing dot or space: {part!r}")
        if part.startswith(" "):
            raise ValueError(f"Path component contains leading space: {part!r}")
        if any(c in _INVALID_WIN_CHARS or ord(c) < 32 for c in part):
            raise ValueError(
                f"Path component {part!r} contains invalid Windows characters"
            )
        base_name = part.split(".")[0].upper()
        if base_name in _DOS_DEVICE_NAMES:
            raise ValueError(
                f"Path component {part!r} uses reserved DOS device name {base_name!r}"
            )

    return parts


def _get_final_path_windows(handle: int) -> str:
    """Query the normalized final path for an open Windows file handle."""
    import ctypes
    from ctypes import wintypes

    windll = getattr(ctypes, "windll", None)
    if windll is None or not hasattr(windll, "kernel32"):
        raise OSError("ctypes.windll.kernel32 is unavailable on this platform")

    kernel32 = windll.kernel32
    GetFinalPathNameByHandleW = getattr(kernel32, "GetFinalPathNameByHandleW", None)
    if GetFinalPathNameByHandleW is None:
        raise OSError("kernel32.GetFinalPathNameByHandleW is unavailable")

    GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    GetFinalPathNameByHandleW.restype = wintypes.DWORD

    # FILE_NAME_NORMALIZED (0x0) | VOLUME_NAME_DOS (0x0)
    buf_size = 1024
    buf = ctypes.create_unicode_buffer(buf_size)
    result = GetFinalPathNameByHandleW(handle, buf, buf_size, 0)
    get_last_error = getattr(ctypes, "GetLastError", lambda: 0)
    if result == 0:
        raise OSError(f"GetFinalPathNameByHandleW failed: {get_last_error()}")
    if result > buf_size:
        buf = ctypes.create_unicode_buffer(result)
        result = GetFinalPathNameByHandleW(handle, buf, result, 0)
        if result == 0:
            raise OSError(f"GetFinalPathNameByHandleW failed: {get_last_error()}")

    path = buf.value
    # Strip Win32 extended-length path prefix if present (\\?\ or \\?\UNC\)
    if path.startswith("\\\\?\\UNC\\"):
        path = "\\\\" + path[8:]
    elif path.startswith("\\\\?\\"):
        path = path[4:]
    return path


def _is_non_symlink_reparse_point(path: Path, st: os.stat_result) -> bool:
    """Return True if path is a Windows junction or non-symlink reparse point."""
    if stat.S_ISLNK(st.st_mode):
        return False
    if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction is not None and isjunction(str(path)))


def safe_open_regular_windows(
    workspace_root: Path,
    rel_path_str: str,
    *,
    pre_open_hook: Callable[[str], None] | None = None,
) -> tuple[IO[bytes], os.stat_result]:
    """
    Open a regular file securely on Windows.

    Validates:
      1. Path components contain no directory traversal, drive qualification, UNC prefix,
         alternate data streams, DOS device names, trailing dots/spaces, or invalid characters.
      2. Component-by-component reparse point, symlink, and junction check before opening.
      3. Resolved components remain inside canonical workspace root.
      4. File is opened with O_RDONLY | O_BINARY | O_CLOEXEC and verified with fstat(S_ISREG).
      5. Hardlink escape protection: files with st_nlink > 1 are rejected.
      6. The handle's canonical target path (via GetFinalPathNameByHandleW) resolves strictly
         inside the canonical workspace root and matches the pre-open expected canonical
         target path, preventing symlink / junction / mount point redirection escapes.
      7. TOCTOU defense: post-open recheck of intermediate directory and leaf attributes,
         file types, link counts, and inode/device identities against pre-open snapshots
         and the open handle's fstat.
    """
    try:
        import msvcrt
    except ImportError:
        msvcrt = None  # type: ignore[assignment]

    parts = validate_windows_relative_path(rel_path_str)
    resolved_root = workspace_root.resolve()
    expected_target = resolved_root.joinpath(*parts)
    isjunction = getattr(os.path, "isjunction", None)

    # Component-by-component pre-open check
    curr = workspace_root
    pre_snapshots: list[os.stat_result] = []
    last_idx = len(parts) - 1
    for idx, part in enumerate(parts):
        curr = curr / part
        st = curr.lstat()
        file_attrs = getattr(st, "st_file_attributes", 0)
        if (
            (file_attrs & FILE_ATTRIBUTE_REPARSE_POINT)
            or stat.S_ISLNK(st.st_mode)
            or curr.is_symlink()
            or (isjunction is not None and isjunction(str(curr)))
        ):
            raise OSError(
                f"Path component {part!r} is a reparse point / symlink: {rel_path_str}"
            )

        if idx < last_idx:
            if not stat.S_ISDIR(st.st_mode):
                raise OSError(f"Path component {part!r} is not a directory: {rel_path_str}")
        else:
            if not stat.S_ISREG(st.st_mode):
                raise OSError(
                    f"Path {rel_path_str!r} is not a regular file (st_mode=0o{st.st_mode:o})"
                )
            if st.st_nlink > 1:
                raise OSError(
                    f"Hardlinked file rejected (st_nlink={st.st_nlink}): {rel_path_str!r}"
                )

        try:
            curr.resolve().relative_to(resolved_root)
        except ValueError as err:
            raise OSError(
                f"Path component {part!r} resolves outside workspace root"
            ) from err

        pre_snapshots.append(st)

    if pre_open_hook is not None:
        pre_open_hook(rel_path_str)

    abs_path = workspace_root.joinpath(*parts)
    open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
    file_fd = os.open(str(abs_path), open_flags)
    try:
        st_file = os.fstat(file_fd)
        if not stat.S_ISREG(st_file.st_mode):
            raise OSError(
                f"Path {rel_path_str!r} is not a regular file (st_mode=0o{st_file.st_mode:o})"
            )
        if st_file.st_nlink > 1:
            raise OSError(
                f"Hardlinked file rejected (st_nlink={st_file.st_nlink}): {rel_path_str!r}"
            )
        if (
            st_file.st_ino != pre_snapshots[-1].st_ino
            or st_file.st_dev != pre_snapshots[-1].st_dev
        ):
            raise OSError(
                f"TOCTOU detection: Leaf file {rel_path_str!r} was modified concurrently"
            )

        # Post-open handle verification
        get_osfhandle = (
            getattr(msvcrt, "get_osfhandle", None) if msvcrt is not None else None
        )
        if get_osfhandle is None:
            raise OSError("msvcrt.get_osfhandle is unavailable on this platform")
        handle = get_osfhandle(file_fd)
        if handle == -1:
            raise OSError("Failed to obtain OS handle from file descriptor")

        final_path_str = _get_final_path_windows(handle)
        final_path = Path(os.path.normpath(final_path_str))

        # 1. Containment check
        try:
            final_path.relative_to(resolved_root)
        except ValueError as err:
            raise OSError(
                f"Path {rel_path_str!r} resolves outside workspace root to {final_path_str}"
            ) from err

        # 2. Exact match check: final handle path must match pre-open expected target
        if os.path.normcase(str(final_path)) != os.path.normcase(str(expected_target)):
            raise OSError(
                f"Handle target path {final_path_str!r} does not match "
                f"expected {str(expected_target)!r} "
                f"(reparse point or mount point redirection detected)"
            )

        # 3. Post-open TOCTOU recheck on intermediate directories
        recheck_curr = workspace_root
        for idx, part in enumerate(parts[:-1]):
            recheck_curr = recheck_curr / part
            st_post = recheck_curr.lstat()
            attrs_post = getattr(st_post, "st_file_attributes", 0)
            if (
                (attrs_post & FILE_ATTRIBUTE_REPARSE_POINT)
                or stat.S_ISLNK(st_post.st_mode)
                or recheck_curr.is_symlink()
                or (isjunction is not None and isjunction(str(recheck_curr)))
            ):
                raise OSError(
                    f"TOCTOU detection: Path component {part!r} was replaced with a reparse point"
                )
            if not stat.S_ISDIR(st_post.st_mode):
                raise OSError(
                    f"TOCTOU detection: Path component {part!r} is no longer a directory"
                )
            if (
                st_post.st_ino != pre_snapshots[idx].st_ino
                or st_post.st_dev != pre_snapshots[idx].st_dev
            ):
                raise OSError(
                    f"TOCTOU detection: Path component {part!r} was modified concurrently"
                )

        # 4. Post-open TOCTOU recheck on leaf against open handle and pre-open snapshot
        st_leaf_post = abs_path.lstat()
        attrs_leaf_post = getattr(st_leaf_post, "st_file_attributes", 0)
        if (
            (attrs_leaf_post & FILE_ATTRIBUTE_REPARSE_POINT)
            or stat.S_ISLNK(st_leaf_post.st_mode)
            or abs_path.is_symlink()
            or (isjunction is not None and isjunction(str(abs_path)))
        ):
            raise OSError(
                f"TOCTOU detection: Leaf file {rel_path_str!r} was replaced with a reparse point"
            )
        if not stat.S_ISREG(st_leaf_post.st_mode):
            raise OSError(
                f"TOCTOU detection: Leaf file {rel_path_str!r} is no longer a regular file"
            )
        if st_leaf_post.st_nlink > 1:
            raise OSError(
                f"TOCTOU detection: Leaf file {rel_path_str!r} gained hardlinks "
                f"(st_nlink={st_leaf_post.st_nlink})"
            )
        if (
            st_leaf_post.st_ino != st_file.st_ino
            or st_leaf_post.st_dev != st_file.st_dev
            or st_leaf_post.st_ino != pre_snapshots[-1].st_ino
            or st_leaf_post.st_dev != pre_snapshots[-1].st_dev
        ):
            raise OSError(
                f"TOCTOU detection: Leaf file {rel_path_str!r} identity changed concurrently"
            )

        file_obj = os.fdopen(file_fd, "rb")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(file_fd)
        raise

    return file_obj, st_file


def safe_open_regular(
    workspace_root: Path,
    rel_path_str: str,
    *,
    workspace_root_fd: int | None = None,
    pre_open_hook: Callable[[str], None] | None = None,
) -> tuple[IO[bytes], os.stat_result]:
    """
    Open a regular file securely using directory-FD-relative traversal and
    O_NOFOLLOW on every path component on POSIX platforms, or handle-validated
    reparse point checking on Windows.

    Verifies each directory component with fstat(S_ISDIR) and the final leaf
    with fstat(S_ISREG) and st_nlink == 1 (rejecting hardlinks). Intermediate FDs are closed.
    """
    if sys.platform == "win32":
        return safe_open_regular_windows(
            workspace_root,
            rel_path_str,
            pre_open_hook=pre_open_hook,
        )
    if not rel_path_str or "\0" in rel_path_str:
        raise ValueError(f"Invalid relative path: {rel_path_str!r}")

    rel_posix = PurePosixPath(rel_path_str)
    if rel_posix.is_absolute():
        raise ValueError(f"Path must be relative, got: {rel_path_str!r}")

    parts = rel_posix.parts
    if not parts or any(p in (".", "..", "") for p in parts):
        raise ValueError(f"Path contains invalid components: {rel_path_str!r}")

    supports_dir_fd = (
        hasattr(os, "supports_dir_fd")
        and os.open in os.supports_dir_fd
        and hasattr(os, "O_NOFOLLOW")
    )
    if not supports_dir_fd:
        raise OSError("Secure directory-FD traversal is not supported on this platform")

    own_root_fd = False
    if workspace_root_fd is not None:
        root_fd = workspace_root_fd
    else:
        root_fd = os.open(
            str(workspace_root),
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        own_root_fd = True

    close_stack: list[int] = []
    if own_root_fd:
        close_stack.append(root_fd)

    try:
        if pre_open_hook is not None:
            pre_open_hook(rel_path_str)

        current_dfd = root_fd
        dir_flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0)
        )
        for part in parts[:-1]:
            next_dfd = os.open(part, dir_flags, dir_fd=current_dfd)
            close_stack.append(next_dfd)
            st_dir = os.fstat(next_dfd)
            if not stat.S_ISDIR(st_dir.st_mode):
                raise OSError(f"Path component {part!r} is not a directory")
            current_dfd = next_dfd

        leaf = parts[-1]
        file_fd = os.open(
            leaf,
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=current_dfd,
        )
        try:
            st_file = os.fstat(file_fd)
            if not stat.S_ISREG(st_file.st_mode):
                raise OSError(
                    f"Path {rel_path_str!r} is not a regular file (st_mode=0o{st_file.st_mode:o})"
                )
            if st_file.st_nlink > 1:
                raise OSError(
                    f"Hardlinked file rejected (st_nlink={st_file.st_nlink}): {rel_path_str!r}"
                )
            file_obj = os.fdopen(file_fd, "rb")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(file_fd)
            raise

        return file_obj, st_file
    finally:
        for fd in close_stack:
            with contextlib.suppress(OSError):
                os.close(fd)


def copy_regular_file(
    workspace_root: Path,
    rel_path_str: str,
    dst: Path,
    *,
    chunk_size: int = 65536,
    max_bytes: int = DEFAULT_MAX_BYTES,
    bytes_already_copied: int = 0,
    workspace_root_fd: int | None = None,
    pre_open_hook: Callable[[str], None] | None = None,
    pre_chunk_hook: Callable[[str], None] | None = None,
) -> int:
    """
    Copy workspace_root/rel_path_str -> dst using directory-FD-relative
    traversal with O_NOFOLLOW on all components.

    Enforces remaining byte budget on every chunk before writing.
    Detects source file size, inode, and nanosecond metadata changes during copying via fstat.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    remaining_budget = max_bytes - bytes_already_copied
    if remaining_budget < 0:
        raise SeedLimitExceeded(f"max_bytes={max_bytes} already exceeded")

    bytes_written = 0
    src_f, st_initial = safe_open_regular(
        workspace_root,
        rel_path_str,
        workspace_root_fd=workspace_root_fd,
        pre_open_hook=pre_open_hook,
    )
    try:
        with src_f:
            with open(dst, "wb") as dst_f:
                while True:
                    if pre_chunk_hook is not None:
                        pre_chunk_hook(rel_path_str)
                    chunk = src_f.read(chunk_size)
                    if not chunk:
                        break
                    if bytes_written + len(chunk) > remaining_budget:
                        raise SeedLimitExceeded(
                            f"max_bytes={max_bytes} exceeded while copying {rel_path_str!r} "
                            f"({bytes_already_copied + bytes_written + len(chunk)} > {max_bytes})"
                        )
                    dst_f.write(chunk)
                    bytes_written += len(chunk)

            st_final = os.fstat(src_f.fileno())
            if st_final.st_size != st_initial.st_size:
                raise OSError(
                    f"Source file {rel_path_str!r} changed size during copy: "
                    f"initial {st_initial.st_size} bytes, final {st_final.st_size} bytes"
                )
            if st_final.st_ino != st_initial.st_ino or st_final.st_dev != st_initial.st_dev:
                raise OSError(
                    f"Source file {rel_path_str!r} inode changed during copy"
                )
            init_mtime = getattr(st_initial, "st_mtime_ns", st_initial.st_mtime)
            final_mtime = getattr(st_final, "st_mtime_ns", st_final.st_mtime)
            if final_mtime != init_mtime:
                raise OSError(
                    f"Source file {rel_path_str!r} modification time changed during copy: "
                    f"initial {init_mtime}, final {final_mtime}"
                )
            init_ctime = getattr(st_initial, "st_ctime_ns", getattr(st_initial, "st_ctime", None))
            final_ctime = getattr(st_final, "st_ctime_ns", getattr(st_final, "st_ctime", None))
            if init_ctime is not None and final_ctime is not None and final_ctime != init_ctime:
                raise OSError(
                    f"Source file {rel_path_str!r} status change time changed during copy: "
                    f"initial {init_ctime}, final {final_ctime}"
                )
    except BaseException:
        if dst.exists() or dst.is_symlink():
            with contextlib.suppress(OSError):
                dst.unlink()
        raise

    with contextlib.suppress(OSError):
        shutil.copystat(str(workspace_root / rel_path_str), str(dst), follow_symlinks=False)
    return bytes_written


def seed_shadow(
    workspace_root: Path,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    tmp_dir: Path | None = None,
    _pre_open_hook: Callable[[str], None] | None = None,
    _pre_chunk_hook: Callable[[str], None] | None = None,
) -> SeedResult:
    """
    Create a shadow copy of workspace_root in a fresh temporary directory.

    Guarantees:
      - The source workspace is opened exclusively read-only and never modified.
      - On any limit violation or unhandled exception, partial shadow directories are wiped.
      - .git and nested Git metadata are never copied into the shadow.
    """
    is_supported, reason = check_platform_support()
    if not is_supported:
        raise OSError(f"Platform cannot safely execute shadow seeding: {reason}")

    workspace_root = workspace_root.resolve()
    if not workspace_root.is_dir():
        raise ValueError(f"workspace_root is not an existing directory: {workspace_root}")

    shadow_root = Path(tempfile.mkdtemp(prefix="velix_shadow_", dir=tmp_dir))
    result = SeedResult(shadow_root=shadow_root)

    try:
        kwargs = {}
        if _pre_open_hook is not None:
            kwargs["_pre_open_hook"] = _pre_open_hook
        if _pre_chunk_hook is not None:
            kwargs["_pre_chunk_hook"] = _pre_chunk_hook
        _seed_inner(workspace_root, shadow_root, result, max_files, max_bytes, **kwargs)
    except BaseException:
        reliable_rmtree(shadow_root)
        raise

    return result


def _seed_inner(
    workspace_root: Path,
    shadow_root: Path,
    result: SeedResult,
    max_files: int,
    max_bytes: int,
    _pre_open_hook: Callable[[str], None] | None = None,
    _pre_chunk_hook: Callable[[str], None] | None = None,
) -> None:
    """Core traversal and copy logic."""
    root_fd: int | None = None
    if sys.platform != "win32":
        root_fd = os.open(
            str(workspace_root),
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
        )
    try:
        for root_str, dirs, files in os.walk(str(workspace_root), followlinks=False):
            root_abs = Path(root_str)
            rel_root = root_abs.relative_to(workspace_root)

            filtered_dirs: list[str] = []
            symlink_dirs: list[str] = []
            for dname in list(dirs):
                d_abs = root_abs / dname
                rel_p = (rel_root / dname).as_posix() if str(rel_root) != "." else dname
                if is_git_name(dname):
                    result.errors.append(
                        SeedError(rel_p, SeedErrorKind.GIT_EXCLUDED, f"Excluded: {dname!r}")
                    )
                    continue
                if is_excluded_dir(dname):
                    result.errors.append(
                        SeedError(rel_p, SeedErrorKind.PATH_EXCLUDED, f"Excluded: {dname!r}")
                    )
                    continue
                if sys.platform == "win32":
                    try:
                        validate_windows_relative_path(rel_p)
                    except ValueError as exc:
                        result.errors.append(
                            SeedError(rel_p, SeedErrorKind.PATH_TRAVERSAL, str(exc))
                        )
                        continue
                try:
                    d_st = d_abs.lstat()
                    is_reparse = _is_non_symlink_reparse_point(d_abs, d_st)
                except OSError as exc:
                    # Fail closed if directory safety cannot be established
                    result.errors.append(
                        SeedError(rel_p, SeedErrorKind.READ_ERROR, str(exc))
                    )
                    continue
                if stat.S_ISLNK(d_st.st_mode):
                    symlink_dirs.append(dname)
                elif is_reparse:
                    result.errors.append(
                        SeedError(
                            rel_p,
                            SeedErrorKind.SYMLINK_ESCAPING,
                            f"Junction or reparse-point directory rejected: {dname!r}",
                        )
                    )
                else:
                    filtered_dirs.append(dname)
            dirs[:] = filtered_dirs
            files.extend(symlink_dirs)

            if str(rel_root) != ".":
                rel_root_str = rel_root.as_posix()
                if sys.platform == "win32":
                    try:
                        validate_windows_relative_path(rel_root_str)
                    except ValueError as exc:
                        result.errors.append(
                            SeedError(rel_root_str, SeedErrorKind.PATH_TRAVERSAL, str(exc))
                        )
                        dirs[:] = []
                        continue
                shadow_dir = shadow_root / rel_root
                shadow_dir.mkdir(parents=True, exist_ok=True)
                with contextlib.suppress(OSError):
                    shutil.copystat(str(root_abs), str(shadow_dir), follow_symlinks=False)
                result.dirs_created += 1
                result.files_copied += 1
                if result.files_copied > max_files:
                    raise SeedLimitExceeded(
                        f"max_files={max_files} exceeded at {rel_root}"
                    )

            for name in files:
                src_abs = root_abs / name
                rel_path_str = (rel_root / name).as_posix() if str(rel_root) != "." else name

                try:
                    candidate = workspace_root / rel_path_str
                    candidate.relative_to(workspace_root)
                except ValueError:
                    result.errors.append(
                        SeedError(rel_path_str, SeedErrorKind.PATH_TRAVERSAL,
                                  "Computed path escapes workspace_root")
                    )
                    continue

                try:
                    st = src_abs.lstat()
                except OSError as exc:
                    result.errors.append(
                        SeedError(rel_path_str, SeedErrorKind.READ_ERROR, str(exc))
                    )
                    continue

                if is_git_name(name):
                    result.errors.append(
                        SeedError(rel_path_str, SeedErrorKind.GIT_EXCLUDED,
                                  f"Excluded file named {name!r}")
                    )
                    continue

                if is_excluded_file(name):
                    result.errors.append(
                        SeedError(rel_path_str, SeedErrorKind.PATH_EXCLUDED,
                                  f"Excluded file named {name!r}")
                    )
                    continue

                mode = st.st_mode

                if stat.S_ISLNK(mode):
                    is_safe, target_str, is_git = classify_symlink(src_abs, workspace_root)
                    if not is_safe:
                        if is_git:
                            result.errors.append(
                                SeedError(rel_path_str, SeedErrorKind.GIT_EXCLUDED,
                                          f"Symlink targets Git metadata: {target_str!r}")
                            )
                        else:
                            result.errors.append(
                                SeedError(rel_path_str, SeedErrorKind.SYMLINK_ESCAPING,
                                          f"Escaping target: {target_str!r}")
                            )
                        continue

                    if sys.platform == "win32":
                        try:
                            validate_windows_relative_path(rel_path_str)
                        except ValueError as exc:
                            result.errors.append(
                                SeedError(rel_path_str, SeedErrorKind.PATH_TRAVERSAL, str(exc))
                            )
                            continue

                    dst_abs = shadow_root / rel_path_str
                    dst_abs.parent.mkdir(parents=True, exist_ok=True)
                    if dst_abs.exists() or dst_abs.is_symlink():
                        dst_abs.unlink()
                    os.symlink(target_str, str(dst_abs))
                    result.symlinks_copied += 1
                    result.files_copied += 1
                    if result.files_copied > max_files:
                        raise SeedLimitExceeded(
                            f"max_files={max_files} exceeded at {rel_path_str}"
                        )
                    continue

                try:
                    is_reparse = _is_non_symlink_reparse_point(src_abs, st)
                except OSError as exc:
                    result.errors.append(
                        SeedError(rel_path_str, SeedErrorKind.READ_ERROR, str(exc))
                    )
                    continue
                if is_reparse:
                    result.errors.append(
                        SeedError(
                            rel_path_str,
                            SeedErrorKind.SYMLINK_ESCAPING,
                            f"Junction or reparse point rejected: {name!r}",
                        )
                    )
                    continue

                if not stat.S_ISREG(mode):
                    kind = SeedErrorKind.SPECIAL_FILE
                    detail = f"st_mode=0o{mode:o}"
                    result.errors.append(SeedError(rel_path_str, kind, detail))
                    continue

                if sys.platform == "win32":
                    try:
                        validate_windows_relative_path(rel_path_str)
                    except ValueError as exc:
                        result.errors.append(
                            SeedError(rel_path_str, SeedErrorKind.PATH_TRAVERSAL, str(exc))
                        )
                        continue

                if result.bytes_copied + st.st_size > max_bytes:
                    raise SeedLimitExceeded(
                        f"max_bytes={max_bytes} would be exceeded at {rel_path_str} "
                        f"(file size {st.st_size})"
                    )

                dst_abs = shadow_root / rel_path_str
                try:
                    written = copy_regular_file(
                        workspace_root,
                        rel_path_str,
                        dst_abs,
                        max_bytes=max_bytes,
                        bytes_already_copied=result.bytes_copied,
                        workspace_root_fd=root_fd,
                        pre_open_hook=_pre_open_hook,
                        pre_chunk_hook=_pre_chunk_hook,
                    )
                except SeedLimitExceeded:
                    raise
                except OSError as exc:
                    result.errors.append(
                        SeedError(rel_path_str, SeedErrorKind.READ_ERROR, str(exc))
                    )
                    continue

                result.bytes_copied += written
                result.files_copied += 1
                if result.files_copied > max_files:
                    raise SeedLimitExceeded(
                        f"max_files={max_files} exceeded at {rel_path_str}"
                    )
    finally:
        if root_fd is not None:
            with contextlib.suppress(OSError):
                os.close(root_fd)
