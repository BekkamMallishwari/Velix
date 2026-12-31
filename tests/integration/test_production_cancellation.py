"""Deterministic coverage of the production autonomous cancellation chain."""

from __future__ import annotations

from pathlib import Path
from threading import Event, Thread

from velix_agent.capabilities import CapabilityStatus
from velix_agent.core.agent import Agent
from velix_agent.core.application import AutonomousCodingLoop
from velix_agent.core.cancellation import CancellationContext
from velix_agent.core.config import VelixConfig
from velix_agent.core.message import ToolCallPart
from velix_agent.core.response import AgentResponse
from velix_agent.core.session import Session
from velix_agent.orchestrator.models import OrchestratorState
from velix_agent.planning.models import TaskPlan, TaskStep
from velix_agent.sandbox.manager import SandboxManager
from velix_agent.sandbox.policy import SandboxCapabilities
from velix_agent.sandbox.result import SandboxResult
from velix_agent.tools.registry import ToolRegistry
from velix_agent.tools.run_command import RunCommandTool


class ControlledProvider:
    def __init__(self) -> None:
        self.calls = 0
        self.tool_errors: list[str] = []

    def generate(self, messages, tools=None):
        self.calls += 1
        if self.calls > 1:
            for part in messages[-1].content:
                if getattr(part, "error", None):
                    self.tool_errors.append(part.error)
        if self.calls == 1:
            return AgentResponse(
                text="",
                tool_calls=[ToolCallPart("run_command", {"command": ["controlled"]}, "call-1")],
            )
        return AgentResponse(text="done")


class ControlledBackend:
    def __init__(self, unresolved: bool = False) -> None:
        self.unresolved = unresolved
        self.invocations = 0
        self.started = Event()
        self.release = Event()
        self.cancel_seen = Event()

    @classmethod
    def get_capabilities(cls) -> SandboxCapabilities:
        supported = CapabilityStatus.SUPPORTED
        return SandboxCapabilities(
            filesystem_isolation=supported, network_isolation=supported,
            cpu_limit=supported, memory_limit=supported, process_limit=supported,
            timeout=supported, output_limit=supported, secret_filtering=supported,
            disk_limit=supported, runtime_isolation=supported,
            observability=supported, security_hardening=supported,
        )

    def execute(self, command, policy, timeout=30, cancel_event=None, execution_id=None):
        self.invocations += 1
        self.started.set()
        while not self.release.is_set():
            if cancel_event is not None and cancel_event.is_set():
                self.cancel_seen.set()
                if not self.unresolved:
                    break
            self.release.wait(0.01)
        return SandboxResult(
            stdout="", stderr="cancelled" if self.cancel_seen.is_set() else "",
            exit_code=-2 if self.cancel_seen.is_set() else 0,
            command=command, execution_id=execution_id,
            cancelled=self.cancel_seen.is_set(),
        )


class FixedPlanner:
    def __init__(self, sandbox, workspace: Path) -> None:
        self.sandbox_manager = sandbox
        self.runtime_manager = None
        self.workspace_context = None
        self.workspace = workspace

    def create_plan(self, _request):
        return TaskPlan(
            goal="controlled cancellation",
            steps=[TaskStep("step-1", "Run command", "Run controlled command")],
        )


def _make_loop(tmp_path, backend):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sandbox = SandboxManager(backend=backend)
    planner = FixedPlanner(sandbox, workspace)
    registry = ToolRegistry()
    command_tool = RunCommandTool(sandbox, workspace)
    registry.register(command_tool)
    provider = ControlledProvider()
    agent = Agent(
        Session.create(), provider, registry,
        VelixConfig(enable_memory=False, use_shadow_workspace=False),
    )
    agent.cwd = workspace
    return AutonomousCodingLoop(agent, planner), planner, sandbox, workspace, provider, command_tool


def test_production_path_cancellation_before_startup_never_invokes_backend(tmp_path):
    backend = ControlledBackend()
    loop, _planner, sandbox, workspace, _provider, _tool = _make_loop(tmp_path, backend)
    registered = Event()
    release_registration = Event()
    original_register = sandbox.registry.register

    def register_then_block(handle):
        original_register(handle)
        registered.set()
        release_registration.wait(1)

    sandbox.registry.register = register_then_block
    run = Thread(target=lambda: loop.run("cancel before start"))
    run.start()
    assert registered.wait(1)
    controller = loop._active_controller
    assert controller is not None
    controller.cancel()
    release_registration.set()
    run.join(1)
    assert not run.is_alive()

    assert backend.invocations == 0
    assert controller.context.orchestrator_state == OrchestratorState.CANCELLED
    assert controller.cancellation_context.has_active_execution is False
    assert sandbox.registry.all_ids() == []
    assert workspace.is_dir()


def test_production_path_active_cancellation_confirms_after_backend_returns(tmp_path):
    backend = ControlledBackend()
    loop, _planner, sandbox, workspace, _provider, _tool = _make_loop(tmp_path, backend)
    run = Thread(target=lambda: loop.run("cancel active"))
    run.start()
    assert backend.started.wait(1)
    controller = loop._active_controller
    assert controller is not None
    controller.cancel()
    assert backend.cancel_seen.wait(1)
    backend.release.set()
    run.join(2)
    assert not run.is_alive()

    assert backend.invocations == 1
    assert controller.context.orchestrator_state == OrchestratorState.CANCELLED
    assert controller.cancellation_context.termination_confirmed
    assert sandbox.registry.all_ids() == []
    assert workspace.is_dir()


def test_production_path_unconfirmed_cancellation_requires_recovery(tmp_path):
    backend = ControlledBackend(unresolved=True)
    loop, _planner, sandbox, workspace, _provider, _tool = _make_loop(tmp_path, backend)
    run = Thread(target=lambda: loop.run("cancel unresolved"))
    run.start()
    assert backend.started.wait(1)
    controller = loop._active_controller
    assert controller is not None
    controller.cancel()
    run.join(4)
    assert run.is_alive()

    assert controller.context.orchestrator_state == OrchestratorState.CANCELLATION_FAILED
    assert sandbox.registry.active_count() == 1
    assert controller.cancellation_context.has_active_execution
    assert workspace.is_dir()

    backend.release.set()
    run.join(2)
    assert not run.is_alive()
    assert not loop.recovery_required
    assert loop.retained_execution_diagnostic is None
    assert sandbox.registry.all_ids() == []

    # Once termination is confirmed, the loop is no longer recovery-blocked.
    assert loop.run("may run after confirmed termination") in {
        OrchestratorState.COMPLETED,
        OrchestratorState.FAILED,
        OrchestratorState.BLOCKED,
    }


def test_production_path_cleanup_failure_cannot_report_success(tmp_path):
    backend = ControlledBackend()
    loop, _planner, sandbox, workspace, _provider, command_tool = _make_loop(tmp_path, backend)
    tool_results = []
    original_tool_execute = command_tool.execute

    def capture_tool_result(**kwargs):
        result = original_tool_execute(**kwargs)
        tool_results.append(result)
        return result

    command_tool.execute = capture_tool_result
    original_deregister = sandbox.registry.deregister

    def fail_deregister(_execution_id):
        raise RuntimeError("controlled deregistration failure")

    sandbox.registry.deregister = fail_deregister
    run = Thread(target=lambda: loop.run("cleanup failure"))
    run.start()
    assert backend.started.wait(1)
    controller = loop._active_controller
    assert controller is not None
    controller.cancel()
    assert backend.cancel_seen.wait(1)
    backend.release.set()
    run.join(4)
    assert not run.is_alive()

    assert controller.context.orchestrator_state == OrchestratorState.CANCELLATION_FAILED
    assert loop.recovery_required
    assert tool_results
    assert tool_results[0].status == "error"
    assert tool_results[0].data["lifecycle_cleanup_failed"] is True
    assert controller.cancellation_context.has_active_execution
    assert sandbox.registry.active_count() == 0
    assert len(sandbox.registry.all_ids()) == 1
    assert workspace.is_dir()

    # The test-owned terminal handle can be recovered after assertions without
    # changing the production fail-closed behavior under test.
    sandbox.registry.deregister = original_deregister
    execution_id = sandbox.registry.all_ids()[0]
    assert original_deregister(execution_id)


def test_race_b_backend_return_pauses_before_termination_confirmation(tmp_path):
    """Backend return is observable before the manager's confirmation commit point."""
    backend = ControlledBackend()
    sandbox = SandboxManager(backend=backend)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    entered_confirmation = Event()
    resume_confirmation = Event()
    backend_returned = Event()
    original_hook = sandbox._before_termination_confirmation

    def pause_before_confirmation(execution_id):
        backend_returned.set()
        entered_confirmation.set()
        assert resume_confirmation.wait(1)
        original_hook(execution_id)

    sandbox._before_termination_confirmation = pause_before_confirmation
    context = CancellationContext()
    outcome = []
    worker = Thread(
        target=lambda: outcome.append(
            sandbox.execute(["controlled"], workspace, cancellation=context)
        )
    )
    worker.start()
    assert backend.started.wait(1)
    backend.release.set()
    assert backend_returned.wait(1)
    assert entered_confirmation.wait(1)
    assert context.termination_confirmed is False

    # Cancellation wins exactly while confirmation is paused.  The backend has
    # returned, so the manager must preserve the execution rather than confirm.
    context.cancel()
    resume_confirmation.set()
    worker.join(2)
    assert not worker.is_alive()
    assert outcome
    assert context.termination_confirmed is False
    assert context.has_active_execution
    assert sandbox.registry.all_ids()
    assert workspace.is_dir()


def test_race_d_repeated_cleanup_failures_preserve_newer_ownership(tmp_path):
    """Deregistration and confirmation failures remain recovery-required across retries."""
    backend = ControlledBackend()
    sandbox = SandboxManager(backend=backend)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    first_context = CancellationContext()
    first_restore_attempted = Event()
    original_deregister = sandbox.registry.deregister

    def fail_deregister(execution_id):
        first_restore_attempted.set()
        # Model a newer execution claiming the context after the older
        # execution was cleared but before restoration is attempted.
        first_context.register_execution(
            "newer-execution", lambda _execution_id: True, lambda _execution_id: True
        )
        raise RuntimeError("deregister failed")

    sandbox.registry.deregister = fail_deregister
    first = []
    first_worker = Thread(
        target=lambda: first.append(
            sandbox.execute(["controlled"], workspace, cancellation=first_context)
        )
    )
    first_worker.start()
    assert backend.started.wait(1)
    backend.release.set()
    first_worker.join(2)
    assert not first_worker.is_alive()
    assert first_restore_attempted.is_set()
    assert first_context.has_active_execution
    assert not first_context.termination_confirmed
    retained_id = sandbox.registry.all_ids()[0]

    # A subsequent cleanup attempt uses a fresh lifecycle context, but fails at
    # the confirmation commit point.  The old retained ID must not be removed.
    sandbox.registry.deregister = original_deregister
    second_context = CancellationContext()
    confirmation_entered = Event()
    original_hook = sandbox._before_termination_confirmation

    def fail_confirmation(execution_id):
        confirmation_entered.set()
        raise RuntimeError("confirmation failed")

    sandbox._before_termination_confirmation = fail_confirmation
    second = []
    second_worker = Thread(
        target=lambda: second.append(
            sandbox.execute(["controlled"], workspace, cancellation=second_context)
        )
    )
    # The first execution remains registered, proving a newer execution cannot
    # overwrite or accidentally deregister an active older execution.
    second_worker.start()
    second_worker.join(2)
    assert not second_worker.is_alive()
    assert confirmation_entered.is_set()
    assert second
    assert second[0].lifecycle_cleanup_failed
    assert not second_context.termination_confirmed
    assert retained_id in sandbox.registry.all_ids()
    assert len(sandbox.registry.all_ids()) == 2
    assert workspace.is_dir()
    sandbox._before_termination_confirmation = original_hook
