from dataclasses import dataclass, field
from typing import Any

OUTPUT_TRUNCATION_MARKER = "\n...[TRUNCATED: Output exceeded maximum size limit]..."


@dataclass
class SandboxResult:
    stdout: str
    stderr: str
    exit_code: int
    command: list[str]
    execution_id: str = ""
    backend: str = ""
    duration: float = 0.0
    cancelled: bool = False
    resource_usage: dict[str, Any] = field(default_factory=dict)
    security_events: list[str] = field(default_factory=list)
    truncation_status: dict[str, bool] = field(default_factory=dict)
    diagnostics: dict[str, str] = field(default_factory=dict)
    lifecycle_cleanup_failed: bool = False


class SandboxError(Exception):
    """Exception raised when the sandbox fails to initialize or execute."""

    pass


class UnsupportedPlatformError(SandboxError):
    """Exception raised when running on an unsupported operating system platform."""

    pass


class SandboxExecutionError(SandboxError):
    """Backend failure accompanied by one or more lifecycle cleanup failures."""

    def __init__(
        self,
        original_exception: BaseException,
        cleanup_diagnostics: dict[str, str],
        execution_id: str = "",
    ) -> None:
        self.original_exception = original_exception
        self.cleanup_diagnostics = dict(cleanup_diagnostics)
        self.execution_id = execution_id
        super().__init__(
            "Sandbox execution failed and lifecycle cleanup was incomplete: "
            f"{type(original_exception).__name__}"
        )
