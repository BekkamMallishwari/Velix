"""Tool for securely executing shell commands within the sandbox."""

import inspect
from pathlib import Path
from typing import Any

from velix_agent.sandbox.manager import SandboxManager
from velix_agent.sandbox.result import SandboxError, SandboxExecutionError
from velix_agent.tools.base import Tool, ToolResult


class RunCommandTool(Tool):
    """Executes a command safely within the sandbox."""

    def __init__(self, sandbox: SandboxManager, workspace_root: Path | str) -> None:
        self.sandbox = sandbox
        try:
            self.workspace_root = self.sandbox._validate_workspace_root(workspace_root)
        except SandboxError as e:
            raise ValueError(f"Invalid workspace root: {e}") from e

    @property
    def name(self) -> str:
        return "run_command"

    @property
    def description(self) -> str:
        return "Executes a shell command safely within the configured sandbox."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "command": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "The command and its arguments as a list of strings, e.g. ['ls', '-la']."
                    ),
                },
            },
            "required": ["command"],
        }

    def execute(self, **kwargs: Any) -> ToolResult:
        command = kwargs.get("command")
        if not command:
            return ToolResult(status="error", error="Missing required argument: 'command'")
        if not isinstance(command, list):
            return ToolResult(
                status="error",
                error="'command' must be a list of strings (e.g. ['ls', '-la']).",
            )
        if not all(isinstance(c, str) for c in command):
            return ToolResult(
                status="error",
                error="Every element of 'command' must be a string.",
            )

        try:
            # We strictly pass the command to the sandbox manager
            cancellation = kwargs.get("cancellation")
            if cancellation is None:
                result = self.sandbox.execute(
                    command=command, workspace_root=self.workspace_root
                )
            else:
                call_kwargs: dict[str, Any] = {
                    "command": command,
                    "workspace_root": self.workspace_root,
                }
                if "cancellation" in inspect.signature(self.sandbox.execute).parameters:
                    call_kwargs["cancellation"] = cancellation
                result = self.sandbox.execute(**call_kwargs)

            if result.exit_code == -1 and "timed out" in result.stderr.lower():
                return ToolResult(
                    status="error",
                    error="Command timed out",
                    data={
                        "command": result.command,
                        "exit_code": result.exit_code,
                        "stdout": result.stdout,
                        "stderr": result.stderr,
                    }
                )

            if result.lifecycle_cleanup_failed:
                return ToolResult(
                    status="error",
                    error="Sandbox execution completed but lifecycle cleanup failed.",
                    data={
                        "command": result.command,
                        "exit_code": result.exit_code,
                        "stdout": result.stdout,
                        "stderr": result.stderr,
                        "diagnostics": dict(result.diagnostics),
                        "lifecycle_cleanup_failed": True,
                    },
                )

            return ToolResult(
                status="success",
                data={
                    "command": result.command,
                    "exit_code": result.exit_code,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "success": result.exit_code == 0,
                    "diagnostics": dict(result.diagnostics),
                    "lifecycle_cleanup_failed": result.lifecycle_cleanup_failed,
                },
            )
        except SandboxExecutionError as e:
            return ToolResult(
                status="error",
                error="Sandbox execution failed; lifecycle cleanup was incomplete.",
                data={
                    "failure_category": "sandbox_execution_and_cleanup",
                    "original_exception_type": type(e.original_exception).__name__,
                    "original_exception_message": str(e.original_exception),
                    "cleanup_diagnostics": dict(e.cleanup_diagnostics),
                    "execution_id": e.execution_id,
                    "combined_failure": True,
                    "lifecycle_cleanup_failed": True,
                },
                metadata={
                    "original_exception": e.original_exception,
                    "original_exception_message": str(e.original_exception),
                    "cleanup_diagnostics": dict(e.cleanup_diagnostics),
                    "command": list(command),
                },
            )
        except SandboxError as e:
            # Keep a structured result for callers that inspect tool output, while
            # retaining the error status so orchestration cannot treat rejection as
            # successful execution.
            return ToolResult(
                status="error",
                error=f"Sandbox rejected execution: {e!s}",
                data={
                    "command": command,
                    "exit_code": None,
                    "stdout": "",
                    "stderr": str(e),
                    "success": False,
                },
            )
        except Exception as e:
            return ToolResult(status="error", error=f"Unexpected error executing command: {e!s}")
