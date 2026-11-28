import abc
import threading

from velix_agent.sandbox.policy import SandboxCapabilities, SandboxPolicy
from velix_agent.sandbox.result import SandboxResult


class SandboxBackend(abc.ABC):
    @classmethod
    @abc.abstractmethod
    def get_capabilities(cls) -> SandboxCapabilities:
        pass

    @abc.abstractmethod
    def execute(
        self,
        command: list[str],
        policy: SandboxPolicy,
        timeout: int = 30,
        cancel_event: threading.Event | None = None,
        execution_id: str | None = None,
    ) -> SandboxResult:
        pass

    def execute_cancellable(
        self,
        command: list[str],
        policy: SandboxPolicy,
        timeout: int,
        cancel_event: threading.Event,
        execution_id: str | None = None,
    ) -> SandboxResult:
        """Execute a sandboxed command with active cancellation support."""
        return self.execute(
            command=command,
            policy=policy,
            timeout=timeout,
            cancel_event=cancel_event,
            execution_id=execution_id,
        )
