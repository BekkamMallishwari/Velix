"""Unit tests for Phase 2.1: ExecutionHandle and ExecutionRegistry."""

from __future__ import annotations

import threading

import pytest

from velix_agent.sandbox.handle import TERMINAL_STATES, ExecutionHandle, ExecutionState
from velix_agent.sandbox.registry import ExecutionRegistry
from velix_agent.sandbox.result import SandboxResult

# =====================================================================
# 1. ExecutionHandle Lifecycle & Validation Tests
# =====================================================================


def test_handle_initialization_and_validation() -> None:
    """ExecutionHandle validates execution_id and sets default initial state."""
    handle = ExecutionHandle(execution_id="exec-123", command=["echo", "hi"])
    assert handle.execution_id == "exec-123"
    assert handle.command == ["echo", "hi"]
    assert handle.state == ExecutionState.PENDING
    assert handle.is_cancelled is False
    assert handle.is_terminal is False
    assert handle.started_at is None
    assert handle.completed_at is None

    # Invalid execution IDs
    with pytest.raises(ValueError, match="non-empty string"):
        ExecutionHandle(execution_id="")
    with pytest.raises(ValueError, match="non-empty string"):
        ExecutionHandle(execution_id="   ")
    with pytest.raises(ValueError, match="non-empty string"):
        ExecutionHandle(execution_id=None)  # type: ignore[arg-type]


def test_handle_lifecycle_normal_completion() -> None:
    """Handle transitions PENDING -> RUNNING -> COMPLETED."""
    handle = ExecutionHandle(execution_id="exec-norm", command=["pytest"])
    assert handle.transition_to_running() is True
    assert handle.state == ExecutionState.RUNNING
    assert handle.started_at is not None

    res = SandboxResult(stdout="passed", stderr="", exit_code=0, command=["pytest"])
    assert handle.transition_to_terminal(ExecutionState.COMPLETED, result=res) is True
    assert handle.state == ExecutionState.COMPLETED
    assert handle.is_terminal is True
    assert handle.completed_at is not None

    # Result retrieval
    assert handle.result(timeout=1.0) == res


def test_handle_lifecycle_failed_exception() -> None:
    """Handle transitions PENDING -> RUNNING -> FAILED with exception."""
    handle = ExecutionHandle(execution_id="exec-err", command=["pytest"])
    assert handle.transition_to_running() is True

    err = RuntimeError("Process crashed")
    assert handle.transition_to_terminal(ExecutionState.FAILED, error=err) is True
    assert handle.state == ExecutionState.FAILED
    assert handle.is_terminal is True

    with pytest.raises(RuntimeError, match="Process crashed"):
        handle.result(timeout=1.0)


def test_handle_lifecycle_timed_out() -> None:
    """Handle transitions PENDING -> RUNNING -> TIMED_OUT."""
    handle = ExecutionHandle(execution_id="exec-to", command=["sleep", "10"])
    handle.transition_to_running()

    res = SandboxResult(
        stdout="", stderr="Command timed out", exit_code=-1, command=["sleep", "10"]
    )
    assert handle.transition_to_terminal(ExecutionState.TIMED_OUT, result=res) is True
    assert handle.state == ExecutionState.TIMED_OUT
    assert handle.is_terminal is True
    assert handle.result().exit_code == -1


def test_handle_cancel_while_pending() -> None:
    """Cancelling a PENDING handle transitions directly to CANCELLED."""
    handle = ExecutionHandle(execution_id="exec-cancel-pending", command=["pytest"])
    assert handle.cancel() is True
    assert handle.state == ExecutionState.CANCELLED
    assert handle.is_cancelled is True
    assert handle.is_terminal is True

    # Transition to running should now fail
    assert handle.transition_to_running() is False
    assert handle.state == ExecutionState.CANCELLED

    # Result is a synthetic cancelled SandboxResult
    res = handle.result(timeout=1.0)
    assert res.cancelled is True
    assert res.exit_code == -2
    assert "cancelled before starting" in res.stderr.lower()


def test_handle_cancel_while_running() -> None:
    """Cancelling a RUNNING handle transitions to CANCELLING, then confirmed CANCELLED."""
    handle = ExecutionHandle(execution_id="exec-cancel-running", command=["sleep", "30"])
    assert handle.transition_to_running() is True

    assert handle.cancel() is True
    assert handle.state == ExecutionState.CANCELLING
    assert handle.is_cancelled is True
    assert handle.is_terminal is False

    # Second cancel on CANCELLING returns False (already cancelling)
    assert handle.cancel() is False
    assert handle.state == ExecutionState.CANCELLING

    # Backend confirms cancellation by transitioning to terminal CANCELLED
    cancel_res = SandboxResult(
        stdout="",
        stderr="Execution cancelled by user.",
        exit_code=-2,
        command=["sleep", "30"],
        cancelled=True,
    )
    assert handle.transition_to_terminal(ExecutionState.CANCELLED, result=cancel_res) is True
    assert handle.state == ExecutionState.CANCELLED
    assert handle.is_terminal is True

    # Result is available
    assert handle.result().cancelled is True


def test_handle_cancel_after_terminal_is_rejected() -> None:
    """Calling cancel on already terminal execution returns False."""
    for term_state in TERMINAL_STATES:
        handle = ExecutionHandle(execution_id=f"exec-{term_state.value}")
        handle.transition_to_running()
        handle.transition_to_terminal(term_state)
        assert handle.is_terminal is True

        # cancel() must return False
        assert handle.cancel() is False


def test_handle_cannot_transition_from_terminal() -> None:
    """Once terminal, further state transitions are rejected."""
    handle = ExecutionHandle(execution_id="exec-irrevocable")
    handle.transition_to_running()
    res1 = SandboxResult(stdout="ok", stderr="", exit_code=0, command=[])
    assert handle.transition_to_terminal(ExecutionState.COMPLETED, result=res1) is True

    # Attempt second transition to another terminal state
    res2 = SandboxResult(stdout="", stderr="err", exit_code=1, command=[])
    assert handle.transition_to_terminal(ExecutionState.FAILED, result=res2) is False
    assert handle.state == ExecutionState.COMPLETED
    assert handle.result() == res1


def test_handle_transition_invalid_terminal_raises() -> None:
    """transition_to_terminal rejects non-terminal states."""
    handle = ExecutionHandle(execution_id="exec-bad-term")
    with pytest.raises(ValueError, match="not a valid terminal state"):
        handle.transition_to_terminal(ExecutionState.RUNNING)


# =====================================================================
# 2. ExecutionRegistry Registration, Scoping, and Query Tests
# =====================================================================


def test_registry_registration_and_get() -> None:
    """Registry correctly stores and retrieves handles by execution_id."""
    registry = ExecutionRegistry()
    handle1 = ExecutionHandle(execution_id="e-1", command=["pytest"])
    handle2 = ExecutionHandle(execution_id="e-2", command=["ruff"])

    registry.register(handle1)
    registry.register(handle2)

    assert registry.get("e-1") is handle1
    assert registry.get("e-2") is handle2
    assert registry.get("non-existent") is None

    assert set(registry.all_ids()) == {"e-1", "e-2"}
    assert registry.active_count() == 2
    assert set(registry.active_ids()) == {"e-1", "e-2"}


def test_registry_rejects_duplicate_active_registration() -> None:
    """Registry refuses to overwrite an active execution with the same ID."""
    registry = ExecutionRegistry()
    h1 = ExecutionHandle(execution_id="dup-1")
    registry.register(h1)

    h2 = ExecutionHandle(execution_id="dup-1")
    with pytest.raises(ValueError, match="already registered and in active state"):
        registry.register(h2)


def test_registry_allows_reregistration_of_terminal_id() -> None:
    """Registry allows re-registering an ID if the previous execution has terminated."""
    registry = ExecutionRegistry()
    h1 = ExecutionHandle(execution_id="re-1")
    registry.register(h1)
    h1.transition_to_terminal(ExecutionState.COMPLETED)

    h2 = ExecutionHandle(execution_id="re-1")
    registry.register(h2)
    assert registry.get("re-1") is h2


def test_registry_scoped_to_internal_ids_only() -> None:
    """Registry validates IDs and prevents arbitrary non-string or whitespace IDs."""
    registry = ExecutionRegistry()

    with pytest.raises(ValueError, match="non-empty string"):
        registry.get("")
    with pytest.raises(ValueError, match="non-empty string"):
        registry.get("   ")
    with pytest.raises(ValueError, match="non-empty string"):
        registry.cancel(12345)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-empty string"):
        registry.deregister("")


# =====================================================================
# 3. Registry Deregistration & Lifecycle Safety Tests
# =====================================================================


def test_registry_deregister_non_terminal_fails_closed() -> None:
    """Deregistering an active (non-terminal) execution raises RuntimeError."""
    registry = ExecutionRegistry()
    handle = ExecutionHandle(execution_id="active-1")
    registry.register(handle)

    # In PENDING state
    with pytest.raises(RuntimeError, match="in non-terminal state 'pending'"):
        registry.deregister("active-1")

    # In RUNNING state
    handle.transition_to_running()
    with pytest.raises(RuntimeError, match="in non-terminal state 'running'"):
        registry.deregister("active-1")

    # In CANCELLING state
    handle.cancel()
    with pytest.raises(RuntimeError, match="in non-terminal state 'cancelling'"):
        registry.deregister("active-1")

    # Still present in registry
    assert registry.get("active-1") is handle


def test_registry_deregister_terminal_succeeds() -> None:
    """Deregistering a terminal execution cleanly removes it."""
    registry = ExecutionRegistry()
    handle = ExecutionHandle(execution_id="term-1")
    registry.register(handle)

    handle.transition_to_running()
    handle.transition_to_terminal(ExecutionState.COMPLETED)

    assert registry.deregister("term-1") is True
    assert registry.get("term-1") is None
    assert "term-1" not in registry.all_ids()

    # Deregistering again returns False (not found)
    assert registry.deregister("term-1") is False


def test_registry_deregister_force_allowed() -> None:
    """Force deregistration is allowed even if non-terminal (for emergency cleanup)."""
    registry = ExecutionRegistry()
    handle = ExecutionHandle(execution_id="force-1")
    registry.register(handle)
    handle.transition_to_running()

    assert registry.deregister("force-1", force=True) is True
    assert registry.get("force-1") is None


# =====================================================================
# 4. Registry Cancellation & cancel_all Tests
# =====================================================================


def test_registry_cancel_specific_execution() -> None:
    """cancel(id) cancels the specific execution and returns accurate boolean."""
    registry = ExecutionRegistry()
    h1 = ExecutionHandle(execution_id="c-1")
    h2 = ExecutionHandle(execution_id="c-2")
    registry.register(h1)
    registry.register(h2)

    h1.transition_to_running()
    h2.transition_to_running()

    # Cancel c-1: newly initiated -> True
    assert registry.cancel("c-1") is True
    assert h1.state == ExecutionState.CANCELLING
    assert h2.state == ExecutionState.RUNNING  # c-2 unaffected!

    # Cancel c-1 again: already cancelling -> False
    assert registry.cancel("c-1") is False

    # Cancel unknown ID -> False
    assert registry.cancel("unknown-id") is False


def test_registry_cancel_all_returns_newly_initiated_count() -> None:
    """cancel_all() signals active executions and returns exact count."""
    registry = ExecutionRegistry()
    h1 = ExecutionHandle(execution_id="a-1")
    h2 = ExecutionHandle(execution_id="a-2")
    h3 = ExecutionHandle(execution_id="a-3")

    registry.register(h1)
    registry.register(h2)
    registry.register(h3)

    h1.transition_to_running()
    h2.transition_to_running()
    # h3 completes normally beforehand
    h3.transition_to_running()
    h3.transition_to_terminal(ExecutionState.COMPLETED)

    # First cancel_all: signals h1 and h2 -> count 2
    assert registry.cancel_all() == 2
    assert h1.state == ExecutionState.CANCELLING
    assert h2.state == ExecutionState.CANCELLING
    assert h3.state == ExecutionState.COMPLETED

    # Second cancel_all: no new cancellations -> count 0
    assert registry.cancel_all() == 0


# =====================================================================
# 5. Bounded Thread Pool & Submit Tests
# =====================================================================


def test_registry_submit_normal_execution() -> None:
    """submit() runs callable in thread pool and marks COMPLETED on return."""
    with ExecutionRegistry(max_workers=4) as registry:

        def _work() -> SandboxResult:
            return SandboxResult(stdout="done", stderr="", exit_code=0, command=["test"])

        handle = registry.submit(execution_id="sub-1", command=["test"], fn=_work)
        res = handle.result(timeout=2.0)

        assert res.stdout == "done"
        assert res.exit_code == 0
        assert handle.state == ExecutionState.COMPLETED
        assert handle.is_terminal is True


def test_registry_submit_timed_out_execution() -> None:
    """submit() detects timeout exit_code / stderr and marks TIMED_OUT."""
    with ExecutionRegistry(max_workers=4) as registry:

        def _work_to() -> SandboxResult:
            return SandboxResult(
                stdout="", stderr="Command timed out", exit_code=-1, command=["test"]
            )

        handle = registry.submit(execution_id="sub-to", command=["test"], fn=_work_to)
        res = handle.result(timeout=2.0)

        assert handle.state == ExecutionState.TIMED_OUT
        assert handle.is_terminal is True
        assert res.exit_code == -1


def test_registry_submit_exception_handling() -> None:
    """submit() catches worker exceptions and marks FAILED."""
    with ExecutionRegistry(max_workers=4) as registry:

        def _work_err() -> SandboxResult:
            raise ValueError("Invalid configuration in worker")

        handle = registry.submit(execution_id="sub-err", command=["test"], fn=_work_err)

        with pytest.raises(ValueError, match="Invalid configuration in worker"):
            handle.result(timeout=2.0)

        assert handle.state == ExecutionState.FAILED
        assert handle.is_terminal is True


def test_registry_submit_pre_cancelled_does_not_execute() -> None:
    """Cancelling handle before worker runs prevents fn execution."""
    registry = ExecutionRegistry(max_workers=1)

    # Saturate the single worker with a slow task
    barrier = threading.Barrier(2)

    def _blocking_task() -> SandboxResult:
        barrier.wait(timeout=2.0)
        return SandboxResult(stdout="unblocked", stderr="", exit_code=0, command=[])

    h_block = registry.submit("blocker", ["wait"], _blocking_task)

    # Submit second task that will queue behind blocker
    executed = False

    def _should_not_run() -> SandboxResult:
        nonlocal executed
        executed = True
        return SandboxResult(stdout="ran", stderr="", exit_code=0, command=[])

    h_queued = registry.submit("queued", ["run"], _should_not_run)

    # Cancel queued task while it is still pending
    assert h_queued.cancel() is True
    assert h_queued.state == ExecutionState.CANCELLED

    # Unblock the worker
    barrier.wait(timeout=2.0)
    h_block.result(timeout=2.0)

    # The queued task should return synthetic cancelled result without executing fn
    res = h_queued.result(timeout=2.0)
    assert res.cancelled is True
    assert res.exit_code == -2
    assert executed is False

    registry.shutdown()


def test_registry_shutdown_behavior() -> None:
    """shutdown() rejects new submissions and cancels active executions."""
    registry = ExecutionRegistry(max_workers=2)
    h = ExecutionHandle(execution_id="shut-1")
    registry.register(h)
    h.transition_to_running()

    registry.shutdown(wait=True, cancel_active=True)
    assert registry.is_closed is True
    assert h.is_cancelled is True

    # New submissions and registrations rejected
    with pytest.raises(RuntimeError, match="ExecutionRegistry is shut down"):
        registry.register(ExecutionHandle(execution_id="shut-2"))

    with pytest.raises(RuntimeError, match="ExecutionRegistry is shut down"):
        registry.submit("shut-3", ["cmd"], lambda: SandboxResult("", "", 0, []))


# =====================================================================
# 6. Multithreaded Contention & Concurrency Tests
# =====================================================================


def test_registry_multithreaded_contention() -> None:
    """50 concurrent threads registering, checking, cancelling, and completing handles."""
    registry = ExecutionRegistry(max_workers=16)
    num_threads = 50
    barrier = threading.Barrier(num_threads)
    errors: list[Exception] = []

    def _contender(thread_idx: int) -> None:
        try:
            eid = f"concurrent-{thread_idx}"
            handle = ExecutionHandle(execution_id=eid, command=["test"])

            barrier.wait(timeout=5.0)

            # Register
            registry.register(handle)
            assert registry.get(eid) is handle

            # Transition
            assert handle.transition_to_running() is True

            # Mixed action: even threads complete, odd threads get cancelled
            if thread_idx % 2 == 0:
                res = SandboxResult(stdout="ok", stderr="", exit_code=0, command=["test"])
                assert handle.transition_to_terminal(ExecutionState.COMPLETED, result=res) is True
                assert registry.deregister(eid) is True
            else:
                assert registry.cancel(eid) is True
                res_c = SandboxResult(
                    stdout="", stderr="cancelled", exit_code=-2, command=["test"], cancelled=True
                )
                assert (
                    handle.transition_to_terminal(ExecutionState.CANCELLED, result=res_c) is True
                )
                assert registry.deregister(eid) is True

        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=_contender, args=(i,)) for i in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert errors == [], f"Errors occurred during concurrency test: {errors}"
    assert registry.active_count() == 0
    registry.shutdown()


def test_repeated_and_racing_cancellations() -> None:
    """Racing multiple threads calling cancel on the same execution simultaneously."""
    handle = ExecutionHandle(execution_id="race-cancel", command=["sleep"])
    handle.transition_to_running()

    num_threads = 20
    barrier = threading.Barrier(num_threads)
    results: list[bool] = []
    lock = threading.Lock()

    def _racer() -> None:
        barrier.wait(timeout=5.0)
        c_res = handle.cancel()
        with lock:
            results.append(c_res)

    threads = [threading.Thread(target=_racer) for _ in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    # Exactly one thread should succeed in initiating cancellation (returning True)
    assert results.count(True) == 1
    assert results.count(False) == num_threads - 1
    assert handle.state == ExecutionState.CANCELLING
    assert handle.is_cancelled is True
