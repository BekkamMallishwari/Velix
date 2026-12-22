"""Shared cancellation state for one autonomous execution."""

from __future__ import annotations

import threading
from collections.abc import Callable

from velix_agent.core.logging import get_logger

logger = get_logger("core.cancellation")


class CancellationContextClosedError(RuntimeError):
    """Raised when a cancelled context is reused for another execution."""


class CancellationContext:
    """Coordinate one autonomous task's cancellation with one sandbox execution.

    A context has one terminal lifecycle. Once cancelled, it must not be reused
    for another autonomous task; create a fresh context instead.
    """

    def __init__(self) -> None:
        self._event = threading.Event()
        self._termination_event = threading.Event()
        self._lock = threading.RLock()
        self._execution_id: str | None = None
        self._cancel_execution: Callable[[str], bool] | None = None
        self._fallback_cancel_execution: Callable[[str], bool] | None = None
        self._callback_error: BaseException | None = None
        self._fallback_error: BaseException | None = None
        self._signal_delivered = False
        self._termination_confirmed = False
        self._cleanup_errors: dict[str, BaseException] = {}
        self._cleared_execution_id: str | None = None
        self._ownership_unresolved = False
        self._lifecycle_version = 0

    @property
    def event(self) -> threading.Event:
        return self._event

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def register_execution(
        self,
        execution_id: str,
        cancel_execution: Callable[[str], bool],
        fallback_cancel_execution: Callable[[str], bool] | None = None,
    ) -> None:
        with self._lock:
            if self._event.is_set():
                raise CancellationContextClosedError(
                    "Cannot register execution on a cancelled context."
                )
            self._execution_id = execution_id
            self._cancel_execution = cancel_execution
            self._fallback_cancel_execution = fallback_cancel_execution
            self._callback_error = None
            self._fallback_error = None
            self._signal_delivered = False
            self._termination_confirmed = False
            self._cleanup_errors.clear()
            self._cleared_execution_id = None
            self._ownership_unresolved = False
            self._termination_event.clear()
            self._lifecycle_version += 1

    def clear_execution(self, execution_id: str) -> None:
        with self._lock:
            if self._execution_id == execution_id:
                self._execution_id = None
                self._cancel_execution = None
                self._fallback_cancel_execution = None
                self._cleared_execution_id = execution_id

    def owns_execution(self, execution_id: str) -> bool:
        """Return whether this context still owns exactly ``execution_id``."""
        with self._lock:
            return self._execution_id == execution_id

    def restore_execution(
        self,
        execution_id: str,
        cancel_execution: Callable[[str], bool],
        fallback_cancel_execution: Callable[[str], bool] | None = None,
    ) -> bool:
        """Restore ownership only when no newer execution has replaced it."""
        with self._lock:
            if self._execution_id not in (None, execution_id):
                return False
            self._execution_id = execution_id
            self._cancel_execution = cancel_execution
            self._fallback_cancel_execution = fallback_cancel_execution
            self._ownership_unresolved = False
            return True

    def mark_ownership_unresolved(self, execution_id: str, error: BaseException) -> None:
        """Keep cancellation fail-closed when exact ownership cannot be restored."""
        with self._lock:
            self._ownership_unresolved = True
            self._cleanup_errors["ownership_unresolved"] = error

    def record_cleanup_error(self, name: str, error: BaseException) -> None:
        with self._lock:
            self._cleanup_errors[name] = error

    def cancel(self) -> bool:
        with self._lock:
            already_cancelled = self._event.is_set()
            self._event.set()
            self._lifecycle_version += 1
            execution_id = self._execution_id
            cancel_execution = self._cancel_execution
            fallback_cancel_execution = self._fallback_cancel_execution
        delivered = execution_id is None
        if execution_id is not None and cancel_execution is not None:
            try:
                delivered = bool(cancel_execution(execution_id))
            except Exception as exc:
                # The event is already set, so cooperative backends still receive
                # the cancellation signal. Keep the exception for diagnostics,
                # but do not let a callback failure strand the caller in cancel().
                with self._lock:
                    self._callback_error = exc
                logger.exception(
                    "Cancellation callback failed for the active execution; "
                    "the cancellation event remains set."
                )
                if fallback_cancel_execution is not None:
                    try:
                        delivered = bool(fallback_cancel_execution(execution_id))
                    except Exception as fallback_exc:
                        with self._lock:
                            self._fallback_error = fallback_exc
                        logger.exception("Cancellation fallback also failed.")
        elif execution_id is not None and fallback_cancel_execution is not None and not delivered:
            try:
                delivered = bool(fallback_cancel_execution(execution_id))
            except Exception as fallback_exc:
                with self._lock:
                    self._fallback_error = fallback_exc
                logger.exception("Cancellation fallback also failed.")
        with self._lock:
            self._signal_delivered = delivered
        return not already_cancelled

    @property
    def signal_delivered(self) -> bool:
        with self._lock:
            return self._signal_delivered

    @property
    def termination_confirmed(self) -> bool:
        with self._lock:
            return self._termination_confirmed

    @property
    def has_active_execution(self) -> bool:
        with self._lock:
            return self._execution_id is not None or self._ownership_unresolved

    @property
    def diagnostics(self) -> dict[str, BaseException]:
        with self._lock:
            return {
                name: error for name, error in (
                    ("callback_error", self._callback_error),
                    ("fallback_error", self._fallback_error),
                *self._cleanup_errors.items(),
                ) if error is not None
            }

    def termination_snapshot(self) -> int:
        """Capture lifecycle state for an atomic confirmation attempt."""
        with self._lock:
            return self._lifecycle_version

    def confirm_termination_if_unchanged(
        self, execution_id: str, snapshot: int
    ) -> bool:
        """Confirm only if ownership and lifecycle state are unchanged.

        This method shares the cancellation lock with ``cancel``. Whichever
        operation acquires the lock first deterministically wins; a later
        cancellation cannot retroactively invalidate a confirmed execution.
        """
        with self._lock:
            owns_execution = self._execution_id == execution_id or (
                self._execution_id is None and self._cleared_execution_id == execution_id
            )
            # Registration may have failed before this context recorded an
            # execution. In that case there is no ownership to confirm, and
            # the manager can safely complete registry cleanup.
            no_recorded_ownership = (
                self._execution_id is None and self._cleared_execution_id is None
            )
            if (not owns_execution and not no_recorded_ownership) or (
                snapshot != self._lifecycle_version
            ):
                return False
            self._termination_confirmed = True
            self._termination_event.set()
            return True

    def wait_for_termination(self, timeout: float) -> bool:
        """Wait a bounded interval for the registered execution to terminate."""
        if timeout < 0:
            raise ValueError("timeout must be non-negative")
        with self._lock:
            if self._termination_confirmed:
                return True
            if self._execution_id is None and not self._ownership_unresolved:
                return True
            if self._ownership_unresolved:
                return False
        return self._termination_event.wait(timeout)

    @property
    def callback_error(self) -> BaseException | None:
        """Return the last callback failure for diagnostics, if any."""
        with self._lock:
            return self._callback_error
