"""Application runtime for VelixAgent.

The Runtime is the single integration point that holds resolved
application state and shared resources.  The CLI and REPL receive
a Runtime rather than creating their own dependencies.

Phase 1 keeps Runtime intentionally minimal.  Future phases will
attach the model gateway, tool registry, planner, executor, memory
engine, etc.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from velix_agent.core.application import AutonomousCodingLoop
    from velix_agent.planning.planner import TaskPlanner
    from velix_agent.workspace.models import WorkspaceContext
    from velix_agent.workspace.session import ShadowWorkspaceManager

from rich.console import Console

from velix_agent.core.agent import Agent
from velix_agent.core.config import VelixConfig
from velix_agent.core.logging import setup_logging
from velix_agent.core.session import Session


@dataclass(slots=True)
class Runtime:
    """Application-level runtime state."""

    config: VelixConfig
    console: Console = field(default_factory=Console)
    session: Session = field(default_factory=Session.create)
    workspace_root: Path | str | None = None
    agent: Agent = field(init=False)
    # Adding TYPE_CHECKING annotations to avoid top-level cyclic imports
    planner: TaskPlanner = field(init=False)
    app_loop: AutonomousCodingLoop = field(init=False)
    shadow_manager: ShadowWorkspaceManager = field(init=False)
    workspace_context: WorkspaceContext = field(init=False)

    def __post_init__(self) -> None:
        if self.workspace_root is None:
            self.workspace_root = Path(os.getcwd()).resolve()
        else:
            self.workspace_root = Path(self.workspace_root).resolve()
        workspace_root = self.workspace_root

        from velix_agent.workspace.session import ShadowWorkspaceManager

        self.shadow_manager = ShadowWorkspaceManager(
            self.workspace_root,
            max_files=self.config.shadow_max_files,
            max_bytes=self.config.shadow_max_bytes,
        )
        if self.config.use_shadow_workspace:
            workspace_root = self.shadow_manager.create_shadow()

        from velix_agent.workspace.models import WorkspaceContext
        self.workspace_context = WorkspaceContext(
            original_root=self.workspace_root,
            active_root=workspace_root,
            lifecycle="active" if self.config.use_shadow_workspace else "host",
        )
        self.shadow_manager.bind_context(self.workspace_context)

        from velix_agent.providers.factory import get_provider
        from velix_agent.sandbox.manager import SandboxManager
        from velix_agent.tools.edit_file import EditFileTool
        from velix_agent.tools.list_directory import ListDirectoryTool
        from velix_agent.tools.read_file import ReadFileTool
        from velix_agent.tools.registry import ToolRegistry
        from velix_agent.tools.run_command import RunCommandTool
        from velix_agent.tools.search_files import SearchFilesTool
        from velix_agent.tools.write_file import WriteFileTool

        provider = get_provider(self.config)

        tool_registry = ToolRegistry()

        tool_registry.register(ReadFileTool(workspace_root=workspace_root))
        tool_registry.register(WriteFileTool(workspace_root=workspace_root))
        tool_registry.register(EditFileTool(workspace_root=workspace_root))
        tool_registry.register(ListDirectoryTool(workspace_root=workspace_root))
        tool_registry.register(SearchFilesTool(workspace_root=workspace_root))

        sandbox = SandboxManager()
        tool_registry.register(RunCommandTool(sandbox=sandbox, workspace_root=workspace_root))

        memory_manager = None
        if self.config.enable_memory:
            try:
                from velix_agent.memory.store import MemoryManager
                from velix_agent.tools.delete_memory import DeleteMemoryTool
                from velix_agent.tools.search_memory import SearchMemoryTool
                from velix_agent.tools.store_memory import StoreMemoryTool

                memory_manager = MemoryManager(workspace_root=workspace_root)
                tool_registry.register(StoreMemoryTool(memory_manager=memory_manager))
                tool_registry.register(SearchMemoryTool(memory_manager=memory_manager))
                tool_registry.register(DeleteMemoryTool(memory_manager=memory_manager))
            except Exception as e:
                # Log but do not crash
                import logging

                logging.getLogger("runtime").warning("Failed to initialize memory tools: %s", e)

        self.agent = Agent(
            self.session,
            provider,
            tool_registry=tool_registry,
            config=self.config,
            memory_manager=memory_manager,
        )
        self.agent.cwd = workspace_root

        from velix_agent.core.application import AutonomousCodingLoop
        from velix_agent.planning.planner import TaskPlanner
        from velix_agent.runtime.manager import RuntimeManager

        runtime_manager = RuntimeManager()

        self.planner = TaskPlanner(
            provider=provider,
            memory_manager=memory_manager,
            runtime_manager=runtime_manager,
            sandbox_manager=sandbox,
            workspace_context=self.workspace_context,
        )

        self.app_loop = AutonomousCodingLoop(
            agent=self.agent,
            planner=self.planner,
        )

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)
        if name == "workspace_root" and value is not None:
            try:
                if hasattr(self, "shadow_manager") and self.shadow_manager is not None:
                    self.shadow_manager.host_workspace = Path(value).resolve()
                if hasattr(self, "workspace_context"):
                    root = Path(value).resolve()
                    object.__setattr__(self.workspace_context, "original_root", root)
                    if self.workspace_context.lifecycle == "host":
                        object.__setattr__(self.workspace_context, "active_root", root)
            except Exception:
                pass

    @property
    def debug(self) -> bool:
        """Convenience accessor for debug mode."""
        return self.config.debug

    @classmethod
    def create(
        cls,
        *,
        debug: bool | None = None,
        console: Console | None = None,
    ) -> Runtime:
        """Build a Runtime from environment / defaults with optional CLI overrides.

        Parameters
        ----------
        debug:
            If provided, overrides the ``VELIX_DEBUG`` env / default value.
        console:
            If provided, uses this Rich Console instead of creating one.
        """
        config = VelixConfig()

        # CLI-level overrides take highest precedence.
        if debug is not None:
            config = config.model_copy(update={"debug": debug})
            if debug:
                config = config.model_copy(update={"log_level": "DEBUG"})

        setup_logging(level=config.log_level, debug=config.debug)

        return cls(
            config=config,
            console=console or Console(),
        )
