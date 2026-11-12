"""Autonomous coding loop and self-correction pipeline."""

from __future__ import annotations

import platform
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from velix_agent.analysis.test_failure_parser import FailureAnalysis, parse_test_failures
from velix_agent.core.agent import Agent
from velix_agent.core.compaction import compact_context, needs_compaction
from velix_agent.core.logging import get_logger
from velix_agent.sandbox.result import UnsupportedPlatformError
from velix_agent.test_runner.models import TestRunResult
from velix_agent.test_runner.runner import DynamicTestRunner
from velix_agent.tools.registry import create_default_tool_registry
from velix_agent.workspace.models import WorkspaceDiff
from velix_agent.workspace.session import ShadowWorkspaceManager

logger = get_logger("core.self_correction")


@dataclass
class CorrectionAttempt:
    """Record of a single test run and subsequent correction attempt."""

    attempt_number: int
    test_result: TestRunResult
    failure_analysis: FailureAnalysis
    agent_response_summary: str
    duration: float


@dataclass
class SelfCorrectionResult:
    """Final outcome of the self-correction pipeline."""

    success: bool
    total_attempts: int
    attempts: list[CorrectionAttempt] = field(default_factory=list)
    final_test_result: TestRunResult | None = None
    stop_reason: str = "unknown"
    diff: WorkspaceDiff | None = None


class SelfCorrectionPipeline:
    """Orchestrates autonomous code editing, test execution, and bounded self-correction.

    All operations occur strictly inside an isolated shadow workspace.
    Modifications are never applied to the host repository automatically.
    """

    def __init__(
        self,
        agent: Agent,
        test_runner: DynamicTestRunner,
        shadow_manager: ShadowWorkspaceManager,
        max_attempts: int = 3,
        max_context_chars: int = 32_000,
    ) -> None:
        if platform.system().lower() == "linux":
            raise UnsupportedPlatformError("Linux is unsupported in VelixAgent.")

        self.agent = agent
        self.test_runner = test_runner
        self.shadow_manager = shadow_manager
        self.max_attempts = max(1, max_attempts)
        self.max_context_chars = max_context_chars

    def run(
        self,
        task_description: str,
        test_command: list[str] | str | None = None,
        on_progress: Callable[[str, str], None] | None = None,
    ) -> SelfCorrectionResult:
        """Execute the self-correction pipeline for a given task.

        Parameters
        ----------
        task_description:
            The coding task or change requested by the user.
        test_command:
            Optional explicit command to run tests. If None, detected automatically.
        on_progress:
            Optional callback receiving (phase, detail) for progress notifications.
        """
        def _notify(phase: str, detail: str) -> None:
            if on_progress:
                on_progress(phase, detail)

        # 1. Ensure shadow workspace is active
        if not self.shadow_manager.is_active() or self.shadow_manager.shadow_root is None:
            _notify("shadow", "Seeding disposable shadow workspace…")
            shadow_root = self.shadow_manager.create_shadow()
        else:
            shadow_root = self.shadow_manager.shadow_root

        assert shadow_root is not None

        # Bind agent tools and working directory to the shadow workspace
        self.agent.cwd = shadow_root
        self.test_runner.workspace_root = shadow_root
        sandbox_mgr = getattr(self.test_runner, "sandbox_manager", None)
        agent_mem = getattr(self.agent, "memory_manager", None)
        mem_store = getattr(agent_mem, "store", None) if agent_mem is not None else None
        self.agent.tool_registry = create_default_tool_registry(
            workspace_root=shadow_root,
            sandbox_manager=sandbox_mgr,
            memory_store=mem_store,
        )

        attempts_history: list[CorrectionAttempt] = []

        # 2. Execute initial coding task if provided
        if task_description.strip():
            _notify("coding", "Applying initial modifications in shadow workspace…")
            agent_res = self.agent.respond(task_description)
            if agent_res.status == "error":
                logger.error("Initial agent turn failed: %s", agent_res.error)
                diff = self.shadow_manager.get_diff()
                return SelfCorrectionResult(
                    success=False,
                    total_attempts=0,
                    stop_reason="initial_task_failed",
                    diff=diff,
                )

            # Compact context if initial prompt and tools exceeded threshold
            self._maybe_compact_context()

        # 3. Bounded correction loop
        for attempt in range(1, self.max_attempts + 1):
            _notify("testing", f"Running test suite (attempt {attempt}/{self.max_attempts})…")
            start_t = time.perf_counter()
            test_res = self.test_runner.run_tests(command=test_command)
            duration = time.perf_counter() - start_t

            if test_res.passed:
                logger.info("Tests passed successfully on attempt %d", attempt)
                _notify("passed", "Tests passed successfully!")
                diff = self.shadow_manager.get_diff()
                return SelfCorrectionResult(
                    success=True,
                    total_attempts=attempt,
                    attempts=attempts_history,
                    final_test_result=test_res,
                    stop_reason="tests_passed",
                    diff=diff,
                )

            # Analyze failures
            analysis = parse_test_failures(test_res.stdout, test_res.stderr, test_res.exit_code)
            logger.info(
                "Attempt %d failed with %d diagnosed failure(s)",
                attempt,
                len(analysis.failures),
            )

            # Record attempt
            attempt_rec = CorrectionAttempt(
                attempt_number=attempt,
                test_result=test_res,
                failure_analysis=analysis,
                agent_response_summary=test_res.summary,
                duration=duration,
            )
            attempts_history.append(attempt_rec)

            if attempt >= self.max_attempts:
                logger.warning("Max correction attempts (%d) exhausted", self.max_attempts)
                _notify("exhausted", f"Max correction attempts ({self.max_attempts}) reached.")
                diff = self.shadow_manager.get_diff()
                return SelfCorrectionResult(
                    success=False,
                    total_attempts=attempt,
                    attempts=attempts_history,
                    final_test_result=test_res,
                    stop_reason="max_retries_exhausted",
                    diff=diff,
                )

            # Prompt the agent with the diagnosis to self-correct
            _notify(
                "repairing",
                f"Self-correcting diagnosed failures (attempt {attempt + 1}/{self.max_attempts})…",
            )
            diagnostic_prompt = (
                f"Test execution failed (attempt {attempt}/{self.max_attempts}).\n\n"
                f"{analysis.to_agent_prompt()}\n\n"
                "Please fix the code in the workspace so that all tests pass."
            )
            repair_res = self.agent.respond(diagnostic_prompt)
            if repair_res.status == "error":
                logger.error("Agent self-correction turn failed: %s", repair_res.error)

            self._maybe_compact_context()

        # Fallback if loop ends
        diff = self.shadow_manager.get_diff()
        return SelfCorrectionResult(
            success=False,
            total_attempts=len(attempts_history),
            attempts=attempts_history,
            final_test_result=attempts_history[-1].test_result if attempts_history else None,
            stop_reason="max_retries_exhausted",
            diff=diff,
        )

    def _maybe_compact_context(self) -> None:
        """Trigger compaction on agent conversation context if size exceeds limit."""
        msgs = self.agent.session.context.get_messages()
        if needs_compaction(msgs, self.max_context_chars):
            compacted = compact_context(msgs, self.max_context_chars)
            self.agent.session.context.set_messages(compacted)
