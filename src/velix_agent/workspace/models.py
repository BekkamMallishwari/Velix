"""Workspace models and configuration for isolated shadow execution."""

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from velix_agent.core.errors import VelixError


class SeedErrorKind(StrEnum):
    """Classification of non-fatal errors or skips during seeding."""
    GIT_EXCLUDED = "git_excluded"
    PATH_EXCLUDED = "path_excluded"
    SYMLINK_ESCAPING = "symlink_escaping"
    SYMLINK_LOOP = "symlink_loop"
    SPECIAL_FILE = "special_file"
    READ_ERROR = "read_error"
    PATH_TRAVERSAL = "path_traversal"


@dataclass(frozen=True)
class WorkspaceContext:
    """Authoritative roots for one autonomous task.

    ``active_root`` is the only root permitted for autonomous inspection and
    execution.  The original root is retained solely for reconciliation.
    """

    original_root: Path
    active_root: Path
    lifecycle: str = "active"

    def __post_init__(self) -> None:
        original = self.original_root.expanduser().resolve()
        active = self.active_root.expanduser().resolve()
        if not original.is_dir() or not active.is_dir():
            raise ValueError("Workspace context roots must be existing directories")
        if self.lifecycle != "host" and original == active:
            raise ValueError("Shadow workspace roots must be distinct directories")
        object.__setattr__(self, "original_root", original)
        object.__setattr__(self, "active_root", active)

    @classmethod
    def from_shadow(cls, original_root: Path | str, shadow_root: Path | str) -> "WorkspaceContext":
        return cls(Path(original_root), Path(shadow_root))

    def require_active(self) -> Path:
        """Return the active root or fail closed if its lifecycle ended."""
        if self.lifecycle not in ("active", "host") or not self.active_root.is_dir():
            raise ValueError("Active workspace is missing or no longer valid")
        return self.active_root

    def invalidate(self) -> None:
        """End execution access after discard or another lifecycle transition."""
        object.__setattr__(self, "lifecycle", "discarded")


FATAL_ERROR_KINDS: set[SeedErrorKind] = {
    SeedErrorKind.READ_ERROR,
    SeedErrorKind.PATH_TRAVERSAL,
    SeedErrorKind.SYMLINK_LOOP,
}


@dataclass
class SeedError:
    """Records a skipped or problematic path during seeding."""
    rel_path: str
    kind: SeedErrorKind
    detail: str = ""


@dataclass
class SeedResult:
    """Returned on seeding completion."""
    shadow_root: Path
    files_copied: int = 0
    bytes_copied: int = 0
    dirs_created: int = 0
    symlinks_copied: int = 0
    errors: list[SeedError] = field(default_factory=list)

    @property
    def fatal_errors(self) -> list[SeedError]:
        """Errors that indicate an incomplete or compromised shadow workspace."""
        return [e for e in self.errors if e.kind in FATAL_ERROR_KINDS]

    def ok(self) -> bool:
        """Return True if no fatal errors occurred during seeding."""
        return len(self.fatal_errors) == 0


class SeedLimitExceeded(RuntimeError):
    """Raised when max_files or max_bytes is exceeded during seeding."""


class SeedingFailedError(VelixError):
    """Raised when shadow workspace seeding encounters fatal errors."""

    def __init__(self, message: str, errors: list[SeedError] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or []


class FileChangeType(StrEnum):
    """Type of file modification between original and shadow workspace."""
    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"


@dataclass
class FileDiff:
    """Diff information for a single changed file."""
    rel_path: str
    change_type: FileChangeType
    is_binary: bool = False
    diff_text: str = ""
    old_size: int = 0
    new_size: int = 0


@dataclass
class WorkspaceDiff:
    """Collection of diffs across all modified files in a workspace."""
    changes: list[FileDiff] = field(default_factory=list)

    @property
    def added_count(self) -> int:
        return sum(1 for c in self.changes if c.change_type == FileChangeType.ADDED)

    @property
    def modified_count(self) -> int:
        return sum(1 for c in self.changes if c.change_type == FileChangeType.MODIFIED)

    @property
    def deleted_count(self) -> int:
        return sum(1 for c in self.changes if c.change_type == FileChangeType.DELETED)

    def has_changes(self) -> bool:
        return len(self.changes) > 0

    def summary(self) -> str:
        parts: list[str] = []
        if self.added_count:
            parts.append(f"+{self.added_count} added")
        if self.modified_count:
            parts.append(f"~{self.modified_count} modified")
        if self.deleted_count:
            parts.append(f"-{self.deleted_count} deleted")
        return ", ".join(parts) if parts else "No changes"


@dataclass
class ApplyResult:
    """Outcome of applying shadow changes to host repository."""
    success: bool
    applied_files: list[str] = field(default_factory=list)
    rolled_back: bool = False
    error: str | None = None
    message: str = ""


class ConflictError(VelixError):
    """Raised when host files were modified concurrently preventing safe apply."""


class ApplyFailedError(VelixError):
    """Raised when change application failed and was rolled back."""
