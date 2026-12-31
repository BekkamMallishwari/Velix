"""Bounded, fail-closed filesystem change tracking for an active workspace."""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from velix_agent.workspace.models import WorkspaceContext
from velix_agent.workspace.seeder import is_excluded_dir, is_excluded_file

DEFAULT_MAX_FILES: Final = 10_000
DEFAULT_MAX_FILE_SIZE: Final = 10 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES: Final = 100 * 1024 * 1024


@dataclass(frozen=True)
class FileState:
    """Safe metadata for one regular file; never contains file contents."""

    relative_path: str
    exists: bool
    size: int = 0
    content_hash: str | None = None
    mtime_ns: int | None = None
    mode: int | None = None


@dataclass
class WorkspaceSnapshot:
    files: dict[str, FileState] = field(default_factory=dict)
    complete: bool = True
    inspected_files: int = 0
    inspected_bytes: int = 0
    errors: tuple[str, ...] = ()


@dataclass
class ChangeReport:
    created_files: list[str] = field(default_factory=list)
    modified_files: list[str] = field(default_factory=list)
    deleted_files: list[str] = field(default_factory=list)
    unchanged_files: list[str] = field(default_factory=list)
    preexisting_modified_files: list[str] = field(default_factory=list)
    ownership_unresolved_files: list[str] = field(default_factory=list)
    change_tracking_complete: bool = True

    @property
    def change_summary(self) -> str:
        return (
            f"{len(self.created_files)} created, {len(self.modified_files)} modified, "
            f"{len(self.deleted_files)} deleted, {len(self.unchanged_files)} unchanged"
        )


class WorkspaceChangeTracker:
    """Take bounded snapshots and compare them without following symlinks."""

    def __init__(
        self,
        workspace: WorkspaceContext | Path | str,
        *,
        max_files: int = DEFAULT_MAX_FILES,
        max_file_size: int = DEFAULT_MAX_FILE_SIZE,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    ) -> None:
        self.root = (
            workspace.require_active()
            if isinstance(workspace, WorkspaceContext)
            else Path(workspace)
        )
        self.root = self.root.expanduser().resolve()
        self.max_files = max_files
        self.max_file_size = max_file_size
        self.max_total_bytes = max_total_bytes
        if max_files < 1 or max_file_size < 0 or max_total_bytes < 0:
            raise ValueError("tracking limits must be non-negative and max_files must be positive")
        if not self.root.is_dir():
            raise ValueError("workspace root must be an existing directory")

    def snapshot(self) -> WorkspaceSnapshot:
        files: dict[str, FileState] = {}
        errors: list[str] = []
        inspected_bytes = 0
        inspected_files = 0
        complete = True
        try:
            iterator = os.walk(self.root, topdown=True, followlinks=False)
            for directory, dirnames, filenames in iterator:
                dirnames[:] = sorted(d for d in dirnames if not is_excluded_dir(d))
                directory_path = Path(directory)
                for name in sorted(filenames):
                    rel = (directory_path / name).relative_to(self.root).as_posix()
                    if is_excluded_file(name):
                        continue
                    if inspected_files >= self.max_files:
                        errors.append("maximum file count exceeded")
                        complete = False
                        return WorkspaceSnapshot(
                            files, complete, inspected_files, inspected_bytes, tuple(errors)
                        )
                    path = directory_path / name
                    try:
                        info = path.lstat()
                        if not stat.S_ISREG(info.st_mode):
                            complete = False
                            errors.append(f"unsupported file type: {rel}")
                            continue
                        if info.st_size > self.max_file_size or (
                            inspected_bytes + info.st_size > self.max_total_bytes
                        ):
                            complete = False
                            errors.append(f"tracking size limit exceeded: {rel}")
                            continue
                        digest = hashlib.sha256()
                        with path.open("rb") as handle:
                            while chunk := handle.read(1024 * 1024):
                                digest.update(chunk)
                        # A second stat detects a concurrent replacement while hashing.
                        after = path.stat()
                        if after.st_size != info.st_size or after.st_mtime_ns != info.st_mtime_ns:
                            complete = False
                            errors.append(f"concurrent modification: {rel}")
                            continue
                        files[rel] = FileState(
                            rel,
                            True,
                            info.st_size,
                            digest.hexdigest(),
                            info.st_mtime_ns,
                            info.st_mode,
                        )
                        inspected_files += 1
                        inspected_bytes += info.st_size
                    except OSError:
                        complete = False
                        errors.append(f"unreadable file: {rel}")
        except OSError:
            complete = False
            errors.append("workspace traversal failed")
        return WorkspaceSnapshot(files, complete, inspected_files, inspected_bytes, tuple(errors))

    @staticmethod
    def compare(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> ChangeReport:
        report = ChangeReport(change_tracking_complete=before.complete and after.complete)
        for rel in sorted(set(before.files) | set(after.files)):
            old, new = before.files.get(rel), after.files.get(rel)
            if old is None:
                report.created_files.append(rel)
            elif new is None:
                report.deleted_files.append(rel)
            elif old.content_hash == new.content_hash and old.size == new.size:
                report.unchanged_files.append(rel)
            else:
                report.modified_files.append(rel)
        return report

    @staticmethod
    def compare_with_baseline(
        baseline: WorkspaceSnapshot, before: WorkspaceSnapshot, after: WorkspaceSnapshot
    ) -> ChangeReport:
        report = WorkspaceChangeTracker.compare(before, after)
        initial = WorkspaceChangeTracker.compare(baseline, before)
        preexisting = (
            set(initial.modified_files)
            | set(initial.created_files)
            | set(initial.deleted_files)
        )
        report.preexisting_modified_files = sorted(set(report.modified_files) & preexisting)
        report.modified_files = [p for p in report.modified_files if p not in preexisting]
        if not before.complete or not after.complete:
            report.ownership_unresolved_files = sorted(
                set(report.created_files + report.modified_files + report.deleted_files)
            )
        return report
