"""Workspace package providing shadow isolation and safe file management."""

from velix_agent.workspace.models import (
    ApplyFailedError,
    ApplyResult,
    ConflictError,
    FileChangeType,
    FileDiff,
    SeedError,
    SeedErrorKind,
    SeedingFailedError,
    SeedLimitExceeded,
    SeedResult,
    WorkspaceContext,
    WorkspaceDiff,
)
from velix_agent.workspace.reconciliation import (
    apply_changes,
    compute_file_hash,
    diff_workspaces,
    snapshot_workspace,
)
from velix_agent.workspace.session import (
    ShadowWorkspaceManager,
    ShadowWorkspaceSession,
)

__all__ = [
    "ApplyFailedError",
    "ApplyResult",
    "ConflictError",
    "FileChangeType",
    "FileDiff",
    "SeedError",
    "SeedErrorKind",
    "SeedLimitExceeded",
    "SeedResult",
    "SeedingFailedError",
    "ShadowWorkspaceManager",
    "ShadowWorkspaceSession",
    "WorkspaceContext",
    "WorkspaceDiff",
    "apply_changes",
    "compute_file_hash",
    "diff_workspaces",
    "snapshot_workspace",
]
