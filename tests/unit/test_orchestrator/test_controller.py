"""Tests for Orchestrator controller."""

from threading import Event, Thread
from typing import Any

import pytest

from velix_agent.analysis.models import AnalysisResult, ResultClassification
from velix_agent.orchestrator.controller import OrchestratorController
from velix_agent.orchestrator.models import OrchestratorState, StepExecutionResult
from velix_agent.orchestrator.verification import (
    EvidenceVerifier,
    VerificationResult,
    VerificationStatus,
)
from velix_agent.planning.models import StepStatus, TaskPlan, TaskStep
from velix_agent.workspace.models import WorkspaceContext


class MockExecutor:
    def __init__(self, results: dict[str, list[AnalysisResult]]) -> None:
        self.results = results
        self.call_counts: dict[str, int] = {}

    def execute_step(self, step: TaskStep, budget: Any = None) -> StepExecutionResult:
        self.call_counts[step.step_id] = self.call_counts.get(step.step_id, 0) + 1
        res_list = self.results.get(step.step_id, [])
        if not res_list:
            return StepExecutionResult(step_id=step.step_id, analysis=None)

        # Pop the first result and return it
        res = res_list.pop(0)
        return StepExecutionResult(step_id=step.step_id, analysis=res)


class RaisingExecutor:
    def execute_step(self, step: TaskStep, budget: Any = None) -> StepExecutionResult:
        raise RuntimeError("provider secret must not be exposed")


class InterruptingExecutor:
    def __init__(self, exception: BaseException) -> None:
        self.exception = exception

    def execute_step(self, step: TaskStep, budget: Any = None) -> StepExecutionResult:
        raise self.exception


class TrustedVerifier:
    def verify(self, step: TaskStep):
        return VerificationResult(VerificationStatus.VERIFIED, "trusted test evidence")


class ExplodingVerifier:
    def verify(self, step: TaskStep):
        raise RuntimeError("secret=should-not-be-recorded")


class InterruptingVerifier:
    def verify(self, step: TaskStep):
        raise KeyboardInterrupt()


class SystemExitVerifier:
    def verify(self, step: TaskStep):
        raise SystemExit()


class BlockingExecutor:
    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()

    def execute_step(self, step: TaskStep, budget: Any = None) -> StepExecutionResult:
        self.started.set()
        self.release.wait()
        return StepExecutionResult(step.step_id, create_mock_analysis(ResultClassification.SUCCESS))


class BlockingVerifier:
    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()

    def verify(self, step: TaskStep) -> VerificationResult:
        self.started.set()
        self.release.wait()
        return VerificationResult(VerificationStatus.VERIFIED, "late evidence")


def test_cancellation_between_verifier_return_and_completion_is_terminal() -> None:
    """Cancellation wins at the explicit hand-off into completion bookkeeping."""
    plan = TaskPlan(goal="Goal", steps=[TaskStep(step_id="1", title="title", description="desc")])
    controller = OrchestratorController(
        plan=plan, executor=MockExecutor({}), verifier=TrustedVerifier()
    )
    step = plan.steps[0]
    result = StepExecutionResult(
        step_id="1", analysis=create_mock_analysis(ResultClassification.SUCCESS)
    )
    completion_entered = Event()
    release_completion = Event()

    def paused_before_completion(_candidate: TaskStep, _verification) -> None:
        completion_entered.set()
        assert release_completion.wait(1)

    controller._before_step_completion = paused_before_completion  # type: ignore[method-assign]
    worker = Thread(target=lambda: controller._analyze_result(step, result))
    worker.start()
    assert completion_entered.wait(1)
    controller.cancel()
    release_completion.set()
    worker.join(1)

    assert not worker.is_alive()
    assert step.status != StepStatus.COMPLETED
    assert "1" not in controller.context.completed_steps
    assert controller.context.orchestrator_state == OrchestratorState.CANCELLED


def create_mock_analysis(classification: ResultClassification) -> AnalysisResult:
    return AnalysisResult(
        classification=classification,
        reason="mock",
        retryable=classification
        in (ResultClassification.RETRYABLE_FAILURE, ResultClassification.TIMEOUT),
        security_blocked=classification == ResultClassification.SECURITY_BLOCKED,
        resource_limited=classification == ResultClassification.RESOURCE_LIMIT,
        timeout=classification == ResultClassification.TIMEOUT,
        exit_code=0,
    )


def test_initial_state() -> None:
    plan = TaskPlan(goal="Goal", steps=[TaskStep(step_id="1", title="title", description="desc")])
    ctrl = OrchestratorController(plan=plan, executor=MockExecutor({}))
    assert ctrl.context.orchestrator_state == OrchestratorState.READY


def test_controller_execution_identifiers_are_unique() -> None:
    plan = TaskPlan(goal="Goal", steps=[TaskStep("1", "title", "desc")])
    first = OrchestratorController(plan=plan, executor=MockExecutor({}))
    second = OrchestratorController(
        plan=TaskPlan(goal="Goal", steps=[TaskStep("1", "title", "desc")]),
        executor=MockExecutor({}),
    )

    assert first.context.plan_id.startswith("execution-")
    assert first.context.plan_id != second.context.plan_id


def test_terminal_state_rejects_stale_active_step() -> None:
    step = TaskStep("1", "title", "desc")
    ctrl = OrchestratorController(TaskPlan("Goal", [step]), MockExecutor({}))
    step.transition_to(StepStatus.IN_PROGRESS)
    ctrl.context.current_step_id = step.step_id

    with pytest.raises(ValueError, match="Terminal orchestrator state retains an active step"):
        ctrl._transition_to(OrchestratorState.FAILED)


def test_valid_and_invalid_state_transitions() -> None:
    plan = TaskPlan(goal="Goal", steps=[TaskStep(step_id="1", title="title", description="desc")])
    ctrl = OrchestratorController(plan=plan, executor=MockExecutor({}))

    ctrl._transition_to(OrchestratorState.EXECUTING)
    ctrl._transition_to(OrchestratorState.ANALYZING)
    with pytest.raises(ValueError, match="Invalid orchestrator transition"):
        ctrl._transition_to(OrchestratorState.PLANNING)


def test_terminal_state_cannot_transition_back() -> None:
    plan = TaskPlan(goal="Goal", steps=[TaskStep(step_id="1", title="title", description="desc")])
    ctrl = OrchestratorController(plan=plan, executor=MockExecutor({}))
    ctrl._transition_to(OrchestratorState.COMPLETED)

    with pytest.raises(ValueError, match="Invalid orchestrator transition"):
        ctrl._transition_to(OrchestratorState.READY)


def test_executor_exception_fails_step_safely() -> None:
    step = TaskStep(step_id="1", title="title", description="desc")
    ctrl = OrchestratorController(
        plan=TaskPlan(goal="Goal", steps=[step]), executor=RaisingExecutor()
    )

    ctrl.step()

    assert ctrl.context.orchestrator_state == OrchestratorState.FAILED
    assert ctrl.context.current_step_id is None
    assert step.status.name == "FAILED"
    assert ctrl.context.failed_steps == ["1"]
    assert ctrl.context.execution_history[0].error == "Unexpected executor failure (RuntimeError)."
    assert "provider secret" not in ctrl.context.execution_history[0].error


def test_executor_exception_finalizes_when_exception_propagation_is_enabled() -> None:
    step = TaskStep(step_id="1", title="title", description="desc")
    ctrl = OrchestratorController(
        plan=TaskPlan(goal="Goal", steps=[step]), executor=RaisingExecutor()
    )
    ctrl.propagate_executor_exceptions = True

    ctrl.step()

    assert ctrl.context.orchestrator_state == OrchestratorState.FAILED
    assert step.status == StepStatus.FAILED
    assert ctrl.context.current_step_id is None
    assert ctrl.context.failed_steps == ["1"]
    assert len(ctrl.context.execution_history) == 1
    result = ctrl.context.execution_history[0]
    assert result.analysis is not None
    assert result.analysis.classification == ResultClassification.UNKNOWN_FAILURE
    assert result.error == "Unexpected executor failure (RuntimeError)."
    assert result.execution_metadata == {"exception_type": "RuntimeError"}


def test_empty_criteria_is_inconclusive_and_does_not_complete() -> None:
    step = TaskStep("1", "title", "desc")
    ctrl = OrchestratorController(
        TaskPlan("Goal", [step]),
        MockExecutor({"1": [create_mock_analysis(ResultClassification.SUCCESS)]}),
    )

    ctrl.run()

    assert ctrl.context.orchestrator_state == OrchestratorState.FAILED
    assert step.status == StepStatus.FAILED
    assert ctrl.context.execution_history[0].verification.status == VerificationStatus.INCONCLUSIVE


def test_verification_exception_is_sanitized_and_clears_current_step() -> None:
    step = TaskStep("1", "title", "desc", success_criteria=["file exists: result.txt"])
    ctrl = OrchestratorController(
        TaskPlan("Goal", [step]),
        MockExecutor({"1": [create_mock_analysis(ResultClassification.SUCCESS)]}),
        verifier=ExplodingVerifier(),
    )

    ctrl.step()

    result = ctrl.context.execution_history[0]
    assert ctrl.context.orchestrator_state == OrchestratorState.FAILED
    assert ctrl.context.current_step_id is None
    assert step.status == StepStatus.FAILED
    assert result.verification.status == VerificationStatus.INCONCLUSIVE
    assert "secret=" not in result.verification.reason


def test_verification_keyboard_interrupt_propagates() -> None:
    step = TaskStep("1", "title", "desc", success_criteria=["file exists: result.txt"])
    ctrl = OrchestratorController(
        TaskPlan("Goal", [step]),
        MockExecutor({"1": [create_mock_analysis(ResultClassification.SUCCESS)]}),
        verifier=InterruptingVerifier(),
    )

    with pytest.raises(KeyboardInterrupt):
        ctrl.step()
    assert ctrl.context.orchestrator_state == OrchestratorState.CANCELLED
    assert ctrl.context.current_step_id is None
    assert step.status == StepStatus.CANCELLED


@pytest.mark.parametrize("exception", [KeyboardInterrupt(), SystemExit()])
def test_executor_base_exception_cancels_and_propagates(exception: BaseException) -> None:
    step = TaskStep("1", "title", "desc")
    ctrl = OrchestratorController(TaskPlan("Goal", [step]), InterruptingExecutor(exception))

    with pytest.raises(type(exception)):
        ctrl.step()

    assert ctrl.context.orchestrator_state == OrchestratorState.CANCELLED
    assert ctrl.context.current_step_id is None
    assert step.status == StepStatus.CANCELLED
    assert ctrl.context.completed_steps == []
    assert ctrl._step_admission.acquire(blocking=False)
    ctrl._step_admission.release()


def test_verification_system_exit_cancels_and_propagates() -> None:
    step = TaskStep("1", "title", "desc", success_criteria=["file exists: result.txt"])
    ctrl = OrchestratorController(
        TaskPlan("Goal", [step]),
        MockExecutor({"1": [create_mock_analysis(ResultClassification.SUCCESS)]}),
        verifier=SystemExitVerifier(),
    )

    with pytest.raises(SystemExit):
        ctrl.step()

    assert ctrl.context.orchestrator_state == OrchestratorState.CANCELLED
    assert ctrl.context.current_step_id is None
    assert step.status == StepStatus.CANCELLED


def test_terminal_bookkeeping_is_idempotent() -> None:
    step = TaskStep(step_id="1", title="title", description="desc")
    ctrl = OrchestratorController(
        plan=TaskPlan(goal="Goal", steps=[step]), executor=MockExecutor({})
    )

    step.transition_to(StepStatus.IN_PROGRESS)
    ctrl.context.current_step_id = step.step_id
    ctrl._complete_step(step)
    ctrl._complete_step(step)
    assert ctrl.context.completed_steps == ["1"]

    ctrl.context.orchestrator_state = OrchestratorState.READY
    failed_step = TaskStep(step_id="2", title="title", description="desc")
    ctrl.plan.steps.append(failed_step)
    failed_step.transition_to(StepStatus.IN_PROGRESS)
    ctrl.context.current_step_id = failed_step.step_id
    ctrl._fail_step(failed_step)
    ctrl._fail_step(failed_step)
    assert ctrl.context.failed_steps == ["2"]
    assert ctrl.context.completed_steps == ["1"]


def test_successful_step() -> None:
    plan = TaskPlan(goal="Goal", steps=[TaskStep(step_id="1", title="title", description="desc")])
    executor = MockExecutor({"1": [create_mock_analysis(ResultClassification.SUCCESS)]})
    ctrl = OrchestratorController(plan=plan, executor=executor, verifier=TrustedVerifier())

    ctrl.run()
    assert ctrl.context.orchestrator_state == OrchestratorState.COMPLETED
    assert "1" in ctrl.context.completed_steps
    assert executor.call_counts["1"] == 1


def test_dependency_ordering() -> None:
    step1 = TaskStep(step_id="1", title="title", description="desc")
    step2 = TaskStep(step_id="2", title="title", description="desc", dependencies=["1"])
    plan = TaskPlan(goal="Goal", steps=[step1, step2])

    executor = MockExecutor(
        {
            "1": [create_mock_analysis(ResultClassification.SUCCESS)],
            "2": [create_mock_analysis(ResultClassification.SUCCESS)],
        }
    )
    ctrl = OrchestratorController(plan=plan, executor=executor, verifier=TrustedVerifier())

    ctrl.step()
    assert "1" in ctrl.context.completed_steps
    assert "2" not in ctrl.context.completed_steps

    ctrl.run()
    assert "2" in ctrl.context.completed_steps
    assert ctrl.context.orchestrator_state == OrchestratorState.COMPLETED


def test_retryable_failure() -> None:
    step1 = TaskStep(step_id="1", title="title", description="desc")
    plan = TaskPlan(goal="Goal", steps=[step1])

    executor = MockExecutor(
        {
            "1": [
                create_mock_analysis(ResultClassification.RETRYABLE_FAILURE),
                create_mock_analysis(ResultClassification.SUCCESS),
            ]
        }
    )
    ctrl = OrchestratorController(plan=plan, executor=executor, verifier=TrustedVerifier())

    ctrl.step()

    ctrl.run()
    assert ctrl.context.orchestrator_state == OrchestratorState.COMPLETED
    assert executor.call_counts["1"] == 2


def test_retry_limit() -> None:
    step1 = TaskStep(step_id="1", title="title", description="desc")
    plan = TaskPlan(goal="Goal", steps=[step1])

    executor = MockExecutor(
        {
            "1": [
                create_mock_analysis(ResultClassification.RETRYABLE_FAILURE),
                create_mock_analysis(ResultClassification.RETRYABLE_FAILURE),
                create_mock_analysis(ResultClassification.RETRYABLE_FAILURE),
                create_mock_analysis(ResultClassification.RETRYABLE_FAILURE),
            ]
        }
    )
    # max_step_retries is 2 -> meaning 3 total attempts
    ctrl = OrchestratorController(plan=plan, executor=executor, max_step_retries=2)

    ctrl.run()
    assert ctrl.context.orchestrator_state == OrchestratorState.FAILED
    assert "1" in ctrl.context.failed_steps
    assert executor.call_counts["1"] == 3


def test_security_blocked() -> None:
    step1 = TaskStep(step_id="1", title="title", description="desc")
    plan = TaskPlan(goal="Goal", steps=[step1])

    executor = MockExecutor({"1": [create_mock_analysis(ResultClassification.SECURITY_BLOCKED)]})
    ctrl = OrchestratorController(plan=plan, executor=executor)

    ctrl.run()
    assert ctrl.context.orchestrator_state == OrchestratorState.BLOCKED
    assert "1" in ctrl.context.blocked_steps
    assert executor.call_counts["1"] == 1


def test_resource_limit() -> None:
    step1 = TaskStep(step_id="1", title="title", description="desc")
    plan = TaskPlan(goal="Goal", steps=[step1])

    executor = MockExecutor({"1": [create_mock_analysis(ResultClassification.RESOURCE_LIMIT)]})
    ctrl = OrchestratorController(plan=plan, executor=executor)

    ctrl.run()
    assert ctrl.context.orchestrator_state == OrchestratorState.BLOCKED
    assert "1" in ctrl.context.blocked_steps


def test_non_retryable_failure() -> None:
    step1 = TaskStep(step_id="1", title="title", description="desc")
    plan = TaskPlan(goal="Goal", steps=[step1])

    executor = MockExecutor(
        {"1": [create_mock_analysis(ResultClassification.NON_RETRYABLE_FAILURE)]}
    )
    ctrl = OrchestratorController(plan=plan, executor=executor)

    ctrl.run()
    assert ctrl.context.orchestrator_state == OrchestratorState.FAILED
    assert "1" in ctrl.context.failed_steps
    assert executor.call_counts["1"] == 1


def test_unknown_failure() -> None:
    step1 = TaskStep(step_id="1", title="title", description="desc")
    plan = TaskPlan(goal="Goal", steps=[step1])

    executor = MockExecutor(
        {
            "1": []  # Returns None analysis
        }
    )
    ctrl = OrchestratorController(plan=plan, executor=executor)

    ctrl.run()
    assert ctrl.context.orchestrator_state == OrchestratorState.FAILED
    assert "1" in ctrl.context.failed_steps


def test_cancellation() -> None:
    step1 = TaskStep(step_id="1", title="title", description="desc")
    plan = TaskPlan(goal="Goal", steps=[step1])
    ctrl = OrchestratorController(plan=plan, executor=MockExecutor({}))

    ctrl.cancel()
    ctrl.run()  # Should do nothing
    assert ctrl.context.orchestrator_state == OrchestratorState.CANCELLED


def test_cancellation_while_executor_blocked_discards_late_result() -> None:
    step = TaskStep("1", "title", "desc")
    executor = BlockingExecutor()
    ctrl = OrchestratorController(TaskPlan("Goal", [step]), executor, verifier=TrustedVerifier())
    worker = Thread(target=ctrl.step)
    worker.start()
    assert executor.started.wait(1)
    ctrl.cancel()
    executor.release.set()
    worker.join(1)
    assert ctrl.context.orchestrator_state == OrchestratorState.CANCELLED
    assert ctrl.context.current_step_id is None
    assert step.status == StepStatus.CANCELLED
    assert ctrl.context.completed_steps == []
    assert ctrl.context.execution_history == []


def test_concurrent_step_calls_execute_only_once() -> None:
    step = TaskStep("1", "title", "desc")
    executor = BlockingExecutor()
    ctrl = OrchestratorController(TaskPlan("Goal", [step]), executor, verifier=TrustedVerifier())
    first = Thread(target=ctrl.step)
    second = Thread(target=ctrl.step)
    first.start()
    assert executor.started.wait(1)
    second.start()
    second.join(1)
    executor.release.set()
    first.join(1)

    assert executor.started.is_set()
    assert ctrl.context.orchestrator_state == OrchestratorState.READY
    assert ctrl.context.completed_steps == ["1"]
    assert step.status == StepStatus.COMPLETED


def test_completion_wins_then_cancellation_preserves_completed_history() -> None:
    step = TaskStep("1", "title", "desc")
    executor = BlockingExecutor()
    ctrl = OrchestratorController(TaskPlan("Goal", [step]), executor, verifier=TrustedVerifier())
    worker = Thread(target=ctrl.step)
    worker.start()
    assert executor.started.wait(1)
    executor.release.set()
    worker.join(1)

    ctrl.cancel()

    assert ctrl.context.orchestrator_state == OrchestratorState.CANCELLED
    assert step.status == StepStatus.COMPLETED
    assert ctrl.context.completed_steps == ["1"]
    assert ctrl.context.current_step_id is None


def test_completion_observer_never_sees_stale_current_step() -> None:
    step = TaskStep("1", "title", "desc")
    executor = BlockingExecutor()
    ctrl = OrchestratorController(TaskPlan("Goal", [step]), executor, verifier=TrustedVerifier())
    worker = Thread(target=ctrl.step)
    worker.start()
    assert executor.started.wait(1)
    executor.release.set()
    worker.join(1)

    with ctrl._lock:
        assert step.status == StepStatus.COMPLETED
        assert ctrl.context.completed_steps == ["1"]
        assert ctrl.context.current_step_id is None


def test_cancellation_during_retry_scheduling_cannot_restore_ready() -> None:
    step = TaskStep("1", "title", "desc")
    ctrl = OrchestratorController(
        TaskPlan("Goal", [step]),
        MockExecutor({"1": [create_mock_analysis(ResultClassification.RETRYABLE_FAILURE)]}),
        max_step_retries=1,
    )
    original_transition = ctrl._transition_to

    def transition_and_cancel(state: OrchestratorState) -> None:
        original_transition(state)
        if state == OrchestratorState.RETRYING:
            ctrl.cancel()

    ctrl._transition_to = transition_and_cancel  # type: ignore[method-assign]
    ctrl.step()

    assert ctrl.context.orchestrator_state == OrchestratorState.CANCELLED
    assert step.status == StepStatus.CANCELLED
    assert ctrl.context.current_step_id is None


def test_concurrent_cancellation_is_idempotent() -> None:
    step = TaskStep("1", "title", "desc")
    executor = BlockingExecutor()
    ctrl = OrchestratorController(TaskPlan("Goal", [step]), executor, verifier=TrustedVerifier())
    worker = Thread(target=ctrl.step)
    worker.start()
    assert executor.started.wait(1)
    cancellers = [Thread(target=ctrl.cancel) for _ in range(2)]
    for canceller in cancellers:
        canceller.start()
    for canceller in cancellers:
        canceller.join(1)
    executor.release.set()
    worker.join(1)

    assert ctrl.context.orchestrator_state == OrchestratorState.CANCELLED
    assert ctrl.context.current_step_id is None
    assert step.status == StepStatus.CANCELLED
    assert ctrl.context.completed_steps == []


def test_cancellation_does_not_unblock_dependencies() -> None:
    step1 = TaskStep("1", "first", "desc")
    step2 = TaskStep("2", "second", "desc", dependencies=["1"])
    executor = BlockingExecutor()
    ctrl = OrchestratorController(
        TaskPlan("Goal", [step1, step2]), executor, verifier=TrustedVerifier()
    )
    worker = Thread(target=ctrl.step)
    worker.start()
    assert executor.started.wait(1)
    ctrl.cancel()
    executor.release.set()
    worker.join(1)

    assert ctrl.context.orchestrator_state == OrchestratorState.CANCELLED
    assert step1.status == StepStatus.CANCELLED
    assert step2.status == StepStatus.PENDING
    assert ctrl.context.completed_steps == []
    assert executor.started.is_set()


def test_cancellation_during_verification_preserves_terminal_state() -> None:
    step = TaskStep("1", "title", "desc")
    verifier = BlockingVerifier()
    ctrl = OrchestratorController(
        TaskPlan("Goal", [step]),
        MockExecutor({"1": [create_mock_analysis(ResultClassification.SUCCESS)]}),
        verifier=verifier,
    )
    worker = Thread(target=ctrl.step)
    worker.start()
    assert verifier.started.wait(1)
    ctrl.cancel()
    verifier.release.set()
    worker.join(1)
    assert ctrl.context.orchestrator_state == OrchestratorState.CANCELLED
    assert ctrl.context.current_step_id is None
    assert ctrl.context.completed_steps == []
    assert step.status == StepStatus.CANCELLED


def test_repeated_cancellation_is_idempotent() -> None:
    step = TaskStep("1", "title", "desc")
    ctrl = OrchestratorController(TaskPlan("Goal", [step]), MockExecutor({}))
    ctrl.cancel()
    ctrl.cancel()
    ctrl.cancel()
    assert ctrl.context.orchestrator_state == OrchestratorState.CANCELLED
    assert ctrl.context.current_step_id is None
    assert ctrl.context.completed_steps == []


def test_unconfirmed_cancellation_reaches_bounded_failure_state(monkeypatch) -> None:
    step = TaskStep("1", "title", "desc")
    ctrl = OrchestratorController(TaskPlan("Goal", [step]), MockExecutor({}))

    class UnconfirmedCancellation:
        termination_confirmed = False
        has_active_execution = True

        def cancel(self) -> bool:
            return True

        def wait_for_termination(self, timeout: float) -> bool:
            assert timeout == ctrl.CANCELLATION_GRACE_SECONDS
            return False

    cancellation = UnconfirmedCancellation()
    monkeypatch.setattr(ctrl, "cancellation_context", cancellation)
    step.transition_to(StepStatus.IN_PROGRESS)
    ctrl.context.current_step_id = step.step_id
    ctrl.context.orchestrator_state = OrchestratorState.EXECUTING
    ctrl._cancellation.set()

    ctrl.cancel()

    assert ctrl.context.orchestrator_state == OrchestratorState.CANCELLATION_FAILED
    assert ctrl.context.orchestrator_state != OrchestratorState.CANCELLED
    assert ctrl.context.current_step_id == step.step_id
    assert ctrl.context.completed_steps == []
    assert step.status == StepStatus.IN_PROGRESS


def test_unconfirmed_cancellation_finalizes_after_termination_confirmation(monkeypatch) -> None:
    step = TaskStep("1", "title", "desc")
    ctrl = OrchestratorController(TaskPlan("Goal", [step]), MockExecutor({}))
    step.transition_to(StepStatus.IN_PROGRESS)
    ctrl.context.current_step_id = step.step_id
    ctrl.context.orchestrator_state = OrchestratorState.EXECUTING

    class EventuallyConfirmedCancellation:
        termination_confirmed = False
        has_active_execution = True

        def cancel(self) -> bool:
            return True

        def wait_for_termination(self, timeout: float) -> bool:
            self.termination_confirmed = True
            self.has_active_execution = False
            return True

    cancellation = EventuallyConfirmedCancellation()
    monkeypatch.setattr(ctrl, "cancellation_context", cancellation)
    ctrl.cancel()

    assert ctrl.context.orchestrator_state == OrchestratorState.CANCELLED
    assert ctrl.context.current_step_id is None
    assert step.status == StepStatus.CANCELLED


def test_dependency_blocking() -> None:
    step1 = TaskStep(step_id="1", title="title", description="desc")
    step2 = TaskStep(step_id="2", title="title", description="desc", dependencies=["1"])
    plan = TaskPlan(goal="Goal", steps=[step1, step2])

    executor = MockExecutor(
        {
            "1": [create_mock_analysis(ResultClassification.SECURITY_BLOCKED)],
            "2": [create_mock_analysis(ResultClassification.SUCCESS)],
        }
    )
    ctrl = OrchestratorController(plan=plan, executor=executor)

    ctrl.run()
    assert ctrl.context.orchestrator_state == OrchestratorState.BLOCKED
    assert "1" in ctrl.context.blocked_steps
    assert "2" not in ctrl.context.completed_steps
    assert executor.call_counts.get("2", 0) == 0


def test_success_without_expected_file_is_not_completed(tmp_path) -> None:
    original = tmp_path / "original"
    active = tmp_path / "active"
    original.mkdir()
    active.mkdir()
    step = TaskStep("1", "write", "write", success_criteria=["required file: result.txt"])
    ctrl = OrchestratorController(
        TaskPlan("Goal", [step]),
        MockExecutor({"1": [create_mock_analysis(ResultClassification.SUCCESS)]}),
        workspace_context=WorkspaceContext.from_shadow(original, active),
        max_step_retries=0,
    )
    ctrl.run()
    assert ctrl.context.orchestrator_state == OrchestratorState.FAILED
    assert ctrl.context.execution_history[0].verification.status == VerificationStatus.FAILED


def test_success_criteria_file_is_verified(tmp_path) -> None:
    original = tmp_path / "original"
    active = tmp_path / "active"
    original.mkdir()
    active.mkdir()
    (active / "result.txt").write_text("ok")
    step = TaskStep("1", "write", "write", success_criteria=["file exists: result.txt"])
    ctrl = OrchestratorController(
        TaskPlan("Goal", [step]),
        MockExecutor({"1": [create_mock_analysis(ResultClassification.SUCCESS)]}),
        workspace_context=WorkspaceContext.from_shadow(original, active),
    )
    ctrl.run()
    assert ctrl.context.orchestrator_state == OrchestratorState.COMPLETED
    assert ctrl.context.execution_history[0].verification.status == VerificationStatus.VERIFIED


def test_inconclusive_criteria_fails_without_claiming_success() -> None:
    step = TaskStep("1", "work", "work", success_criteria=["the output is correct"])
    ctrl = OrchestratorController(
        TaskPlan("Goal", [step]),
        MockExecutor({"1": [create_mock_analysis(ResultClassification.SUCCESS)]}),
    )
    ctrl.run()
    result = ctrl.context.execution_history[0]
    assert ctrl.context.orchestrator_state == OrchestratorState.FAILED
    assert result.verification.status == VerificationStatus.INCONCLUSIVE


def test_invalidated_workspace_is_inconclusive(tmp_path) -> None:
    original = tmp_path / "original"
    active = tmp_path / "active"
    original.mkdir()
    active.mkdir()
    context = WorkspaceContext.from_shadow(original, active)
    context.invalidate()
    result = EvidenceVerifier(context).verify(
        TaskStep("1", "work", "work", success_criteria=["file exists: result.txt"])
    )
    assert result.status == VerificationStatus.INCONCLUSIVE


def test_verification_failure_retries_with_bound(tmp_path) -> None:
    original = tmp_path / "original"
    active = tmp_path / "active"
    original.mkdir()
    active.mkdir()
    step = TaskStep("1", "write", "write", success_criteria=["required file: result.txt"])
    executor = MockExecutor(
        {
            "1": [
                create_mock_analysis(ResultClassification.SUCCESS),
                create_mock_analysis(ResultClassification.SUCCESS),
            ]
        }
    )
    ctrl = OrchestratorController(
        TaskPlan("Goal", [step]),
        executor,
        workspace_context=WorkspaceContext.from_shadow(original, active),
        max_step_retries=1,
    )
    ctrl.run()
    assert ctrl.context.orchestrator_state == OrchestratorState.FAILED
    assert executor.call_counts["1"] == 1


def test_capability_unavailable() -> None:
    step1 = TaskStep(step_id="1", title="title", description="desc", required_capabilities=["java"])
    plan = TaskPlan(goal="Goal", steps=[step1])

    # We pass None for runtime_manager, so 'java' won't be available
    ctrl = OrchestratorController(plan=plan, executor=MockExecutor({}))
    ctrl.run()

    assert ctrl.context.orchestrator_state == OrchestratorState.BLOCKED
    assert "1" in ctrl.context.blocked_steps


def test_bounded_history() -> None:
    from velix_agent.orchestrator.models import ExecutionLimits

    step1 = TaskStep(step_id="1", title="title", description="desc")
    plan = TaskPlan(goal="Goal", steps=[step1])

    # Give it 60 retryable failures
    results = [create_mock_analysis(ResultClassification.RETRYABLE_FAILURE) for _ in range(60)]
    results.append(create_mock_analysis(ResultClassification.SUCCESS))
    executor = MockExecutor({"1": results})

    limits = ExecutionLimits(max_total_attempts=100)
    ctrl = OrchestratorController(plan=plan, executor=executor, max_step_retries=100, limits=limits)
    ctrl.run()

    # History should be bounded to 50
    assert len(ctrl.context.execution_history) == 50
