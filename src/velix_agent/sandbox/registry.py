"""In-process thread-safe registry for active sandbox executions."""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from velix_agent.core.logging import get_logger
from velix_agent.sandbox.handle import ExecutionHandle, ExecutionState

if TYPE_CHECKING:
    from velix_agent.sandbox.result import SandboxResult

logger = get_logger("sandbox.registry")


class ExecutionRegistry:
    """Thread-safe registry for managing and cancelling active sandbox executions.

    Guarantees:
      - Internal tracking by unique execution_id only (no PIDs accepted or exposed).
      - Thread-safe registration, lookup, cancellation, and deregistration.
      - Deregistration is strictly permitted only after an execution is terminal.
      - Bounded thread pool execution with safe, clean shutdown.
      - cancel() returns True only if cancellation was newly initiated.
      - cancel_all() returns the count of executions whose cancellation was newly initiated.
    """

    DEFAULT_MAX_WORKERS: int = 16

    def __init__(self, max_workers: int = DEFAULT_MAX_WORKERS) -> None:
        if max_workers <= 0:
            raise ValueError(f"max_workers must be positive, got {max_workers}")

        self._max_workers = max_workers
        self._lock = threading.RLock()
        self._executions: dict[str, ExecutionHandle] = {}
        self._closed: bool = False
        self._executor: ThreadPoolExecutor | None = None

    @property
    def max_workers(self) -> int:
        return self._max_workers

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def _get_executor(self) -> ThreadPoolExecutor:
        """Return or lazily initialize the bounded thread pool executor."""
        with self._lock:
            if self._closed:
                raise RuntimeError("ExecutionRegistry is shut down.")
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix="velix-sandbox-exec",
                )
            return self._executor

    @staticmethod
    def _validate_execution_id(execution_id: str) -> str:
        if not isinstance(execution_id, str) or not execution_id.strip():
            raise ValueError(f"execution_id must be a non-empty string, got {execution_id!r}")
        return execution_id.strip()

    def register(self, handle: ExecutionHandle) -> None:
        """Register an active execution handle.

        Raises:
            RuntimeError: If the registry is shut down.
            ValueError: If an execution with the same ID is already registered and active.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("ExecutionRegistry is shut down.")

            eid = handle.execution_id
            existing = self._executions.get(eid)
            if existing is not None and not existing.is_terminal:
                raise ValueError(
                    f"Execution '{eid}' is already registered "
                    f"and in active state '{existing.state}'."
                )

            self._executions[eid] = handle
            logger.debug("Registered execution '%s' in state '%s'", eid, handle.state)

    def deregister(self, execution_id: str, force: bool = False) -> bool:
        """Remove a terminal execution handle from the registry.

        Parameters
        ----------
        execution_id:
            The unique execution ID.
        force:
            If True, removes the execution even if non-terminal (e.g. during shutdown).

        Returns:
            True if removed, False if not found.

        Raises:
            RuntimeError: If execution is in a non-terminal state and force is False.
        """
        eid = self._validate_execution_id(execution_id)
        with self._lock:
            handle = self._executions.get(eid)
            if handle is None:
                return False

            if not handle.is_terminal and not force:
                raise RuntimeError(
                    f"Cannot deregister execution '{eid}': "
                    f"execution is in non-terminal state '{handle.state}'."
                )

            del self._executions[eid]
            logger.debug("Deregistered execution '%s'", eid)
            return True

    def get(self, execution_id: str) -> ExecutionHandle | None:
        """Retrieve an execution handle by ID, or None if not found."""
        eid = self._validate_execution_id(execution_id)
        with self._lock:
            return self._executions.get(eid)

    def cancel(self, execution_id: str) -> bool:
        """Request cancellation for a specific execution ID.

        Returns:
            True if cancellation was newly initiated.
            False if execution was not found, already cancelling, or already terminal.
        """
        eid = self._validate_execution_id(execution_id)
        with self._lock:
            handle = self._executions.get(eid)
            if handle is None:
                return False
            return handle.cancel()

    def cancel_all(self) -> int:
        """Request cancellation for all currently active executions.

        Returns:
            Count of executions for which cancellation was newly initiated.
        """
        with self._lock:
            active_handles = [h for h in self._executions.values() if not h.is_terminal]

        count = 0
        for handle in active_handles:
            if handle.cancel():
                count += 1
        return count

    def active_count(self) -> int:
        """Return the number of registered executions currently in non-terminal states."""
        with self._lock:
            return sum(1 for h in self._executions.values() if not h.is_terminal)

    def active_ids(self) -> list[str]:
        """Return a list of execution IDs currently in non-terminal states."""
        with self._lock:
            return [eid for eid, h in self._executions.items() if not h.is_terminal]

    def all_ids(self) -> list[str]:
        """Return all registered execution IDs."""
        with self._lock:
            return list(self._executions.keys())

    def submit(
        self,
        execution_id: str,
        command: list[str],
        fn: Callable[..., SandboxResult],
        *args: Any,
        **kwargs: Any,
    ) -> ExecutionHandle:
        """Submit a callable execution to the bounded thread pool.

        Registers an ExecutionHandle, executes fn(*args, **kwargs) in the thread pool,
        tracks lifecycle state transitions, and marks the handle terminal on completion.

        Returns:
            The registered ExecutionHandle.
        """
        eid = self._validate_execution_id(execution_id)
        handle = ExecutionHandle(execution_id=eid, command=command)
        self.register(handle)

        executor = self._get_executor()

        def _worker() -> SandboxResult:
            if not handle.transition_to_running():
                # Cancelled while pending
                from velix_agent.sandbox.result import SandboxResult

                res = SandboxResult(
                    stdout="",
                    stderr="Execution cancelled before starting.",
                    exit_code=-2,
                    command=handle.command,
                    execution_id=eid,
                    cancelled=True,
                )
                handle.transition_to_terminal(ExecutionState.CANCELLED, result=res)
                return res

            try:
                res = fn(*args, **kwargs)
                if getattr(res, "cancelled", False):
                    handle.transition_to_terminal(ExecutionState.CANCELLED, result=res)
                elif res.exit_code == -1 and "timed out" in res.stderr.lower():
                    handle.transition_to_terminal(ExecutionState.TIMED_OUT, result=res)
                else:
                    handle.transition_to_terminal(ExecutionState.COMPLETED, result=res)
                return res
            except Exception as exc:
                handle.transition_to_terminal(ExecutionState.FAILED, error=exc)
                raise

        executor.submit(_worker)
        return handle

    def shutdown(self, wait: bool = True, cancel_active: bool = True) -> None:
        """Shut down the registry and its thread pool executor.

        Parameters
        ----------
        wait:
            Whether to wait for pending futures to complete.
        cancel_active:
            Whether to signal cancellation to all active executions.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            executor = self._executor

        if cancel_active:
            self.cancel_all()

        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=cancel_active)

    def __enter__(self) -> ExecutionRegistry:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.shutdown(wait=True, cancel_active=True)
