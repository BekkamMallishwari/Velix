"""Top-level autonomous application loop."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import replace

from velix_agent.core.agent import Agent
from velix_agent.core.coding_agent import CodingAgent
from velix_agent.core.logging import get_logger
from velix_agent.orchestrator.controller import OrchestratorController
from velix_agent.orchestrator.models import OrchestratorState
from velix_agent.planning.planner import TaskPlanner

logger = get_logger("application")

# ---------------------------------------------------------------------------
# Progress callback type
# ---------------------------------------------------------------------------

# The callback receives (phase, detail) where:
#   phase  - a short machine-readable label, e.g. "planning", "step", "done"
#   detail - a human-readable description, e.g. "Analyzing task..."
ProgressCallback = Callable[[str, str], None]


class AutonomousCodingLoop:
    """The main application entrypoint connecting planner, orchestrator, and execution."""

    def __init__(
        self,
        agent: Agent,
        planner: TaskPlanner,
    ) -> None:
        self.agent = agent
        self.planner = planner
        self._recovery_required = False
        self._retained_execution_diagnostic: dict[str, str] | None = None
        self._active_controller: OrchestratorController | None = None
        self._run_admission = threading.Lock()

    @property
    def recovery_required(self) -> bool:
        """Whether an unresolved execution blocks reuse of this loop."""
        return self._recovery_required

    @property
    def retained_execution_diagnostic(self) -> dict[str, str] | None:
        """Return safe diagnostics for an execution retained for recovery."""
        return (
            dict(self._retained_execution_diagnostic)
            if self._retained_execution_diagnostic is not None
            else None
        )

    def run(
        self,
        user_request: str,
        on_progress: ProgressCallback | None = None,
    ) -> OrchestratorState:
        """Run the loop, managing the optional disposable shadow workspace."""
        if not self._run_admission.acquire(blocking=False):
            raise RuntimeError("AutonomousCodingLoop is already running.")
        try:
            if self._recovery_required:
                raise RuntimeError(
                    "AutonomousCodingLoop cannot be reused: a prior execution "
                    "did not confirm termination and requires recovery."
                )
            self._active_controller = None
            config = getattr(self.agent, "config", None)
            if config is None or not config.use_shadow_workspace:
                return self._run(user_request, on_progress)

            from velix_agent.tools.registry import create_default_tool_registry
            from velix_agent.workspace.session import ShadowWorkspaceManager

            original_cwd = self.agent.cwd
            original_registry = self.agent.tool_registry
            shadow_manager = getattr(self.planner, "shadow_manager", None)
            if shadow_manager is None:
                shadow_manager = ShadowWorkspaceManager(original_cwd)
            shadow_root = shadow_manager.create_shadow()
            original_workspace_context = getattr(self.planner, "workspace_context", None)
            context_applied = False
            cwd_applied = False
            registry_applied = False
            shadow_registry = None
            try:
                if original_workspace_context is None:
                    from velix_agent.workspace.models import WorkspaceContext

                    workspace_context = WorkspaceContext(
                        original_root=original_cwd,
                        active_root=shadow_root,
                        lifecycle="active",
                    )
                else:
                    workspace_context = replace(
                        original_workspace_context,
                        active_root=shadow_root,
                        lifecycle="active",
                    )
                context_applied = True
                self.planner.workspace_context = workspace_context
                cwd_applied = True
                self.agent.cwd = shadow_root
                shadow_registry = create_default_tool_registry(
                    shadow_root, sandbox_manager=self.planner.sandbox_manager
                )
                registry_applied = True
                self.agent.tool_registry = shadow_registry
                return self._run(user_request, on_progress)
            finally:
                controller = getattr(self, "_active_controller", None)
                cleanup_errors: list[BaseException] = []
                try:
                    cancellation_context = getattr(controller, "cancellation_context", None)
                    termination_safe = not self._recovery_required and (
                        controller is None
                        or cancellation_context is None
                        or (
                            cancellation_context.termination_confirmed
                            or not cancellation_context.has_active_execution
                        )
                    )
                except BaseException as exc:
                    termination_safe = False
                    cleanup_errors.append(exc)
                if termination_safe:
                    if cwd_applied:
                        try:
                            self.agent.cwd = original_cwd
                        except BaseException as exc:
                            cleanup_errors.append(exc)
                    if registry_applied:
                        try:
                            self.agent.tool_registry = original_registry
                        except BaseException as exc:
                            cleanup_errors.append(exc)
                    if context_applied:
                        try:
                            self.planner.workspace_context = original_workspace_context
                        except BaseException as exc:
                            cleanup_errors.append(exc)

                    # The controller is another owner of the workspace context.
                    # Its executor uses the agent, and its test runner may retain
                    # the active root directly.  Release those references before
                    # considering the shadow disposable.
                    if controller is not None:
                        try:
                            controller.workspace_context = original_workspace_context
                        except BaseException as exc:
                            cleanup_errors.append(exc)
                        if hasattr(controller, "test_runner"):
                            try:
                                controller.test_runner = None
                            except BaseException as exc:
                                cleanup_errors.append(exc)

                    try:
                        still_references_shadow = self._retains_shadow_workspace(
                            shadow_root, shadow_registry, controller
                        )
                    except BaseException as exc:
                        still_references_shadow = True
                        cleanup_errors.append(exc)
                    if not cleanup_errors and not still_references_shadow:
                        try:
                            shadow_manager.discard()
                        except BaseException as exc:
                            cleanup_errors.append(exc)
                    else:
                        cleanup_errors.append(
                            RuntimeError(
                                "Shadow workspace remains referenced; cleanup was not safe."
                            )
                        )
                else:
                    logger.error(
                        "Preserving shadow workspace because execution termination "
                        "was not confirmed."
                    )
                if cleanup_errors:
                    if not self._exception_in_flight():
                        raise RuntimeError("Shadow workspace cleanup failed.")
                    logger.error("Shadow workspace cleanup failed after an earlier exception.")
        finally:
            self._run_admission.release()

    def _retains_shadow_workspace(
        self,
        shadow_root: object,
        shadow_registry: object,
        controller: object | None,
    ) -> bool:
        """Check all live application-owned bindings before discarding a shadow."""
        if self.agent.cwd == shadow_root or (
            shadow_registry is not None and self.agent.tool_registry is shadow_registry
        ):
            return True
        for owner in (self.planner, controller):
            if owner is None:
                continue
            context = getattr(owner, "workspace_context", None)
            if getattr(context, "active_root", None) == shadow_root:
                return True
            executor = getattr(owner, "executor", None)
            executor_agent = getattr(executor, "agent", None)
            if executor_agent is not None and (
                getattr(executor_agent, "cwd", None) == shadow_root
                or (
                    shadow_registry is not None
                    and getattr(executor_agent, "tool_registry", None) is shadow_registry
                )
            ):
                return True
            test_runner = getattr(owner, "test_runner", None)
            if getattr(test_runner, "workspace_root", None) == shadow_root:
                return True
        return False

    @staticmethod
    def _exception_in_flight() -> bool:
        """Return whether teardown is running while another exception unwinds."""
        import sys

        return sys.exc_info()[1] is not None

    def _run(
        self,
        user_request: str,
        on_progress: ProgressCallback | None = None,
    ) -> OrchestratorState:
        """Run the autonomous loop for the given request.

        Parameters
        ----------
        user_request:
            The user's coding task.
        on_progress:
            Optional callback fired at each major phase so the CLI
            can update a spinner or progress display.
        """

        def _notify(phase: str, detail: str) -> None:
            if on_progress is not None:
                on_progress(phase, detail)

        logger.info("Starting autonomous loop for request.")

        # 1. Create a plan
        _notify("planning", "Analyzing task…")
        try:
            plan = self.planner.create_plan(user_request)
        except Exception as e:
            logger.error("Planning failed: %s", e)
            _notify("error", f"Planning failed: {e}")
            return OrchestratorState.FAILED

        total_steps = len(plan.steps)
        _notify("planned", f"Created plan with {total_steps} step(s)")

        # 2. Setup Step Executor
        executor: CodingAgent

        # 3. Setup Orchestrator
        from velix_agent.orchestrator.models import ExecutionLimits

        limits = ExecutionLimits(
            max_total_attempts=25, max_tool_invocations=50, max_time_seconds=900
        )

        workspace_context = getattr(self.planner, "workspace_context", None)
        if workspace_context is None:
            from velix_agent.workspace.models import WorkspaceContext

            workspace_context = WorkspaceContext(
                original_root=self.agent.cwd,
                active_root=self.agent.cwd,
                lifecycle="host",
            )

        executor = CodingAgent(self.agent, workspace_context=workspace_context)

        test_runner = None
        if self.planner.sandbox_manager is not None:
            from velix_agent.test_runner.runner import DynamicTestRunner

            test_runner = DynamicTestRunner(
                sandbox_manager=self.planner.sandbox_manager,
                workspace_root=workspace_context.require_active(),
            )

        controller = OrchestratorController(
            plan=plan,
            executor=executor,
            runtime_manager=self.planner.runtime_manager,
            sandbox_manager=self.planner.sandbox_manager,
            limits=limits,
            workspace_context=workspace_context,
            test_runner=test_runner,
        )
        self._active_controller = controller
        controller.propagate_executor_exceptions = bool(
            getattr(self.agent.config, "use_shadow_workspace", False)
        )
        cancellation_context = getattr(controller, "cancellation_context", None)
        if cancellation_context is not None:
            executor.cancellation = cancellation_context

        # 4. Run loop (with optional shadow workspace isolation)
        logger.info("Starting Orchestrator run.")

        def _step_observer() -> None:
            """Called after each controller.step() to fire progress."""
            ctx = controller.context
            completed = len(ctx.completed_steps)
            current = ctx.current_step_id
            state = ctx.orchestrator_state

            if state == OrchestratorState.EXECUTING and current:
                # Find the step title for a friendlier message
                title = current
                for s in plan.steps:
                    if s.step_id == current:
                        title = s.title
                        break
                _notify("step", f"Step {completed + 1}/{total_steps}: {title}")
            elif state == OrchestratorState.RETRYING and current:
                attempt = ctx.step_attempts.get(current, 1)
                _notify("retry", f"Retrying step (attempt {attempt})…")

        try:
            workspace_context.require_active()
        except (AttributeError, ValueError) as exc:
            logger.error("Execution stopped: active workspace unavailable: %s", exc)
            return OrchestratorState.FAILED
        try:
            self._run_controller(controller, _step_observer)
        except BaseException:
            # A controller exception interrupts normal terminal-state handling.
            # Ownership, rather than the controller's possibly stale state, is
            # the source of truth for whether the shadow must be retained.
            cancellation_context = getattr(controller, "cancellation_context", None)
            if cancellation_context is not None and (
                cancellation_context.has_active_execution
                and not cancellation_context.termination_confirmed
            ):
                self._record_recovery(controller, workspace_context)
            raise

        final_state = controller.context.orchestrator_state
        if final_state == OrchestratorState.CANCELLATION_FAILED:
            self._record_recovery(controller, workspace_context)
            logger.error(
                "Execution termination was not confirmed; recovery is required "
                "before reusing the autonomous loop."
            )
        logger.info("Orchestrator finished with state: %s", final_state)
        _notify("done", f"Finished: {final_state}")
        return final_state

    def _record_recovery(
        self, controller: OrchestratorController, workspace_context: object
    ) -> None:
        """Retain exact ownership diagnostics until termination is confirmed."""
        active_root = getattr(workspace_context, "active_root", self.agent.cwd)
        original_root = getattr(workspace_context, "original_root", self.agent.cwd)
        self._recovery_required = True
        self._retained_execution_diagnostic = {
            "controller_id": controller.context.plan_id,
            "workspace_root": str(active_root),
            "original_workspace_root": str(original_root),
            "reason": "Execution termination was not confirmed.",
            "lifecycle": "recovery_required",
        }

    @staticmethod
    def _run_controller(
        controller: OrchestratorController,
        step_observer: Callable[[], None],
    ) -> None:
        """Run the orchestrator loop, calling *step_observer* after each step."""
        while controller.context.orchestrator_state not in (
            OrchestratorState.FAILED,
            OrchestratorState.BLOCKED,
            OrchestratorState.COMPLETED,
            OrchestratorState.CANCELLED,
            OrchestratorState.CANCELLATION_FAILED,
        ):
            step_observer()
            controller.step()
