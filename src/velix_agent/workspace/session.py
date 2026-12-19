"""
Shadow Workspace Session context manager.

Manages creation, execution binding, and clean teardown of temporary shadow
workspaces. Ensures the host workspace is never modified during execution.
"""

from __future__ import annotations

import types
from collections.abc import Callable
from pathlib import Path

from velix_agent.core.logging import get_logger
from velix_agent.workspace.models import (
    ApplyResult,
    SeedingFailedError,
    SeedResult,
    WorkspaceContext,
    WorkspaceDiff,
)
from velix_agent.workspace.seeder import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_FILES,
    reliable_rmtree,
    seed_shadow,
)

logger = get_logger("workspace.session")


class ShadowWorkspaceManager:
    """Manages the lifecycle of a shadow workspace across interactive sessions and tasks."""

    def __init__(
        self,
        host_workspace: Path | str,
        *,
        max_files: int = DEFAULT_MAX_FILES,
        max_bytes: int = DEFAULT_MAX_BYTES,
        tmp_dir: Path | None = None,
    ) -> None:
        self.host_workspace = Path(host_workspace).resolve()
        self.max_files = max_files
        self.max_bytes = max_bytes
        self.tmp_dir = tmp_dir
        self.shadow_root: Path | None = None
        self.seed_result: SeedResult | None = None
        self.baseline_snapshot: dict[str, tuple[int, int, str]] = {}
        self.workspace_context: WorkspaceContext | None = None

    def bind_context(self, context: WorkspaceContext) -> None:
        self.workspace_context = context

    def is_active(self) -> bool:
        """Return True if a shadow workspace is currently active."""
        return self.shadow_root is not None and self.shadow_root.exists()

    def create_shadow(self) -> Path:
        """Create and seed a fresh shadow workspace, recording the baseline snapshot."""
        if self.is_active() and not self.discard():
            raise RuntimeError(
                f"Cannot create new shadow workspace: failed to remove existing "
                f"shadow at {self.shadow_root}"
            )

        self.seed_result = seed_shadow(
            self.host_workspace,
            max_files=self.max_files,
            max_bytes=self.max_bytes,
            tmp_dir=self.tmp_dir,
        )
        self.shadow_root = self.seed_result.shadow_root
        if not self.seed_result.ok():
            fatal = self.seed_result.fatal_errors
            if self.shadow_root and (self.shadow_root.exists() or self.shadow_root.is_symlink()):
                reliable_rmtree(self.shadow_root)
            self.shadow_root = None
            err_details = "; ".join(f"{e.rel_path}: {e.detail}" for e in fatal)
            raise SeedingFailedError(
                f"Shadow workspace seeding failed with fatal error(s): {err_details}",
                errors=fatal,
            )

        from velix_agent.workspace.reconciliation import snapshot_workspace

        self.baseline_snapshot = snapshot_workspace(self.host_workspace)
        logger.info("Shadow workspace created and seeded at: %s", self.shadow_root)
        return self.shadow_root

    def get_diff(self) -> WorkspaceDiff:
        """Return unified diff between host workspace and shadow workspace."""
        if not self.is_active() or self.shadow_root is None:
            return WorkspaceDiff()
        from velix_agent.workspace.reconciliation import diff_workspaces

        return diff_workspaces(self.host_workspace, self.shadow_root)

    def apply(self, confirm: bool = False) -> ApplyResult:
        """Apply shadow changes to host repository with validation,
        conflict detection, and rollback.
        """
        if not self.is_active() or self.shadow_root is None:
            raise ValueError("No active shadow workspace to apply.")
        if not confirm:
            raise ValueError("Confirmation required to apply changes to the host repository.")

        from velix_agent.workspace.reconciliation import apply_changes, snapshot_workspace

        res = apply_changes(
            self.host_workspace,
            self.shadow_root,
            baseline_snapshot=self.baseline_snapshot,
        )
        self.baseline_snapshot = snapshot_workspace(self.host_workspace)
        return res

    def discard(self) -> bool:
        """Safely destroy the shadow workspace, preserving the host repository untouched."""
        if (
            self.shadow_root is not None
            and (self.shadow_root.exists() or self.shadow_root.is_symlink())
        ):
            success = reliable_rmtree(self.shadow_root)
            if not success:
                logger.error("Failed to discard shadow workspace at %s", self.shadow_root)
                return False
            self.shadow_root = None
            self.seed_result = None
            self.baseline_snapshot.clear()
            if self.workspace_context is not None:
                self.workspace_context.invalidate()
            logger.info("Shadow workspace cleanly discarded.")
            return True
        self.shadow_root = None
        self.seed_result = None
        self.baseline_snapshot.clear()
        if self.workspace_context is not None:
            self.workspace_context.invalidate()
        return True


class ShadowWorkspaceSession:
    """
    Context manager for isolated agent execution inside a shadow copy of the workspace.

    On entry, seeds a fresh temporary copy of host_workspace.
    On exit (including errors or cancellation), cleans up the shadow copy.
    """

    def __init__(
        self,
        host_workspace: Path | str,
        *,
        max_files: int = DEFAULT_MAX_FILES,
        max_bytes: int = DEFAULT_MAX_BYTES,
        tmp_dir: Path | None = None,
        keep_on_success: bool = False,
        _pre_open_hook: Callable[[str], None] | None = None,
        _pre_chunk_hook: Callable[[str], None] | None = None,
    ) -> None:
        self.host_workspace = Path(host_workspace).resolve()
        self.max_files = max_files
        self.max_bytes = max_bytes
        self.tmp_dir = tmp_dir
        self.keep_on_success = keep_on_success
        self._pre_open_hook = _pre_open_hook
        self._pre_chunk_hook = _pre_chunk_hook

        self.seed_result: SeedResult | None = None
        self.shadow_root: Path | None = None

    def __enter__(self) -> Path:
        self.seed_result = seed_shadow(
            self.host_workspace,
            max_files=self.max_files,
            max_bytes=self.max_bytes,
            tmp_dir=self.tmp_dir,
            _pre_open_hook=self._pre_open_hook,
            _pre_chunk_hook=self._pre_chunk_hook,
        )
        self.shadow_root = self.seed_result.shadow_root
        if not self.seed_result.ok():
            fatal = self.seed_result.fatal_errors
            if self.shadow_root and self.shadow_root.exists():
                reliable_rmtree(self.shadow_root)
            self.shadow_root = None
            err_details = "; ".join(f"{e.rel_path}: {e.detail}" for e in fatal)
            raise SeedingFailedError(
                f"Shadow workspace seeding failed with fatal error(s): {err_details}",
                errors=fatal,
            )
        return self.shadow_root

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        if (
            self.shadow_root is not None
            and self.shadow_root.exists()
            and (exc_type is not None or not self.keep_on_success)
        ):
            success = reliable_rmtree(self.shadow_root)
            if not success:
                logger.error(
                    "Failed to cleanly remove shadow workspace at %s",
                    self.shadow_root,
                )
