"""Multi-suite test orchestration for VelixAgent.

Coordinates sequential execution of lint, unit, integration, and E2E suites
inside the active sandbox with strict command validation and fail-fast handling.
"""

from __future__ import annotations

import contextlib
import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path

from velix_agent.core.logging import get_logger
from velix_agent.sandbox.manager import SandboxManager
from velix_agent.test_runner.detector import detect_test_framework, find_workspace_python
from velix_agent.test_runner.models import (
    MultiSuiteResult,
    SuiteType,
    TestFramework,
    TestRunResult,
    TestSuite,
    sort_test_suites,
)
from velix_agent.test_runner.runner import DynamicTestRunner

logger = get_logger("test_runner.multi_suite")

DISALLOWED_SHELL_INJECTION_CHARS: frozenset[str] = frozenset(
    {";", "&", "|", "`", "$", ">", "<", "\n", "\r"}
)

ALLOWED_PYTHON_MODULES: frozenset[str] = frozenset(
    {"pytest", "unittest", "ruff", "flake8", "mypy"}
)

ALLOWED_STANDALONE_BINARIES: frozenset[str] = frozenset(
    {"pytest", "unittest", "ruff", "flake8", "mypy", "npm"}
)

ALLOWED_VENV_NAMES: tuple[str, ...] = (".venv", "venv")

# Canonical names Python uses when looking up itself via shutil.which.
_PYTHON_WHICH_NAMES: tuple[str, ...] = (
    "python3", "python",
    "python3.14", "python3.13", "python3.12", "python3.11", "python3.10",
)


def _trusted_system_python_resolved() -> frozenset[str]:
    """Return the set of real (fully resolved) paths for every trusted system Python.

    Resolves symlinks for ``sys.executable`` and all ``shutil.which`` variants so
    that any symlink alias of the same interpreter binary is recognised as trusted.
    Comparisons are always done on resolved paths to defeat symlink-based spoofing.
    """
    candidates: list[str] = [sys.executable]
    for name in _PYTHON_WHICH_NAMES:
        found = shutil.which(name)
        if found:
            candidates.append(found)

    resolved: set[str] = set()
    for c in candidates:
        if not c:
            continue
        with contextlib.suppress(OSError, RuntimeError):
            resolved.add(str(Path(c).resolve()))
    return frozenset(resolved)


def is_workspace_venv_path(
    exe_path: Path | str, workspace_root: Path | str | None = None
) -> bool:
    """Return True if exe_path resides strictly inside an approved workspace virtualenv."""
    raw = Path(exe_path)

    # Must contain a recognizable virtualenv directory component
    if not any(v in raw.parts for v in ALLOWED_VENV_NAMES):
        return False

    # Prevent parent directory traversal
    if ".." in raw.parts:
        return False

    if workspace_root is None:
        # For absolute paths: resolve and check that the resolved path still contains
        # a venv component (protects against traversal to outside-venv targets).
        if raw.is_absolute():
            try:
                resolved_parts = Path(raw.resolve()).parts
                return any(v in resolved_parts for v in ALLOWED_VENV_NAMES)
            except (OSError, RuntimeError):
                return False
        # For relative paths: require the path to start strictly with .venv or venv
        return len(raw.parts) >= 2 and raw.parts[0] in ALLOWED_VENV_NAMES

    ws = Path(workspace_root).resolve()
    try:
        resolved = raw.resolve()
        # Verify resolved path is strictly within the workspace
        resolved.relative_to(ws)

        # Verify resolved path is strictly within a .venv or venv subfolder
        for venv_name in ALLOWED_VENV_NAMES:
            venv_dir = (ws / venv_name).resolve()
            if venv_dir.is_dir():
                try:
                    resolved.relative_to(venv_dir)
                    return True
                except ValueError:
                    continue
        return False
    except (ValueError, OSError, RuntimeError):
        return False


def is_safe_command(
    command: list[str], workspace_root: Path | str | None = None
) -> bool:
    """Validate that a command contains no shell injection and invokes trusted tools.

    Guarantees:
      - Shell injection delimiters (`;`, `&`, `|`, `` ` ``, `$`, `>`, `<`, newlines) are rejected.
      - Legitimate pytest grouping expressions (`-k "(test_a or test_b)"`) are permitted.
      - Path-qualified executables (e.g. `./evil/pytest`, `/tmp/pytest`) are rejected unless
        they reside strictly inside the active workspace virtual environment OR they resolve
        to a trusted system Python interpreter (any symlink alias of the running interpreter
        or a known ``python`` / ``python3`` binary on PATH).
      - Python invocations must be module-based (`-m <allowed_module>`).
    """
    if not command:
        return False

    # 1. Reject command chaining, redirection, and shell control characters
    for part in command:
        if any(char in part for char in DISALLOWED_SHELL_INJECTION_CHARS):
            return False

    raw_first = command[0]
    first_path = Path(raw_first)
    first_name = first_path.name.lower()

    # Determine if executable is a Python interpreter
    is_python = first_name.startswith("python") or first_name in ("python", "python3", "python.exe")

    if is_python:
        is_path_qualified = len(first_path.parts) > 1 or "/" in raw_first or "\\" in raw_first
        if is_path_qualified:
            is_valid_venv = is_workspace_venv_path(raw_first, workspace_root)
            is_system_py = False
            if not is_valid_venv:
                # Compare resolved paths so that any symlink alias of a trusted
                # interpreter (e.g. /opt/homebrew/bin/python3,
                # /opt/homebrew/opt/python@3.14/bin/python3.14, sys.executable)
                # all resolve to the same real binary and are accepted.
                try:
                    resolved_first = str(first_path.resolve())
                    trusted = _trusted_system_python_resolved()
                    if resolved_first in trusted:
                        is_system_py = True
                except (OSError, RuntimeError):
                    pass

            if not (is_valid_venv or is_system_py):
                return False

        # Python invocations must be module-based: python -m <allowed_module>
        if len(command) >= 3 and command[1] == "-m":
            module_name = command[2].lower()
            return module_name in ALLOWED_PYTHON_MODULES

        return False

    # Standalone binaries
    clean_name = first_name.replace(".exe", "")
    if clean_name in ALLOWED_STANDALONE_BINARIES:
        is_path_qualified = len(first_path.parts) > 1 or "/" in raw_first or "\\" in raw_first
        # Path-qualified standalone binaries MUST reside inside workspace virtualenv
        if is_path_qualified and not is_workspace_venv_path(raw_first, workspace_root):
            return False

        if clean_name == "npm":
            if len(command) >= 2 and command[1] in ("test", "run"):
                if command[1] == "run" and len(command) >= 3:
                    return command[2] in (
                        "test",
                        "test:unit",
                        "test:integration",
                        "test:e2e",
                        "lint",
                    )
                return True
            return False

        return True

    return False


def detect_multi_suites(workspace_root: Path | str) -> list[TestSuite]:
    """Inspect workspace and safely discover verification suites in canonical order.

    Order:
      1. lint (e.g. ruff, flake8)
      2. unit (e.g. pytest tests/unit)
      3. integration (e.g. pytest tests/integration)
      4. e2e (e.g. pytest tests/e2e)

    All detected commands are validated against the trusted allowlist.
    """
    root = Path(workspace_root).resolve()
    if not root.is_dir():
        return []

    py_bin = find_workspace_python(root)
    detected: list[TestSuite] = []

    # 1. Detect Lint Suite via tomllib or config files
    pyproject = root / "pyproject.toml"
    has_ruff = (root / ".ruff.toml").exists()
    has_flake8 = (root / ".flake8").exists()

    if pyproject.is_file():
        try:
            import tomllib

            with open(pyproject, "rb") as f:
                toml_data = tomllib.load(f)
            tool_data = toml_data.get("tool", {})
            if isinstance(tool_data, dict):
                if "ruff" in tool_data:
                    has_ruff = True
                if "flake8" in tool_data and not has_ruff:
                    has_flake8 = True
        except Exception:
            # Fallback to safe line-by-line inspection if toml parsing fails
            try:
                for line in pyproject.read_text(encoding="utf-8", errors="ignore").splitlines():
                    stripped = line.strip()
                    if stripped.startswith("#"):
                        continue
                    if "[tool.ruff" in stripped:
                        has_ruff = True
                    elif "[tool.flake8" in stripped and not has_ruff:
                        has_flake8 = True
            except OSError:
                pass

    if has_ruff:
        lint_cmd = [py_bin, "-m", "ruff", "check"]
        if is_safe_command(lint_cmd, workspace_root=root):
            detected.append(
                TestSuite(
                    name="lint",
                    suite_type=SuiteType.LINT,
                    command=lint_cmd,
                    framework=TestFramework.CUSTOM,
                    description="Source code linting and style enforcement",
                )
            )
    elif has_flake8:
        lint_cmd = [py_bin, "-m", "flake8"]
        if is_safe_command(lint_cmd, workspace_root=root):
            detected.append(
                TestSuite(
                    name="lint",
                    suite_type=SuiteType.LINT,
                    command=lint_cmd,
                    framework=TestFramework.CUSTOM,
                    description="Flake8 lint verification",
                )
            )

    # 2. Detect Structured Test Directories: unit, integration, e2e
    found_hierarchy = False
    for sub_name, stype in [
        ("unit", SuiteType.UNIT),
        ("integration", SuiteType.INTEGRATION),
        ("e2e", SuiteType.E2E),
    ]:
        dir_cand: Path | None = None
        for base in ["tests", "test"]:
            cand = root / base / sub_name
            if cand.is_dir():
                dir_cand = cand
                break

        if dir_cand is not None:
            found_hierarchy = True
            rel_dir = str(dir_cand.relative_to(root))
            cmd = [py_bin, "-m", "pytest", rel_dir]
            if is_safe_command(cmd, workspace_root=root):
                detected.append(
                    TestSuite(
                        name=sub_name,
                        suite_type=stype,
                        command=cmd,
                        framework=TestFramework.PYTEST,
                        description=f"{sub_name.capitalize()} test suite",
                    )
                )

    # 3. Fallback to general test framework detection if no structured hierarchy exists
    if not found_hierarchy:
        fw, default_cmd = detect_test_framework(root)
        if fw != TestFramework.UNKNOWN and default_cmd and is_safe_command(
            default_cmd, workspace_root=root
        ):
            detected.append(
                TestSuite(
                    name="unit",
                    suite_type=SuiteType.UNIT,
                    command=default_cmd,
                    framework=fw,
                    description="Default project test suite",
                )
            )

    return sort_test_suites(detected)


class MultiSuiteRunner:
    """Executes multi-suite verification pipelines sequentially via SandboxManager."""

    def __init__(
        self,
        sandbox_manager: SandboxManager,
        workspace_root: Path | str,
        suites: list[TestSuite] | None = None,
        default_timeout: int = 30,
        max_output_size: int = 16_000,
    ) -> None:
        self.sandbox_manager = sandbox_manager
        self.workspace_root = Path(workspace_root).resolve()
        self.default_timeout = default_timeout
        self.max_output_size = max_output_size
        self._test_runner = DynamicTestRunner(
            sandbox_manager=self.sandbox_manager,
            workspace_root=self.workspace_root,
            timeout=default_timeout,
            max_output_size=max_output_size,
        )
        self.suites: list[TestSuite] = list(suites) if suites is not None else []

    def get_or_detect_suites(self) -> list[TestSuite]:
        """Return configured suites, or auto-detect suites from workspace."""
        if self.suites:
            return sort_test_suites(self.suites)
        return detect_multi_suites(self.workspace_root)

    def run_all(
        self,
        suites: list[TestSuite] | None = None,
        on_suite_start: Callable[[TestSuite], None] | None = None,
        on_suite_complete: Callable[[TestSuite, TestRunResult], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> MultiSuiteResult:
        """Run verification suites sequentially in canonical order.

        Parameters
        ----------
        suites:
            Optional suite list override. If None, detected or configured suites are run.
        on_suite_start:
            Callback fired right before a suite begins execution.
        on_suite_complete:
            Callback fired immediately after a suite finishes.
        cancel_check:
            Optional hook returning True if cancellation was requested.
        """
        targets = sort_test_suites(suites if suites is not None else self.get_or_detect_suites())

        if not targets:
            return MultiSuiteResult(
                passed=False,
                summary="No verification suites detected or configured.",
            )

        # Enforce command allowlist security check on all suites prior to execution
        for suite in targets:
            if not is_safe_command(suite.command, workspace_root=self.workspace_root):
                raise ValueError(
                    f"Untrusted or disallowed command in test suite '{suite.name}': {suite.command}"
                )

        suite_results: dict[str, TestRunResult] = {}
        overall_start = time.perf_counter()

        for idx, suite in enumerate(targets, 1):
            if cancel_check and cancel_check():
                total_duration = time.perf_counter() - overall_start
                skipped = [s.name for s in targets[idx - 1 :]]
                logger.info("MultiSuiteRunner cancelled before suite '%s'", suite.name)
                return MultiSuiteResult(
                    passed=False,
                    suite_results=suite_results,
                    failing_suite=suite.name,
                    total_duration=total_duration,
                    cancelled=True,
                    skipped_suites=skipped,
                    summary=(
                        f"Run cancelled before executing suite '{suite.name}'. "
                        f"Skipped suite(s): {', '.join(skipped)}."
                    ),
                )

            if on_suite_start:
                on_suite_start(suite)

            logger.info(
                "Running suite %d/%d: %s (%s)",
                idx,
                len(targets),
                suite.name,
                suite.suite_type.value,
            )

            # Re-bind runner timeout for this specific suite
            self._test_runner.timeout = suite.timeout
            result = self._test_runner.run_tests(command=suite.command)
            suite_results[suite.name] = result

            if on_suite_complete:
                on_suite_complete(suite, result)

            if not result.passed:
                if suite.required:
                    total_duration = time.perf_counter() - overall_start
                    skipped = [s.name for s in targets[idx:]]
                    summary = (
                        f"Suite '{suite.name}' failed ({result.duration:.2f}s, "
                        f"exit code {result.exit_code}): {result.summary}"
                    )
                    if skipped:
                        summary += f" Skipped suite(s): {', '.join(skipped)}."
                    logger.warning("Required suite '%s' failed, aborting sequence", suite.name)
                    return MultiSuiteResult(
                        passed=False,
                        suite_results=suite_results,
                        failing_suite=suite.name,
                        total_duration=total_duration,
                        cancelled=False,
                        skipped_suites=skipped,
                        summary=summary,
                    )
                else:
                    logger.warning(
                        "Optional suite '%s' failed (exit code %d), continuing sequence",
                        suite.name,
                        result.exit_code,
                    )

        total_duration = time.perf_counter() - overall_start

        passed_suites = [
            s for s in targets if s.name in suite_results and suite_results[s.name].passed
        ]
        failed_optional = [
            s
            for s in targets
            if s.name in suite_results and not suite_results[s.name].passed and not s.required
        ]

        if failed_optional:
            passed_names = ", ".join(
                f"{s.name} ({suite_results[s.name].duration:.2f}s)" for s in passed_suites
            )
            failed_names = ", ".join(s.name for s in failed_optional)
            summary = (
                f"Required suite(s) passed: {passed_names}. "
                f"Optional suite(s) failed: {failed_names}."
            )
        else:
            passed_names = ", ".join(
                f"{s.name} ({suite_results[s.name].duration:.2f}s)" for s in targets
            )
            summary = f"All {len(suite_results)} suite(s) passed: {passed_names}."

        return MultiSuiteResult(
            passed=True,
            suite_results=suite_results,
            failing_suite=None,
            total_duration=total_duration,
            cancelled=False,
            skipped_suites=[],
            summary=summary,
        )
