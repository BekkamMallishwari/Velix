"""Execution handle and state models for sandbox command executions."""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from velix_agent.sandbox.result import SandboxResult


class ExecutionState(StrEnum):
    """Lifecycle states of an execution."""

    PENDING = "pending"
    RUNNING = "running"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


TERMINAL_STATES: frozenset[ExecutionState] = frozenset(
    {
        ExecutionState.COMPLETED,
        ExecutionState.FAILED,
        ExecutionState.CANCELLED,
        ExecutionState.TIMED_OUT,
    }
)


class ExecutionHandle:
    """Thread-safe handle for tracking and controlling a sandbox execution.

    State transitions:
      PENDING -> RUNNING -> COMPLETED / FAILED / TIMED_OUT
      PENDING -> CANCELLED (if cancelled before starting)
      RUNNING -> CANCELLING -> CANCELLED / COMPLETED / FAILED / TIMED_OUT

    Terminal states:
      COMPLETED, FAILED, CANCELLED, TIMED_OUT
      Once in a terminal state, no further transitions are permitted.
    """

    def __init__(
        self,
        execution_id: str,
        command: list[str] | None = None,
        cancel_event: threading.Event | None = None,
        future: Future[SandboxResult] | None = None,
    ) -> None:
        if not isinstance(execution_id, str) or not execution_id.strip():
            raise ValueError(f"execution_id must be a non-empty string, got {execution_id!r}")

        self.execution_id = execution_id.strip()
        self.command: list[str] = list(command) if command is not None else []
        self.cancel_event: threading.Event = (
            cancel_event if cancel_event is not None else threading.Event()
        )
        self._future: Future[SandboxResult] = future if future is not None else Future()
        self._state: ExecutionState = ExecutionState.PENDING
        self._lock = threading.RLock()
        self._created_at: float = time.monotonic()
        self._started_at: float | None = None
        self._completed_at: float | None = None
        self._result: SandboxResult | None = None
        self._error: BaseException | None = None

    @property
    def state(self) -> ExecutionState:
        """Return the current execution state."""
        with self._lock:
            return self._state

    @property
    def is_cancelled(self) -> bool:
        """Return True if cancellation was requested (cancel_event is set)."""
        return self.cancel_event.is_set()

    @property
    def is_terminal(self) -> bool:
        """Return True if the execution has reached a final, terminal state."""
        with self._lock:
            return self._state in TERMINAL_STATES

    @property
    def created_at(self) -> float:
        return self._created_at

    @property
    def started_at(self) -> float | None:
        with self._lock:
            return self._started_at

    @property
    def completed_at(self) -> float | None:
        with self._lock:
            return self._completed_at

    def cancel(self) -> bool:
        """Request cancellation of this execution.

        Returns:
            True if cancellation was newly initiated (transitioned from PENDING
            or RUNNING to CANCELLING or CANCELLED).
            False if the execution is already CANCELLING or in a terminal state.
        """
        with self._lock:
            if self._state in TERMINAL_STATES or self._state == ExecutionState.CANCELLING:
                return False

            self.cancel_event.set()

            if self._state == ExecutionState.PENDING:
                self._state = ExecutionState.CANCELLED
                self._completed_at = time.monotonic()
                if not self._future.done():
                    from velix_agent.sandbox.result import SandboxResult

                    synthetic = SandboxResult(
                        stdout="",
                        stderr="Execution cancelled before starting.",
                        exit_code=-2,
                        command=self.command,
                        execution_id=self.execution_id,
                        cancelled=True,
                    )
                    self._result = synthetic
                    self._future.set_result(synthetic)
            else:  # RUNNING
                self._state = ExecutionState.CANCELLING

            return True

    def transition_to_running(self) -> bool:
        """Transition execution from PENDING to RUNNING.

        Returns:
            True if transitioned to RUNNING.
            False if already cancelled while PENDING or not in PENDING state.
        """
        with self._lock:
            if self._state != ExecutionState.PENDING:
                return False
            if self.cancel_event.is_set():
                # Cancelled while pending
                self._state = ExecutionState.CANCELLED
                self._completed_at = time.monotonic()
                return False

            self._state = ExecutionState.RUNNING
            self._started_at = time.monotonic()
            return True

    def transition_to_terminal(
        self,
        terminal_state: ExecutionState,
        result: SandboxResult | None = None,
        error: BaseException | None = None,
    ) -> bool:
        """Transition execution to a terminal state.

        Parameters
        ----------
        terminal_state:
            Must be one of TERMINAL_STATES (COMPLETED, FAILED, CANCELLED, TIMED_OUT).
        result:
            The SandboxResult on normal/cancelled/timed_out completion.
        error:
            Exception raised during execution, if any.

        Returns:
            True if successfully transitioned to terminal_state.
            False if the execution was already in a terminal state.
        """
        if terminal_state not in TERMINAL_STATES:
            raise ValueError(f"State '{terminal_state}' is not a valid terminal state.")

        with self._lock:
            if self._state in TERMINAL_STATES:
                return False

            self._state = terminal_state
            self._completed_at = time.monotonic()
            self._result = result
            self._error = error

            if not self._future.done():
                if error is not None:
                    self._future.set_exception(error)
                elif result is not None:
                    self._future.set_result(result)
                else:
                    from velix_agent.sandbox.result import SandboxResult

                    fallback = SandboxResult(
                        stdout="",
                        stderr="",
                        exit_code=-1 if terminal_state != ExecutionState.COMPLETED else 0,
                        command=self.command,
                        execution_id=self.execution_id,
                        cancelled=(terminal_state == ExecutionState.CANCELLED),
                    )
                    self._result = fallback
                    self._future.set_result(fallback)

            return True

    def result(self, timeout: float | None = None) -> SandboxResult:
        """Block until execution completes and return the SandboxResult.

        Raises:
            TimeoutError: If execution does not complete within timeout seconds.
            Exception: If execution terminated with an unhandled exception.
        """
        return self._future.result(timeout=timeout)
