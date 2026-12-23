"""Orchestrator controller layer."""

from threading import Lock, RLock
from typing import Any, ClassVar, Protocol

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
from velix_agent.runtime.manager import RuntimeManager
from velix_agent.sandbox.manager import SandboxManager
from velix_agent.workspace.models import WorkspaceContext


class StepExecutor(Protocol):
    def execute_step(self, step: TaskStep, budget: Any | None = None) -> StepExecutionResult: ...


class OrchestratorController:
    CANCELLATION_GRACE_SECONDS = 2.0
    _LEGAL_TRANSITIONS: ClassVar[dict[OrchestratorState, set[OrchestratorState]]] = {
        OrchestratorState.IDLE: {
            OrchestratorState.PLANNING, OrchestratorState.READY, OrchestratorState.CANCELLED
        },
        OrchestratorState.PLANNING: {
            OrchestratorState.READY, OrchestratorState.FAILED, OrchestratorState.CANCELLED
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
        OrchestratorState.CANCELLATION_FAILED: set(),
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
            plan_id="plan_1", orchestrator_state=OrchestratorState.READY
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
            self.context.orchestrator_state = state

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
                OrchestratorState.CANCELLATION_FAILED,
            ):
                return
            active_id = self.context.current_step_id
            if active_id:
                for step in self.plan.steps:
                    if step.step_id == active_id:
                        step.status = StepStatus.CANCELLED
                        break
            if termination_confirmed or not self.cancellation_context.has_active_execution:
                self.context.current_step_id = None
                self._transition_to(OrchestratorState.CANCELLED)
            else:
                self.context.current_step_id = None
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
            next_step.status = StepStatus.IN_PROGRESS

            self.context.total_step_attempts += 1
            attempts = self.context.step_attempts.get(next_step.step_id, 0)
            self.context.step_attempts[next_step.step_id] = attempts + 1

        if attempts > 0:
            for res in reversed(self.context.execution_history):
                if res.step_id == next_step.step_id:
                    err = res.error or "Unknown error"
                    reason = res.analysis.reason if res.analysis else "Unknown reason"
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
            if self.propagate_executor_exceptions:
                raise
            # Do not copy exception text: provider/tool errors can contain secrets.
            result = StepExecutionResult(
                step_id=next_step.step_id,
                analysis=AnalysisResult(
                    classification=ResultClassification.UNKNOWN_FAILURE,
                    reason=f"Unexpected executor failure ({type(exc).__name__}).",
                    retryable=False,
                    security_blocked=False,
                    resource_limited=False,
                    timeout=False,
                    exit_code=1,
                ),
                error=f"Unexpected executor failure ({type(exc).__name__}).",
            )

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
                verification = self.verifier.verify(step)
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
            if self._stop_if_cancelled():
                return
            if verification.status == VerificationStatus.VERIFIED:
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
                        step.status = StepStatus.READY
                else:
                    self._fail_step(step)
        else:
            self._fail_step(step)

    def _complete_step(self, step: TaskStep) -> None:
        with self._lock:
            if self._is_cancelled():
                return
            step.status = StepStatus.COMPLETED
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
            step.status = StepStatus.BLOCKED
            if step.step_id not in self.context.blocked_steps:
                self.context.blocked_steps.append(step.step_id)
            self.context.completed_steps = [
                x for x in self.context.completed_steps if x != step.step_id
            ]
            self.context.failed_steps = [x for x in self.context.failed_steps if x != step.step_id]
            self._transition_to(OrchestratorState.BLOCKED)

    def _fail_step(self, step: TaskStep) -> None:
        with self._lock:
            if self._is_cancelled():
                return
            step.status = StepStatus.FAILED
            if step.step_id not in self.context.failed_steps:
                self.context.failed_steps.append(step.step_id)
            self.context.completed_steps = [
                x for x in self.context.completed_steps if x != step.step_id
            ]
            self.context.blocked_steps = [
                x for x in self.context.blocked_steps if x != step.step_id
            ]
            self._transition_to(OrchestratorState.FAILED)
