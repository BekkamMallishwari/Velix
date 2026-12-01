"""
Workspace state reconciliation and diff engine for VelixAgent.

Provides:
- diff_workspaces: High-fidelity unified diff generation between host and shadow.
- apply_changes: Transactional change application with TOCTOU conflict detection,
  atomic file replacement, and full rollback recovery on failure.
"""

from __future__ import annotations

import difflib
import hashlib
import os
import shutil
import stat
import tempfile
from pathlib import Path

from velix_agent.core.logging import get_logger
from velix_agent.utils.paths import resolve_safe_path
from velix_agent.workspace.models import (
    ApplyFailedError,
    ApplyResult,
    ConflictError,
    FileChangeType,
    FileDiff,
    WorkspaceDiff,
)
from velix_agent.workspace.seeder import (
    classify_symlink,
    is_excluded_dir,
    is_excluded_file,
    reliable_rmtree,
)

logger = get_logger("workspace.reconciliation")

MAX_DIFF_FILE_SIZE = 2 * 1024 * 1024  # 2 MB limit for text diffing


def compute_file_hash(path: Path) -> str:
    """Compute SHA-256 hash of a file's contents."""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def is_binary_content(sample: bytes) -> bool:
    """Return True if the byte sample contains null bytes indicating binary content."""
    return b"\x00" in sample


def snapshot_workspace(root: Path | str) -> dict[str, tuple[int, int, str]]:
    """Record a baseline snapshot of workspace files for conflict detection.

    Returns a mapping: rel_path -> (st_size, st_mtime_ns, sha256_hash).
    """
    root_path = Path(root).resolve()
    snapshot: dict[str, tuple[int, int, str]] = {}
    if not root_path.is_dir():
        return snapshot

    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root_path)

        dirnames[:] = [d for d in dirnames if not is_excluded_dir(d)]

        for fname in filenames:
            if is_excluded_file(fname):
                continue
            rel_path_str = (rel_dir / fname).as_posix() if str(rel_dir) != "." else fname
            full_path = Path(dirpath) / fname
            try:
                st = full_path.lstat()
                if stat.S_ISREG(st.st_mode):
                    mtime_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))
                    f_hash = compute_file_hash(full_path)
                    snapshot[rel_path_str] = (st.st_size, mtime_ns, f_hash)
            except OSError:
                continue

    return snapshot


def _collect_workspace_files(root: Path) -> dict[str, Path]:
    """Collect relative paths and absolute Paths of relevant files in workspace."""
    collected: dict[str, Path] = {}
    if not root.is_dir():
        return collected

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root)
        dirnames[:] = [d for d in dirnames if not is_excluded_dir(d)]

        for fname in filenames:
            if is_excluded_file(fname):
                continue
            rel_p = (rel_dir / fname).as_posix() if str(rel_dir) != "." else fname
            collected[rel_p] = Path(dirpath) / fname

    return collected


def diff_workspaces(
    host_workspace: Path | str,
    shadow_root: Path | str,
    max_diff_file_size: int = MAX_DIFF_FILE_SIZE,
) -> WorkspaceDiff:
    """Compute differences between original host workspace and shadow workspace.

    Produces unified diffs for modified and added/deleted files, with safe handling
    for binary and large files.
    """
    host_ws = Path(host_workspace).resolve()
    shadow_ws = Path(shadow_root).resolve()

    host_files = _collect_workspace_files(host_ws)
    shadow_files = _collect_workspace_files(shadow_ws)

    changes: list[FileDiff] = []

    all_keys = sorted(set(host_files.keys()) | set(shadow_files.keys()))

    for rel_path in all_keys:
        in_host = rel_path in host_files
        in_shadow = rel_path in shadow_files

        if in_shadow and not in_host:
            # File Added
            shadow_file = shadow_files[rel_path]
            try:
                st = shadow_file.lstat()
                new_size = st.st_size
                is_binary = False
                diff_text = ""

                if stat.S_ISLNK(st.st_mode):
                    target = os.readlink(shadow_file)
                    diff_text = f"--- /dev/null\n+++ b/{rel_path}\n@@ symlink -> {target} @@\n"
                elif new_size > max_diff_file_size:
                    diff_text = (
                        f"--- /dev/null\n+++ b/{rel_path}\n"
                        f"@@ [File too large to display diff ({new_size} bytes)] @@\n"
                    )
                else:
                    raw = shadow_file.read_bytes()
                    if is_binary_content(raw[:8000]):
                        is_binary = True
                        diff_text = f"Binary file added: {rel_path} ({new_size} bytes)\n"
                    else:
                        text_lines = raw.decode("utf-8", errors="replace").splitlines(keepends=True)
                        udiff = difflib.unified_diff(
                            [],
                            text_lines,
                            fromfile="/dev/null",
                            tofile=f"b/{rel_path}",
                        )
                        diff_text = "".join(udiff)

                changes.append(
                    FileDiff(
                        rel_path=rel_path,
                        change_type=FileChangeType.ADDED,
                        is_binary=is_binary,
                        diff_text=diff_text,
                        old_size=0,
                        new_size=new_size,
                    )
                )
            except OSError as e:
                logger.warning("Error reading added shadow file %s: %s", rel_path, e)

        elif in_host and not in_shadow:
            # File Deleted
            host_file = host_files[rel_path]
            try:
                st = host_file.lstat()
                old_size = st.st_size
                is_binary = False
                diff_text = ""

                if stat.S_ISLNK(st.st_mode):
                    target = os.readlink(host_file)
                    diff_text = (
                        f"--- a/{rel_path}\n+++ /dev/null\n"
                        f"@@ deleted symlink -> {target} @@\n"
                    )
                elif old_size > max_diff_file_size:
                    diff_text = (
                        f"--- a/{rel_path}\n+++ /dev/null\n"
                        f"@@ [Deleted file too large to display content ({old_size} bytes)] @@\n"
                    )
                else:
                    raw = host_file.read_bytes()
                    if is_binary_content(raw[:8000]):
                        is_binary = True
                        diff_text = f"Binary file deleted: {rel_path} ({old_size} bytes)\n"
                    else:
                        text_lines = raw.decode("utf-8", errors="replace").splitlines(keepends=True)
                        udiff = difflib.unified_diff(
                            text_lines,
                            [],
                            fromfile=f"a/{rel_path}",
                            tofile="/dev/null",
                        )
                        diff_text = "".join(udiff)

                changes.append(
                    FileDiff(
                        rel_path=rel_path,
                        change_type=FileChangeType.DELETED,
                        is_binary=is_binary,
                        diff_text=diff_text,
                        old_size=old_size,
                        new_size=0,
                    )
                )
            except OSError as e:
                logger.warning("Error reading deleted host file %s: %s", rel_path, e)

        else:
            # File present in both — check if modified
            host_file = host_files[rel_path]
            shadow_file = shadow_files[rel_path]

            try:
                st_h = host_file.lstat()
                st_s = shadow_file.lstat()

                h_is_link = stat.S_ISLNK(st_h.st_mode)
                s_is_link = stat.S_ISLNK(st_s.st_mode)

                if h_is_link or s_is_link:
                    h_target = os.readlink(host_file) if h_is_link else None
                    s_target = os.readlink(shadow_file) if s_is_link else None
                    if h_target != s_target:
                        diff_text = (
                            f"--- a/{rel_path}\n+++ b/{rel_path}\n"
                            f"@@ symlink target changed: {h_target!r} -> {s_target!r} @@\n"
                        )
                        changes.append(
                            FileDiff(
                                rel_path=rel_path,
                                change_type=FileChangeType.MODIFIED,
                                is_binary=False,
                                diff_text=diff_text,
                                old_size=st_h.st_size,
                                new_size=st_s.st_size,
                            )
                        )
                    continue

                differs = st_h.st_size != st_s.st_size or (
                    compute_file_hash(host_file) != compute_file_hash(shadow_file)
                )
                if differs:
                    # Files differ
                    is_binary = False
                    diff_text = ""

                    if st_h.st_size > max_diff_file_size or st_s.st_size > max_diff_file_size:
                        diff_text = (
                            f"--- a/{rel_path}\n+++ b/{rel_path}\n"
                            f"@@ [File modified exceeds diff size limit "
                            f"({st_s.st_size} bytes)] @@\n"
                        )
                    else:
                        h_raw = host_file.read_bytes()
                        s_raw = shadow_file.read_bytes()

                        if is_binary_content(h_raw[:8000]) or is_binary_content(s_raw[:8000]):
                            is_binary = True
                            diff_text = f"Binary files a/{rel_path} and b/{rel_path} differ\n"
                        else:
                            h_lines = h_raw.decode("utf-8", errors="replace").splitlines(
                                keepends=True
                            )
                            s_lines = s_raw.decode("utf-8", errors="replace").splitlines(
                                keepends=True
                            )
                            udiff = difflib.unified_diff(
                                h_lines,
                                s_lines,
                                fromfile=f"a/{rel_path}",
                                tofile=f"b/{rel_path}",
                            )
                            diff_text = "".join(udiff)

                    changes.append(
                        FileDiff(
                            rel_path=rel_path,
                            change_type=FileChangeType.MODIFIED,
                            is_binary=is_binary,
                            diff_text=diff_text,
                            old_size=st_h.st_size,
                            new_size=st_s.st_size,
                        )
                    )
            except OSError as e:
                logger.warning("Error comparing %s: %s", rel_path, e)

    return WorkspaceDiff(changes=changes)


def apply_changes(
    host_workspace: Path | str,
    shadow_root: Path | str,
    baseline_snapshot: dict[str, tuple[int, int, str]] | None = None,
) -> ApplyResult:
    """Apply verified changes from shadow workspace to host workspace.

    Guarantees:
    - Path traversal, symlink escapes, and .git tampering are rejected.
    - Concurrent modifications to the host workspace trigger ConflictError.
    - Staging backup ensures atomic execution with full automatic rollback on error.
    - Never leaves host files in a partially corrupted state.
    """
    host_ws = Path(host_workspace).resolve()
    shadow_ws = Path(shadow_root).resolve()

    if not host_ws.is_dir():
        raise ValueError(f"Host workspace is not an existing directory: {host_ws}")
    if not shadow_ws.is_dir():
        raise ValueError(f"Shadow workspace is not an existing directory: {shadow_ws}")

    diff = diff_workspaces(host_ws, shadow_ws)
    if not diff.has_changes():
        return ApplyResult(success=True, applied_files=[], message="No changes to apply.")

    # 1. Validation phase
    for change in diff.changes:
        # Validate path confinement
        try:
            target_path = resolve_safe_path(host_ws, change.rel_path, is_write=True)
        except PermissionError as pe:
            raise PermissionError(f"Apply rejected: {pe}") from pe

        if change.change_type in (FileChangeType.ADDED, FileChangeType.MODIFIED):
            src_file = shadow_ws / change.rel_path
            if src_file.is_symlink():
                is_safe, target_str, _is_git = classify_symlink(src_file, shadow_ws)
                if not is_safe:
                    raise PermissionError(
                        f"Apply rejected: Cannot apply unsafe symlink "
                        f"'{change.rel_path}' -> {target_str!r}"
                    )

    # 2. Conflict detection against baseline snapshot
    if baseline_snapshot:
        for change in diff.changes:
            target_path = host_ws / change.rel_path
            if change.change_type in (FileChangeType.MODIFIED, FileChangeType.DELETED):
                if change.rel_path in baseline_snapshot:
                    expected_size, _, expected_hash = baseline_snapshot[change.rel_path]
                    if not target_path.exists():
                        raise ConflictError(
                            f"Conflict: Host file '{change.rel_path}' was deleted externally."
                        )
                    current_size = target_path.stat().st_size
                    current_hash = compute_file_hash(target_path)
                    if current_size != expected_size or current_hash != expected_hash:
                        raise ConflictError(
                            f"Conflict: Host file '{change.rel_path}' was modified externally "
                            "after shadow workspace was seeded. Aborting apply."
                        )
            elif (
                change.change_type == FileChangeType.ADDED
                and target_path.exists()
                and change.rel_path not in baseline_snapshot
            ):
                raise ConflictError(
                    f"Conflict: File '{change.rel_path}' already exists in host repository."
                )

    # 3. Transactional Staging: backup affected host files
    backup_dir = Path(tempfile.mkdtemp(prefix="velix_apply_backup_"))
    applied_files: list[str] = []
    created_in_host: list[Path] = []
    backup_map: dict[str, tuple[Path, bool]] = {}  # rel_path -> (backup_path, was_link)

    try:
        # Stage backups for all modified and deleted files
        for change in diff.changes:
            target_path = host_ws / change.rel_path
            if target_path.exists() or target_path.is_symlink():
                backup_target = backup_dir / change.rel_path
                backup_target.parent.mkdir(parents=True, exist_ok=True)
                was_link = target_path.is_symlink()
                if was_link:
                    link_dest = os.readlink(target_path)
                    os.symlink(link_dest, backup_target)
                else:
                    shutil.copy2(target_path, backup_target)
                backup_map[change.rel_path] = (backup_target, was_link)

        # 4. Apply changes
        for change in diff.changes:
            target_path = host_ws / change.rel_path
            src_file = shadow_ws / change.rel_path

            if change.change_type == FileChangeType.DELETED:
                if target_path.is_symlink() or target_path.is_file():
                    target_path.unlink()
                elif target_path.is_dir():
                    shutil.rmtree(target_path)
                applied_files.append(change.rel_path)

            elif change.change_type in (FileChangeType.ADDED, FileChangeType.MODIFIED):
                target_path.parent.mkdir(parents=True, exist_ok=True)
                is_new = not target_path.exists() and not target_path.is_symlink()

                if src_file.is_symlink():
                    link_dest = os.readlink(src_file)
                    if target_path.exists() or target_path.is_symlink():
                        target_path.unlink()
                    os.symlink(link_dest, target_path)
                else:
                    # Atomic write via temporary file
                    tmp_target = target_path.with_name(f".velix_tmp_{target_path.name}")
                    try:
                        shutil.copy2(src_file, tmp_target)
                        os.replace(tmp_target, target_path)
                    finally:
                        if tmp_target.exists():
                            tmp_target.unlink()

                if is_new:
                    created_in_host.append(target_path)
                applied_files.append(change.rel_path)

    except Exception as exc:
        # 5. ROLLBACK on any failure
        logger.error("Apply failed, executing automatic rollback: %s", exc)

        # Remove newly created files
        for created in created_in_host:
            try:
                if created.is_symlink() or created.is_file():
                    created.unlink()
                elif created.is_dir():
                    shutil.rmtree(created)
            except OSError:
                pass

        # Restore all backed-up files to ensure complete recovery even on mid-step failures
        for rel_p, (backup_p, was_link) in backup_map.items():
            dest_p = host_ws / rel_p
            dest_p.parent.mkdir(parents=True, exist_ok=True)
            try:
                if was_link:
                    if dest_p.exists() or dest_p.is_symlink():
                        dest_p.unlink()
                    os.symlink(os.readlink(backup_p), str(dest_p))
                else:
                    shutil.copy2(backup_p, dest_p)
            except OSError as rb_err:
                logger.critical("Rollback failure for %s: %s", rel_p, rb_err)

        reliable_rmtree(backup_dir)
        raise ApplyFailedError(f"Apply failed: {exc}. All changes were rolled back.") from exc

    # 6. Cleanup backup staging on success
    reliable_rmtree(backup_dir)
    return ApplyResult(
        success=True,
        applied_files=applied_files,
        message=f"Successfully applied {len(applied_files)} change(s) to host repository.",
    )
