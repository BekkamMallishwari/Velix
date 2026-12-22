"""Tests for shared cancellation registration."""

import contextlib
from threading import Barrier, Event, Thread

import pytest

from velix_agent.capabilities import CapabilityStatus
from velix_agent.core.cancellation import (
    CancellationContext,
    CancellationContextClosedError,
)
from velix_agent.sandbox.manager import SandboxManager
from velix_agent.sandbox.policy import SandboxCapabilities
from velix_agent.sandbox.result import SandboxExecutionError, SandboxResult


def test_cancelled_context_rejects_registration() -> None:
    context = CancellationContext()

    assert context.cancel()
    with pytest.raises(CancellationContextClosedError):
        context.register_execution("exec-1", lambda _execution_id: True)

    assert context.is_cancelled()


def test_fresh_context_can_register_after_old_context_is_cancelled() -> None:
    old_context = CancellationContext()
    old_context.cancel()
    new_context = CancellationContext()

    new_context.register_execution("exec-2", lambda _execution_id: True)
    assert not new_context.is_cancelled()


def test_concurrent_cancel_and_registration_cannot_lose_request() -> None:
    context = CancellationContext()
    barrier = Barrier(2)
    cancelled: list[str] = []

    def register() -> None:
        barrier.wait()
        with contextlib.suppress(CancellationContextClosedError):
            context.register_execution(
                "exec-1", lambda execution_id: cancelled.append(execution_id) or True
            )

    def cancel() -> None:
        barrier.wait()
        context.cancel()

    threads = [Thread(target=register), Thread(target=cancel)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(1)

    assert context.is_cancelled()
    assert cancelled in ([], ["exec-1"])


def test_clear_does_not_remove_a_newer_execution() -> None:
    context = CancellationContext()
    context.register_execution("exec-2", lambda _execution_id: True)

    context.clear_execution("exec-1")
    context.cancel()

    assert context.is_cancelled()


def test_cleanup_restoration_cannot_overwrite_newer_registration() -> None:
    context = CancellationContext()
    cleared = Event()
    resume = Event()
    context.register_execution("old", lambda _id: True)

    def cleanup() -> None:
        context.clear_execution("old")
        cleared.set()
        assert resume.wait(1)
        context.restore_execution("old", lambda _id: True)

    worker = Thread(target=cleanup)
    worker.start()
    assert cleared.wait(1)
    context.register_execution("new", lambda _id: True)
    resume.set()
    worker.join(1)

    assert not worker.is_alive()
    assert context.owns_execution("new")
    assert not context.owns_execution("old")


def test_atomic_confirmation_rejects_late_cancellation() -> None:
    context = CancellationContext()
    context.register_execution("exec", lambda _id: True)
    context.clear_execution("exec")
    snapshot = context.termination_snapshot()
    context.cancel()

    assert not context.confirm_termination_if_unchanged("exec", snapshot)
    assert not context.termination_confirmed


def test_atomic_confirmation_wins_and_is_stable_against_later_cancel() -> None:
    context = CancellationContext()
    context.register_execution("exec", lambda _id: True)
    context.clear_execution("exec")
    snapshot = context.termination_snapshot()

    assert context.confirm_termination_if_unchanged("exec", snapshot)
    context.cancel()
    assert context.termination_confirmed


def test_repeated_cleanup_failure_remains_fail_closed() -> None:
    context = CancellationContext()
    context.register_execution("exec", lambda _id: True)
    entered = Event()
    resume = Event()
    original_clear = context.clear_execution

    def fail_once(execution_id: str) -> None:
        entered.set()
        assert resume.wait(1)
        raise RuntimeError("controlled cleanup failure")

    context.clear_execution = fail_once  # type: ignore[method-assign]
    worker_error: list[BaseException] = []

    def run_cleanup() -> None:
        try:
            context.clear_execution("exec")
        except BaseException as exc:
            worker_error.append(exc)

    worker = Thread(target=run_cleanup)
    worker.start()
    assert entered.wait(1)
    resume.set()
    worker.join(1)
    assert not worker.is_alive()
    assert len(worker_error) == 1
    context.record_cleanup_error("clear", RuntimeError("controlled cleanup failure"))
    context.clear_execution = original_clear  # type: ignore[method-assign]
    context.clear_execution("exec")
    snapshot = context.termination_snapshot()
    assert not context.confirm_termination_if_unchanged("other", snapshot)

    assert context.has_active_execution is False
    assert not context.termination_confirmed


class ControlledBackend:
    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()
        self.invocations = 0

    @classmethod
    def get_capabilities(cls) -> SandboxCapabilities:
        supported = CapabilityStatus.SUPPORTED
        return SandboxCapabilities(
            filesystem_isolation=supported,
            network_isolation=supported,
            cpu_limit=supported,
            memory_limit=supported,
            process_limit=supported,
            timeout=supported,
            output_limit=supported,
            secret_filtering=supported,
            disk_limit=supported,
            runtime_isolation=supported,
            observability=supported,
            security_hardening=supported,
        )

    def execute(self, command, policy, timeout=30, cancel_event=None, execution_id=None):
        self.invocations += 1
        self.started.set()
        self.release.wait(1)
        return SandboxResult(
            stdout="",
            stderr="cancelled" if cancel_event and cancel_event.is_set() else "",
            exit_code=-2 if cancel_event and cancel_event.is_set() else 0,
            command=command,
            cancelled=bool(cancel_event and cancel_event.is_set()),
        )


def test_cancellation_between_registration_and_start_never_invokes_backend(tmp_path) -> None:
    """The registration callback can win the startup gate deterministically."""
    backend = ControlledBackend()
    manager = SandboxManager(backend=backend)
    context = CancellationContext()

    original_register = context.register_execution

    def register_then_cancel(execution_id, cancel_execution, fallback_cancel_execution):
        original_register(execution_id, cancel_execution, fallback_cancel_execution)
        context.cancel()

    context.register_execution = register_then_cancel  # type: ignore[method-assign]
    result = manager.execute(["controlled"], tmp_path, mode="DEVELOPMENT", cancellation=context)

    assert result.cancelled
    assert backend.invocations == 0
    assert context.termination_confirmed
    assert manager.registry.all_ids() == []


def test_manager_registration_is_cancellable_and_clears_id(tmp_path) -> None:
    backend = ControlledBackend()
    manager = SandboxManager(backend=backend)
    context = CancellationContext()
    result_holder: list[SandboxResult] = []

    worker = Thread(
        target=lambda: result_holder.append(
            manager.execute(
                ["controlled"], tmp_path, mode="DEVELOPMENT", cancellation=context
            )
        )
    )
    worker.start()
    assert backend.started.wait(1)
    assert context.cancel()
    backend.release.set()
    worker.join(1)

    assert result_holder[0].cancelled
    assert context.is_cancelled()
    assert manager.registry.active_ids() == []


def test_manager_registration_callback_failure_cleans_up(monkeypatch, tmp_path) -> None:
    backend = ControlledBackend()
    manager = SandboxManager(backend=backend)
    context = CancellationContext()

    def register_and_fail(execution_id: str, _cancel_execution, _fallback_cancel_execution) -> None:
        context._execution_id = execution_id
        raise RuntimeError("callback failed")

    monkeypatch.setattr(context, "register_execution", register_and_fail)
    with pytest.raises(RuntimeError, match="callback failed"):
        manager.execute(["controlled"], tmp_path, mode="DEVELOPMENT", cancellation=context)

    assert context._execution_id is None
    assert manager.registry.active_ids() == []
    backend.release.set()


def test_registration_callback_failure_before_recording_preserves_exception(
    monkeypatch, tmp_path
) -> None:
    manager = SandboxManager(backend=ControlledBackend())
    context = CancellationContext()

    def fail_before_recording(*_args) -> None:
        raise ValueError("before recording")

    monkeypatch.setattr(context, "register_execution", fail_before_recording)
    with pytest.raises(ValueError, match="before recording"):
        manager.execute(["controlled"], tmp_path, mode="DEVELOPMENT", cancellation=context)
    assert context.has_active_execution is False
    assert manager.registry.all_ids() == []


def test_partial_registration_does_not_clear_newer_execution(monkeypatch, tmp_path) -> None:
    manager = SandboxManager(backend=ControlledBackend())
    context = CancellationContext()

    def record_old_then_replace(*_args) -> None:
        context._execution_id = "old-execution"
        context._execution_id = "new-execution"
        raise RuntimeError("partial registration")

    monkeypatch.setattr(context, "register_execution", record_old_then_replace)
    with pytest.raises(RuntimeError, match="partial registration"):
        manager.execute(["controlled"], tmp_path, mode="DEVELOPMENT", cancellation=context)
    assert context.has_active_execution
    assert context._execution_id == "new-execution"
    assert manager.registry.all_ids() == []


def test_registration_cleanup_failure_is_diagnostic_and_does_not_block_registry_cleanup(
    monkeypatch, tmp_path
) -> None:
    backend = ControlledBackend()
    manager = SandboxManager(backend=backend)
    context = CancellationContext()

    original_register = context.register_execution
    original_clear = context.clear_execution

    def register_then_fail(execution_id, cancel_execution, fallback_cancel_execution):
        original_register(execution_id, cancel_execution, fallback_cancel_execution)
        raise RuntimeError("registration failed")

    def clear_then_fail(execution_id):
        original_clear(execution_id)
        raise RuntimeError("clear failed")

    monkeypatch.setattr(context, "register_execution", register_then_fail)
    monkeypatch.setattr(context, "clear_execution", clear_then_fail)
    with pytest.raises(RuntimeError, match="registration failed"):
        manager.execute(["controlled"], tmp_path, mode="DEVELOPMENT", cancellation=context)
    # Cleanup failure is fail-closed: unresolved ownership keeps the handle
    # registered for recovery rather than silently discarding evidence.
    assert context.has_active_execution
    assert not context.wait_for_termination(0)
    assert len(manager.registry.all_ids()) == 1


def test_backend_exception_and_secret_cleanup_failure_are_both_observable(
    monkeypatch, tmp_path
) -> None:
    backend = ControlledBackend()

    def backend_fails(*_args, **_kwargs):
        raise ValueError("backend failed")

    backend.execute = backend_fails
    manager = SandboxManager(backend=backend)

    def cleanup_fails(_self):
        raise OSError("secret cleanup failed")

    monkeypatch.setattr("velix_agent.sandbox.secrets.SecretStore.cleanup", cleanup_fails)
    with pytest.raises(SandboxExecutionError) as raised:
        manager.execute(["controlled"], tmp_path, mode="DEVELOPMENT")

    assert isinstance(raised.value.original_exception, ValueError)
    assert raised.value.cleanup_diagnostics["secret_cleanup"] == "OSError"


def test_clear_failure_retains_ownership_and_registry(monkeypatch, tmp_path) -> None:
    backend = ControlledBackend()
    backend.release.set()
    manager = SandboxManager(backend=backend)
    context = CancellationContext()

    def clear_before_mutation(_execution_id):
        raise RuntimeError("clear ownership failed")

    monkeypatch.setattr(context, "clear_execution", clear_before_mutation)
    result = manager.execute(["controlled"], tmp_path, mode="DEVELOPMENT", cancellation=context)

    assert result.diagnostics["cancellation_context_cleanup"] == "RuntimeError"
    assert not context.termination_confirmed
    assert context.has_active_execution
    assert len(manager.registry.all_ids()) == 1


def test_registry_failure_restores_context_ownership(monkeypatch, tmp_path) -> None:
    backend = ControlledBackend()
    backend.release.set()
    manager = SandboxManager(backend=backend)
    context = CancellationContext()
    original_deregister = manager.registry.deregister

    def deregister_fails(_execution_id):
        raise RuntimeError("registry cleanup failed")

    monkeypatch.setattr(manager.registry, "deregister", deregister_fails)
    result = manager.execute(["controlled"], tmp_path, mode="DEVELOPMENT", cancellation=context)

    assert result.diagnostics["execution_registry_cleanup"] == "RuntimeError"
    assert not context.termination_confirmed
    assert context.has_active_execution
    assert len(manager.registry.all_ids()) == 1
    # Keep the test registry recoverable without forcing deregistration.
    monkeypatch.setattr(manager.registry, "deregister", original_deregister)
