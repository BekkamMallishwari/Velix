"""Dynamic test runner executing within sandboxed workspaces."""

from __future__ import annotations

import shlex
import time
from pathlib import Path

from velix_agent.core.logging import get_logger
from velix_agent.sandbox.manager import SandboxManager
from velix_agent.sandbox.result import SandboxError, SandboxResult
from velix_agent.test_runner.detector import detect_test_framework
from velix_agent.test_runner.models import TestFramework, TestRunResult

logger = get_logger("test_runner")


class DynamicTestRunner:
    """Executes tests safely inside a workspace boundary using the SandboxManager."""

    def __init__(
        self,
        sandbox_manager: SandboxManager,
        workspace_root: Path | str,
        timeout: int = 30,
        max_output_size: int = 16_000,
    ) -> None:
        self.sandbox_manager = sandbox_manager
        self.workspace_root = Path(workspace_root).resolve()
        self.timeout = timeout
        self.max_output_size = max_output_size

    def run_tests(self, command: list[str] | str | None = None) -> TestRunResult:
        """Run tests inside the sandboxed workspace.

        Parameters
        ----------
        command:
            Explicit test command to run. If None, the project framework is
            detected automatically.
        """
        start_time = time.perf_counter()

        if not self.workspace_root.is_dir():
            duration = time.perf_counter() - start_time
            return TestRunResult(
                framework=TestFramework.UNKNOWN, command=[], exit_code=-1,
                stdout="", stderr="Workspace is missing or inactive.",
                duration=duration, passed=False,
                summary="Test execution rejected: workspace is unavailable.",
            )

        if command:
            cmd_list = shlex.split(command) if isinstance(command, str) else list(command)
            framework = TestFramework.CUSTOM
        else:
            framework, cmd_list = detect_test_framework(self.workspace_root)
            if framework == TestFramework.UNKNOWN or not cmd_list:
                duration = time.perf_counter() - start_time
                return TestRunResult(
                    framework=TestFramework.UNKNOWN,
                    command=[],
                    exit_code=1,
                    stdout="",
                    stderr="No test framework detected and no explicit test command provided.",
                    duration=duration,
                    passed=False,
                    summary="No test framework detected.",
                )

        logger.info("Executing test command: %s (framework: %s)", cmd_list, framework)

        try:
            res: SandboxResult = self.sandbox_manager.execute(
                command=cmd_list,
                workspace_root=self.workspace_root,
                timeout=self.timeout,
            )
        except SandboxError as e:
            duration = time.perf_counter() - start_time
            logger.error("Sandbox execution rejected test command: %s", e)
            return TestRunResult(
                framework=framework,
                command=cmd_list,
                exit_code=-1,
                stdout="",
                stderr=f"Sandbox error: {e}",
                duration=duration,
                passed=False,
                summary=f"Sandbox rejected execution: {e}",
            )
        except Exception as e:
            duration = time.perf_counter() - start_time
            logger.exception("Unexpected error executing tests")
            return TestRunResult(
                framework=framework,
                command=cmd_list,
                exit_code=-1,
                stdout="",
                stderr=f"Unexpected error: {e}",
                duration=duration,
                passed=False,
                summary=f"Unexpected failure: {e}",
            )

        duration = res.duration if res.duration > 0 else (time.perf_counter() - start_time)
        is_timeout = res.exit_code == -1 and "timed out" in res.stderr.lower()

        # Output truncation bounding
        stdout = res.stdout
        stderr = res.stderr
        truncated = False
        if len(stdout) > self.max_output_size:
            stdout = stdout[: self.max_output_size] + "\n...[Output truncated]..."
            truncated = True
        if len(stderr) > self.max_output_size:
            stderr = stderr[: self.max_output_size] + "\n...[Stderr truncated]..."
            truncated = True

        passed = res.exit_code == 0 and not is_timeout

        # Generate concise summary
        summary = self._summarize_result(stdout, stderr, res.exit_code, passed, is_timeout)

        return TestRunResult(
            framework=framework,
            command=cmd_list,
            exit_code=res.exit_code,
            stdout=stdout,
            stderr=stderr,
            duration=duration,
            passed=passed,
            timeout=is_timeout,
            truncated=truncated,
            summary=summary,
            metadata={"security_events": res.security_events},
        )

    @staticmethod
    def _summarize_result(
        stdout: str, stderr: str, exit_code: int, passed: bool, is_timeout: bool
    ) -> str:
        """Extract a readable one-line summary from test output."""
        if is_timeout:
            return "Test run timed out."
        if passed:
            # Look for pytest summary like '=== 2 passed in 0.05s ==='
            for line in reversed(stdout.splitlines()):
                if "passed" in line and "=" in line:
                    return line.strip("= ")
            return "All tests passed successfully."

        # Failed: look for pytest or unittest failure summary line
        combined = (stdout + "\n" + stderr).splitlines()
        for line in reversed(combined):
            stripped = line.strip("= ")
            if "failed" in stripped or "ERROR" in stripped or "FAILED" in stripped:
                return stripped

        return f"Tests failed with exit code {exit_code}."
