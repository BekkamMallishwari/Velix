"""Orchestrator controller layer."""

from threading import Lock, RLock
from typing import Any, ClassVar, Protocol
from uuid import uuid4

from velix_agent.analysis.models import AnalysisResult, ResultClassification
from velix_agent.core.cancellation import CancellationContext
from velix_agent.orchestrator.models import (
    OrchestratorContext,
    OrchestratorState,
    StepExecutionResult,
)
from velix_agent.orchestrator.verification import (
    EvidenceVerifier,
    StepVerifier,
    VerificationResult,
    VerificationStatus,
)
from velix_agent.planning.models import StepStatus, TaskPlan, TaskStep
from velix_agent.providers.serialization import provider_safe_retry_context
from velix_agent.runtime.manager import RuntimeManager
from velix_agent.sandbox.manager import SandboxManager
from velix_agent.workspace.models import WorkspaceContext


class StepExecutor(Protocol):
    def execute_step(self, step: TaskStep, budget: Any | None = None) -> StepExecutionResult: ...


class OrchestratorController:
    CANCELLATION_GRACE_SECONDS = 2.0
    _LEGAL_TRANSITIONS: ClassVar[dict[OrchestratorState, set[OrchestratorState]]] = {
        OrchestratorState.IDLE: {
            OrchestratorState.PLANNING,
            OrchestratorState.READY,
            OrchestratorState.CANCELLED,
        },
        OrchestratorState.PLANNING: {
            OrchestratorState.READY,
            OrchestratorState.FAILED,
            OrchestratorState.CANCELLED,
        },
        OrchestratorState.READY: {
            OrchestratorState.EXECUTING,
            OrchestratorState.BLOCKED,
            OrchestratorState.FAILED,
            OrchestratorState.COMPLETED,
            OrchestratorState.CANCELLED,
        },
        OrchestratorState.EXECUTING: {
            OrchestratorState.ANALYZING,
            OrchestratorState.FAILED,
            OrchestratorState.CANCELLED,
            OrchestratorState.CANCELLING,
            OrchestratorState.CANCELLATION_FAILED,
        },
        OrchestratorState.ANALYZING: {
            OrchestratorState.READY,
            OrchestratorState.RETRYING,
            OrchestratorState.BLOCKED,
            OrchestratorState.FAILED,
            OrchestratorState.COMPLETED,
            OrchestratorState.CANCELLED,
            OrchestratorState.CANCELLATION_FAILED,
        },
        OrchestratorState.RETRYING: {
            OrchestratorState.READY,
            OrchestratorState.EXECUTING,
            OrchestratorState.FAILED,
            OrchestratorState.CANCELLED,
            OrchestratorState.CANCELLATION_FAILED,
        },
        OrchestratorState.BLOCKED: set(),
        OrchestratorState.COMPLETED: set(),
        OrchestratorState.FAILED: set(),
        OrchestratorState.CANCELLED: set(),
        OrchestratorState.CANCELLING: {
            OrchestratorState.CANCELLED,
            OrchestratorState.CANCELLATION_FAILED,
        },
        OrchestratorState.CANCELLATION_FAILED: {OrchestratorState.CANCELLED},
    }

    def __init__(
        self,
        plan: TaskPlan,
        executor: StepExecutor,
        runtime_manager: RuntimeManager | None = None,
        sandbox_manager: SandboxManager | None = None,
        max_step_retries: int = 2,
        limits: Any | None = None,
        workspace_context: WorkspaceContext | None = None,
        verifier: StepVerifier | None = None,
        test_runner: Any | None = None,
    ) -> None:
        self.plan = plan
        self.executor = executor
        self.runtime_manager = runtime_manager
        self.sandbox_manager = sandbox_manager
        self.propagate_executor_exceptions = False
        self.max_step_retries = max_step_retries
        self.context = OrchestratorContext(
            plan_id=f"execution-{uuid4().hex}", orchestrator_state=OrchestratorState.READY
        )
        self._lock = RLock()
        self._step_admission = Lock()
        self.cancellation_context = CancellationContext()
        self._cancellation = self.cancellation_context.event

        if limits is None:
            from velix_agent.orchestrator.models import ExecutionLimits

            limits = ExecutionLimits()
        self.limits = limits
        self.workspace_context = workspace_context
        self.verifier = verifier or EvidenceVerifier(
            workspace_context, test_runner, self._cancellation
        )

        from velix_agent.core.protections import ExecutionBudget

        self.budget = ExecutionBudget(
            max_tool_invocations=self.limits.max_tool_invocations,
            max_time_seconds=self.limits.max_time_seconds,
        )
        self.context.start_time = self.budget.start_time

    def _transition_to(self, state: OrchestratorState) -> None:
        """Apply a validated orchestrator state transition."""
        with self._lock:
            if self._is_cancelled() and state not in (
                OrchestratorState.CANCELLED,
                OrchestratorState.CANCELLING,
                OrchestratorState.CANCELLATION_FAILED,
            ):
                return
            current = self.context.orchestrator_state
            if current == state:
                return
            if state not in self._LEGAL_TRANSITIONS[current]:
                raise ValueError(f"Invalid orchestrator transition: {current} -> {state}")
            if state in self._terminal_states():
                self.validate_invariants(require_terminal=True)
            self.context.orchestrator_state = state

    @staticmethod
    def _terminal_states() -> set[OrchestratorState]:
        return {
            OrchestratorState.BLOCKED,
            OrchestratorState.COMPLETED,
            OrchestratorState.FAILED,
            OrchestratorState.CANCELLED,
        }

    def validate_invariants(self, require_terminal: bool = False) -> None:
        """Validate step status/index invariants and active-step ownership.

        ``CANCELLATION_FAILED`` is intentionally not a normal terminal state:
        it may retain one ``IN_PROGRESS`` step and its ``current_step_id`` while
        termination ownership is unresolved.  All other terminal states must
        have no active step when ``require_terminal`` is true.
        """
        with self._lock:
            steps = {step.step_id: step for step in self.plan.steps}
            if len(steps) != len(self.plan.steps):
                raise ValueError("Task plan contains duplicate step IDs")

            lists = (
                self.context.completed_steps,
                self.context.failed_steps,
                self.context.blocked_steps,
            )
            seen: set[str] = set()
            for ids in lists:
                if len(ids) != len(set(ids)) or any(step_id not in steps for step_id in ids):
                    raise ValueError("Step bookkeeping contains invalid IDs")
                if seen.intersection(ids):
                    raise ValueError("Step appears in multiple bookkeeping lists")
                seen.update(ids)

            for status, ids in (
                (StepStatus.COMPLETED, self.context.completed_steps),
                (StepStatus.FAILED, self.context.failed_steps),
                (StepStatus.BLOCKED, self.context.blocked_steps),
            ):
                actual = {step_id for step_id, step in steps.items() if step.status == status}
                if actual != set(ids):
                    raise ValueError(f"Bookkeeping does not match {status} step statuses")

            in_progress = [
                step.step_id
                for step in steps.values()
                if step.status == StepStatus.IN_PROGRESS
            ]
            if self.context.current_step_id not in (None, *in_progress):
                raise ValueError("current_step_id does not identify an IN_PROGRESS step")
            if len(in_progress) > 1 or (
                in_progress and self.context.current_step_id != in_progress[0]
            ):
                raise ValueError("Exactly one active step must match current_step_id")
            if require_terminal and (in_progress or self.context.current_step_id is not None):
                raise ValueError("Terminal orchestrator state retains an active step")

            if (
                self.context.orchestrator_state == OrchestratorState.CANCELLATION_FAILED
                and self.context.current_step_id is not None
                and not in_progress
            ):
                raise ValueError("Unresolved cancellation must retain an active step")

    def cancel(self) -> None:
        """Cancel execution of the plan."""
        self.cancellation_context.cancel()
        termination_confirmed = self.cancellation_context.termination_confirmed
        if self.cancellation_context.has_active_execution and not termination_confirmed:
            termination_confirmed = self.cancellation_context.wait_for_termination(
                self.CANCELLATION_GRACE_SECONDS
            )
        with self._lock:
            if self.context.orchestrator_state in (
                OrchestratorState.COMPLETED,
                OrchestratorState.FAILED,
                OrchestratorState.BLOCKED,
                OrchestratorState.CANCELLED,
            ):
                return
            active_id = self.context.current_step_id
            if termination_confirmed or not self.cancellation_context.has_active_execution:
                if active_id:
                    for step in self.plan.steps:
                        if step.step_id == active_id:
                            step.transition_to(StepStatus.CANCELLED)
                            break
                self.context.current_step_id = None
                self._transition_to(OrchestratorState.CANCELLED)
            else:
                # Keep the active step and current_step_id as ownership
                # evidence: the executor may still be running.
                self._transition_to(OrchestratorState.CANCELLATION_FAILED)

    def _is_cancelled(self) -> bool:
        return self._cancellation.is_set()

    def _stop_if_cancelled(self) -> bool:
        if self._is_cancelled():
            self.cancel()
            return True
        return False

    def get_next_step(self) -> TaskStep | None:
        """Determine the next step to execute based on dependencies and completion state."""
        if self.context.orchestrator_state in (
            OrchestratorState.FAILED,
            OrchestratorState.BLOCKED,
            OrchestratorState.COMPLETED,
            OrchestratorState.CANCELLED,
            OrchestratorState.CANCELLING,
            OrchestratorState.CANCELLATION_FAILED,
        ):
            return None

        completed_set = set(self.context.completed_steps)
        for step in self.plan.steps:
            if step.step_id in completed_set:
                continue
            if (
                step.step_id in self.context.failed_steps
                or step.step_id in self.context.blocked_steps
                or step.status
                in (
                    StepStatus.COMPLETED,
                    StepStatus.FAILED,
                    StepStatus.BLOCKED,
                    StepStatus.CANCELLED,
                )
            ):
                continue

            can_run = True
            for dep in step.dependencies:
                if dep not in completed_set:
                    can_run = False
                    break

            if can_run:
                if self._check_capabilities(step):
                    return step
                else:
                    self._block_step(step)
                    return None
        return None

    def _check_capabilities(self, step: TaskStep) -> bool:
        if not step.required_capabilities:
            return True

        available = set()

        if self.runtime_manager:
            if self.workspace_context is None:
                return False
            runtimes = self.runtime_manager.detect_all(
                workspace_root=self.workspace_context.require_active()
            )
            for name, info in runtimes.items():
                if info.status.value == "SUPPORTED":
                    available.add(name.lower())

        if self.sandbox_manager:
            caps = self.sandbox_manager.get_capabilities()
            for name, status in caps.as_dict().items():
                if status.usable:
                    available.add(name.lower())

        return all(cap.lower() in available for cap in step.required_capabilities)

    def step(self) -> None:
        """Execute one step of the orchestrator."""
        if not self._step_admission.acquire(blocking=False):
            return
        try:
            self._step_impl()
        finally:
            self._step_admission.release()

    def _step_impl(self) -> None:
        """Execute one step while holding the step-admission lock."""
        if self._stop_if_cancelled():
            return
        if self.context.orchestrator_state in (
            OrchestratorState.FAILED,
            OrchestratorState.BLOCKED,
            OrchestratorState.COMPLETED,
            OrchestratorState.CANCELLED,
            OrchestratorState.CANCELLATION_FAILED,
        ):
            return

        if self.budget.is_time_exceeded():
            self._transition_to(OrchestratorState.FAILED)
            return

        if self.context.total_step_attempts >= self.limits.max_total_attempts:
            self._transition_to(OrchestratorState.FAILED)
            return

        next_step = self.get_next_step()
        if self._stop_if_cancelled():
            return
        if not next_step:
            if len(self.context.completed_steps) == len(self.plan.steps):
                self._transition_to(OrchestratorState.COMPLETED)
            elif len(self.context.failed_steps) > 0:
                self._transition_to(OrchestratorState.FAILED)
            elif len(self.context.blocked_steps) > 0:
                self._transition_to(OrchestratorState.BLOCKED)
            else:
                self._transition_to(OrchestratorState.FAILED)
            return

        with self._lock:
            if self._is_cancelled():
                return
            self.context.current_step_id = next_step.step_id
            self._transition_to(OrchestratorState.EXECUTING)
            next_step.transition_to(StepStatus.IN_PROGRESS)

            self.context.total_step_attempts += 1
            attempts = self.context.step_attempts.get(next_step.step_id, 0)
            self.context.step_attempts[next_step.step_id] = attempts + 1

        if attempts > 0:
            for res in reversed(self.context.execution_history):
                if res.step_id == next_step.step_id:
                    err = provider_safe_retry_context(res.error)
                    reason = provider_safe_retry_context(
                        res.analysis.reason if res.analysis else None
                    )
                    next_step.retry_context = (
                        f"Previous attempt {attempts} failed.\n"
                        f"Failure reason: {reason}\n"
                        f"Error: {err}\n"
                        "Fix the issue instead of repeating the same failed action."
                    )
                    break

        try:
            result = self.executor.execute_step(next_step, budget=self.budget)
        except (KeyboardInterrupt, SystemExit):
            self.cancel()
            raise
        except Exception as exc:
            self._finalize_executor_exception(next_step, exc)
            return

        if self._stop_if_cancelled():
            return
        with self._lock:
            if self._is_cancelled():
                return
            self.context.execution_history.append(result)
        if len(self.context.execution_history) > 50:
            self.context.execution_history.pop(0)

        if self._stop_if_cancelled():
            return
        self._transition_to(OrchestratorState.ANALYZING)
        self._analyze_result(next_step, result)
        with self._lock:
            if not self._is_cancelled():
                self.context.current_step_id = None

    def _finalize_executor_exception(
        self, step: TaskStep, exc: Exception
    ) -> None:
        """Finalize an ordinary executor exception without leaking its payload.

        Process-level exceptions are handled separately by ``_step_impl``.  For
        ordinary exceptions, record a sanitized attempt before deciding whether
        cancellation ownership makes a normal failure unsafe to claim.
        """
        exception_name = type(exc).__name__
        result = StepExecutionResult(
            step_id=step.step_id,
            analysis=AnalysisResult(
                classification=ResultClassification.UNKNOWN_FAILURE,
                reason=f"Unexpected executor failure ({exception_name}).",
                retryable=False,
                security_blocked=False,
                resource_limited=False,
                timeout=False,
                exit_code=1,
            ),
            error=f"Unexpected executor failure ({exception_name}).",
            execution_metadata={"exception_type": exception_name},
        )

        with self._lock:
            self.context.execution_history.append(result)
            if len(self.context.execution_history) > 50:
                self.context.execution_history.pop(0)

        # If cancellation was requested, or execution ownership is still
        # unresolved, cancellation remains authoritative.  In particular, do
        # not report FAILED while an active execution may still be running.
        if self._is_cancelled() or (
            self.cancellation_context.has_active_execution
            and not self.cancellation_context.termination_confirmed
        ):
            self.cancel()
            return

        self._fail_step(step)

    def run(self) -> None:
        """Run the orchestrator until terminal state."""
        while self.context.orchestrator_state not in (
            OrchestratorState.FAILED,
            OrchestratorState.BLOCKED,
            OrchestratorState.COMPLETED,
            OrchestratorState.CANCELLED,
            OrchestratorState.CANCELLATION_FAILED,
        ):
            self.step()

    def _analyze_result(self, step: TaskStep, result: StepExecutionResult) -> None:
        if self._stop_if_cancelled():
            return
        self.context.total_tool_calls += getattr(result, "tool_call_count", 0)

        if not result.analysis:
            self._fail_step(step)
            return

        self.context.last_analysis = result.analysis
        cls = result.analysis.classification

        if cls == ResultClassification.SUCCESS:
            if self._stop_if_cancelled():
                return
            try:
                verifier_with_context = self.verifier.verify
                try:
                    verification = verifier_with_context(
                        step, dict(result.execution_metadata)
                    )
                except TypeError:
                    # Preserve compatibility with existing one-argument verifiers.
                    verification = verifier_with_context(step)
            except (KeyboardInterrupt, SystemExit):
                self.cancel()
                raise
            except Exception as exc:
                # Verification failures must not expose provider/tool details.
                verification = VerificationResult(
                    VerificationStatus.INCONCLUSIVE,
                    f"Verification unavailable ({type(exc).__name__}).",
                )
            result.verification = verification
            result.execution_metadata["verification"] = {
                "status": verification.status.value,
                "reason": verification.reason[:500],
                "evidence": dict(verification.evidence),
            }
            if self._stop_if_cancelled():
                return
            if verification.status == VerificationStatus.VERIFIED:
                self._before_step_completion(step, verification)
                self._complete_step(step)
            elif verification.status == VerificationStatus.INCONCLUSIVE:
                result.error = "Verification inconclusive."
                result.analysis.classification = ResultClassification.NON_RETRYABLE_FAILURE
                result.analysis.reason = "Verification inconclusive."
                self._fail_step(step)

            else:
                result.error = "Verification failed."
                result.analysis.classification = ResultClassification.RETRYABLE_FAILURE
                result.analysis.reason = "Verification failed."
                result.analysis.retryable = True
                # Verification happens after executor side effects. Retrying blindly
                # could repeat unsafe operations, so preserve the workspace and fail.
                self._fail_step(step)
        elif cls in (ResultClassification.SECURITY_BLOCKED, ResultClassification.RESOURCE_LIMIT):
            self._block_step(step)
        elif cls in (ResultClassification.RETRYABLE_FAILURE, ResultClassification.TIMEOUT):
            with self._lock:
                if self._is_cancelled():
                    return
                attempts = self.context.step_attempts.get(step.step_id, 0)
                # attempts includes initial attempt: attempts <= max_step_retries + 1
                if attempts <= self.max_step_retries:
                    self._transition_to(OrchestratorState.RETRYING)
                    if not self._is_cancelled():
                        step.transition_to(StepStatus.READY)
                else:
                    self._fail_step(step)
        else:
            self._fail_step(step)

    def _before_step_completion(self, _step: TaskStep, _verification: VerificationResult) -> None:
        """Synchronization seam immediately before completion bookkeeping."""

    def _complete_step(self, step: TaskStep) -> None:
        with self._lock:
            if self._is_cancelled():
                return
            step.transition_to(StepStatus.COMPLETED)
            if step.step_id not in self.context.completed_steps:
                self.context.completed_steps.append(step.step_id)
            if step.step_id in self.context.failed_steps:
                self.context.failed_steps.remove(step.step_id)
            if step.step_id in self.context.blocked_steps:
                self.context.blocked_steps.remove(step.step_id)
            if self.context.current_step_id == step.step_id:
                self.context.current_step_id = None
            self._transition_to(OrchestratorState.READY)

    def _block_step(self, step: TaskStep) -> None:
        with self._lock:
            if self._is_cancelled():
                return
            step.transition_to(StepStatus.BLOCKED)
            if step.step_id not in self.context.blocked_steps:
                self.context.blocked_steps.append(step.step_id)
            self.context.completed_steps = [
                x for x in self.context.completed_steps if x != step.step_id
            ]
            self.context.failed_steps = [x for x in self.context.failed_steps if x != step.step_id]
            if self.context.current_step_id == step.step_id:
                self.context.current_step_id = None
            self._transition_to(OrchestratorState.BLOCKED)

    def _fail_step(self, step: TaskStep) -> None:
        with self._lock:
            if self._is_cancelled():
                return
            step.transition_to(StepStatus.FAILED)
            if step.step_id not in self.context.failed_steps:
                self.context.failed_steps.append(step.step_id)
            self.context.completed_steps = [
                x for x in self.context.completed_steps if x != step.step_id
            ]
            self.context.blocked_steps = [
                x for x in self.context.blocked_steps if x != step.step_id
            ]
            if self.context.current_step_id == step.step_id:
                self.context.current_step_id = None
            self._transition_to(OrchestratorState.FAILED)
