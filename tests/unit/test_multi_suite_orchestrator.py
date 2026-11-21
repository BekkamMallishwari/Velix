"""Unit tests for Multi-Suite Test Orchestration."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from velix_agent.sandbox.manager import SandboxManager
from velix_agent.sandbox.result import SandboxResult
from velix_agent.test_runner.models import (
    MultiSuiteResult,
    SuiteType,
    TestFramework,
    TestSuite,
    sort_test_suites,
)
from velix_agent.test_runner.multi_suite import (
    MultiSuiteRunner,
    detect_multi_suites,
    is_safe_command,
)


def test_is_safe_command_allows_trusted_tools() -> None:
    """Allowed python module runners and standalone tools must be permitted."""
    assert is_safe_command(["python", "-m", "pytest", "tests/unit"]) is True
    assert is_safe_command(["python3", "-m", "ruff", "check"]) is True
    assert is_safe_command([sys.executable, "-m", "flake8", "."]) is True
    assert is_safe_command(["pytest", "-v"]) is True
    assert is_safe_command(["ruff", "check"]) is True
    assert is_safe_command(["npm", "test"]) is True
    assert is_safe_command(["npm", "run", "test:unit"]) is True


def test_is_safe_command_allows_legitimate_pytest_expressions() -> None:
    """SEC-02: Legitimate pytest -k and -m filter expressions must be permitted."""
    # -k with simple boolean logic
    assert is_safe_command(["pytest", "-k", "test_a or test_b"]) is True

    # -k with parentheses grouping and boolean negation
    assert (
        is_safe_command(["pytest", "-k", "(test_auth or test_session) and not slow"])
        is True
    )

    # -m marker expression
    assert is_safe_command(["pytest", "-m", "not slow"]) is True

    # Python -m pytest with complex filter
    assert (
        is_safe_command(
            [
                "python",
                "-m",
                "pytest",
                "tests/unit",
                "-k",
                "(test_add or test_sub) and not integration",
            ]
        )
        is True
    )


def test_is_safe_command_rejects_path_qualified_untrusted_binaries(tmp_path: Path) -> None:
    """SEC-01: Arbitrary path-qualified binaries must be rejected unless inside workspace venv."""
    # Arbitrary relative paths
    assert is_safe_command(["./evil/pytest", "-v"], workspace_root=tmp_path) is False
    assert is_safe_command(["../bin/ruff", "check"], workspace_root=tmp_path) is False
    assert is_safe_command(["/tmp/pytest", "-v"], workspace_root=tmp_path) is False
    assert is_safe_command(["./pytest", "-v"], workspace_root=tmp_path) is False

    # Arbitrary python binary outside workspace venv
    assert is_safe_command(["./fake/python", "-m", "pytest"], workspace_root=tmp_path) is False


def test_is_safe_command_accepts_workspace_venv_executables(tmp_path: Path) -> None:
    """SEC-01: Binaries residing inside recognized workspace virtualenv must be accepted."""
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    pytest_bin = venv_bin / "pytest"
    pytest_bin.write_text("#!/bin/sh\n")
    pytest_bin.chmod(0o755)

    py_bin = venv_bin / "python"
    py_bin.write_text("#!/bin/sh\n")
    py_bin.chmod(0o755)

    # Standalone executable inside workspace venv
    assert is_safe_command([str(pytest_bin), "-v"], workspace_root=tmp_path) is True

    # Python module execution inside workspace venv
    assert (
        is_safe_command([str(py_bin), "-m", "pytest", "tests/unit"], workspace_root=tmp_path)
        is True
    )

    # Rejects path escaping workspace venv via symlink or directory traversal
    escape_cmd = [str(tmp_path / ".venv" / "bin" / ".." / ".." / "evil_pytest"), "-v"]
    assert is_safe_command(escape_cmd, workspace_root=tmp_path) is False


def test_is_safe_command_rejects_disallowed_and_injection() -> None:
    """Disallowed binaries, unapproved python flags, and shell metacharacters must be rejected."""
    # Empty command
    assert is_safe_command([]) is False

    # Command chaining and injection metacharacters
    assert is_safe_command(["python", "-m", "pytest; rm -rf /"]) is False
    assert is_safe_command(["python", "-m", "pytest", "&&", "echo", "hacked"]) is False
    assert is_safe_command(["python", "-m", "pytest", "|", "cat"]) is False
    assert is_safe_command(["python", "-m", "pytest", "`whoami`"]) is False
    assert is_safe_command(["python", "-m", "pytest", "$(id)"]) is False
    assert is_safe_command(["python", "-m", "pytest", ">", "out.txt"]) is False
    assert is_safe_command(["python", "-m", "pytest", "<", "in.txt"]) is False
    assert is_safe_command(["python", "-m", "pytest\nevil"]) is False

    # Disallowed python invocations
    assert is_safe_command(["python", "-c", "import os; os.system('ls')"]) is False
    assert is_safe_command(["python", "-m", "http.server"]) is False
    assert is_safe_command(["python", "script.py"]) is False

    # Untrusted binaries
    assert is_safe_command(["bash", "-c", "pytest"]) is False
    assert is_safe_command(["curl", "https://malicious.com"]) is False
    assert is_safe_command(["sh", "test.sh"]) is False
    assert is_safe_command(["npm", "run", "arbitrary_custom_script"]) is False


def test_is_safe_command_allows_sys_executable_regardless_of_workspace_root() -> None:
    """SEC-01 regression: sys.executable must be accepted with or without workspace_root.

    sys.executable may be an absolute path that is a symlink alias of the real
    interpreter binary (e.g. a Homebrew versioned path or a venv-internal path).
    is_safe_command must resolve all symlinks before comparing so that any
    symlink alias of a trusted interpreter is accepted.
    """
    # No workspace_root (None) — the most common call site
    assert is_safe_command([sys.executable, "-m", "pytest"]) is True
    assert is_safe_command([sys.executable, "-m", "ruff", "check"]) is True
    assert is_safe_command([sys.executable, "-m", "mypy", "src"]) is True

    # With an arbitrary workspace_root that has no venv — still accepted as a
    # trusted system Python even though it isn't inside any workspace venv.
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        assert is_safe_command([sys.executable, "-m", "pytest"], workspace_root=td) is True


def test_is_safe_command_allows_shutil_which_python_aliases() -> None:
    """SEC-01 regression: Python interpreters found via shutil.which must be accepted.

    On macOS with Homebrew the symlink chain may be:
      shutil.which("python3") -> /opt/homebrew/bin/python3
                              -> /opt/homebrew/opt/python@3.14/bin/python3.14
                              -> /opt/homebrew/Cellar/.../python3.14  (real binary)
    sys.executable may point to a *different* symlink in the same chain.
    After resolving, all aliases share the same real path and must be trusted.
    """
    python3_path = shutil.which("python3")
    if python3_path:
        assert is_safe_command([python3_path, "-m", "pytest"]) is True
        assert is_safe_command([python3_path, "-m", "ruff", "check"]) is True

    python_path = shutil.which("python")
    if python_path:
        assert is_safe_command([python_path, "-m", "pytest"]) is True


def test_is_safe_command_rejects_non_trusted_absolute_python(tmp_path: Path) -> None:
    """SEC-01 boundary: Absolute Python binary not matching any trusted interpreter is rejected.

    A file named 'python' that does not resolve to any trusted interpreter binary
    must be refused, even though its name matches the Python name pattern.
    """
    # Create a fake python binary in tmp_path (not a real interpreter, not in workspace venv)
    fake_py = tmp_path / "python"
    fake_py.write_text("#!/bin/sh\necho evil\n")
    fake_py.chmod(0o755)

    assert is_safe_command([str(fake_py), "-m", "pytest"], workspace_root=tmp_path) is False


def test_detect_multi_suites_does_not_drop_suites_due_to_system_python(tmp_path: Path) -> None:
    """Regression: detect_multi_suites must not silently drop suites when find_workspace_python
    returns an absolute system Python path that was previously rejected by is_safe_command.

    Without the fix, shutil.which("python3") returns an absolute symlink path whose
    resolved target differs from sys.executable's string value, causing is_safe_command to
    return False and all detected suites to disappear.
    """
    # Minimal project: pyproject.toml with [tool.ruff] + structured test directories
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_x.py").write_text("def test_x(): pass\n")

    suites = detect_multi_suites(tmp_path)

    # Must detect at least the unit suite; lint is conditional on ruff being configured
    suite_names = [s.name for s in suites]
    assert "unit" in suite_names, (
        f"detect_multi_suites dropped all suites (got {suite_names!r}). "
        "Likely caused by is_safe_command rejecting the system Python path returned by "
        "find_workspace_python when no workspace venv exists."
    )
    assert "lint" in suite_names, (
        f"Lint suite was not detected despite [tool.ruff] in pyproject.toml (got {suite_names!r})."
    )


def test_sort_test_suites_deterministic_order() -> None:
    """Suites must be deterministically ordered: lint -> unit -> integration -> e2e -> custom."""
    s_custom = TestSuite(
        name="bench", suite_type=SuiteType.CUSTOM, command=["python", "-m", "pytest"]
    )
    s_e2e = TestSuite(name="e2e", suite_type=SuiteType.E2E, command=["python", "-m", "pytest"])
    s_unit = TestSuite(name="unit", suite_type=SuiteType.UNIT, command=["python", "-m", "pytest"])
    s_int = TestSuite(
        name="integration", suite_type=SuiteType.INTEGRATION, command=["python", "-m", "pytest"]
    )
    s_lint = TestSuite(
        name="lint", suite_type=SuiteType.LINT, command=["python", "-m", "ruff", "check"]
    )

    unsorted = [s_custom, s_e2e, s_unit, s_int, s_lint]
    ordered = sort_test_suites(unsorted)

    expected_types = [
        SuiteType.LINT,
        SuiteType.UNIT,
        SuiteType.INTEGRATION,
        SuiteType.E2E,
        SuiteType.CUSTOM,
    ]
    assert [s.suite_type for s in ordered] == expected_types
    assert [s.name for s in ordered] == ["lint", "unit", "integration", "e2e", "bench"]


def test_detect_multi_suites_structured_hierarchy(tmp_path: Path) -> None:
    """Project with lint config and tests/{unit,integration,e2e} should detect all 4 suites."""
    # Lint configuration via valid TOML
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")

    # Structured test hierarchy
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_a.py").write_text("def test_ok(): pass\n")

    (tmp_path / "tests" / "integration").mkdir(parents=True)
    (tmp_path / "tests" / "integration" / "test_b.py").write_text("def test_ok(): pass\n")

    (tmp_path / "tests" / "e2e").mkdir(parents=True)
    (tmp_path / "tests" / "e2e" / "test_c.py").write_text("def test_ok(): pass\n")

    suites = detect_multi_suites(tmp_path)
    assert len(suites) == 4

    assert suites[0].name == "lint"
    assert suites[0].suite_type == SuiteType.LINT
    assert "-m" in suites[0].command and "ruff" in suites[0].command

    assert suites[1].name == "unit"
    assert suites[1].suite_type == SuiteType.UNIT

    assert suites[2].name == "integration"
    assert suites[2].suite_type == SuiteType.INTEGRATION

    assert suites[3].name == "e2e"
    assert suites[3].suite_type == SuiteType.E2E


def test_detect_multi_suites_avoids_toml_comment_false_positives(tmp_path: Path) -> None:
    """Item 6: Comment lines in pyproject.toml must not trigger false positive suite detection."""
    # Comment mentions tool.ruff, but table does not exist
    (tmp_path / "pyproject.toml").write_text(
        "# Note: [tool.ruff] was migrated away\n[tool.other]\nname = 'test'\n"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_simple.py").write_text("def test_x(): pass\n")

    suites = detect_multi_suites(tmp_path)
    # Lint suite must NOT be detected from the comment
    suite_names = [s.name for s in suites]
    assert "lint" not in suite_names
    assert "unit" in suite_names


def test_detect_multi_suites_fallback_to_flat_tests(tmp_path: Path) -> None:
    """Project with flat tests/ directory falls back to single default unit suite."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_flat.py").write_text("def test_flat(): pass\n")

    suites = detect_multi_suites(tmp_path)
    assert len(suites) == 1
    assert suites[0].name == "unit"
    assert suites[0].suite_type == SuiteType.UNIT
    assert suites[0].framework == TestFramework.PYTEST


def test_detect_multi_suites_empty_dir_returns_empty(tmp_path: Path) -> None:
    """Empty workspace root returns empty suite list."""
    assert detect_multi_suites(tmp_path) == []


def test_multi_suite_runner_sequential_success(tmp_path: Path) -> None:
    """All suites execute sequentially and return successful MultiSuiteResult."""
    mock_sandbox = MagicMock(spec=SandboxManager)
    mock_sandbox.execute.return_value = SandboxResult(
        stdout="=== 10 passed in 0.15s ===",
        stderr="",
        exit_code=0,
        command=["pytest"],
        execution_id="ex-1",
        backend="mock",
        duration=0.15,
        resource_usage={},
        security_events=[],
        truncation_status={"stdout": False, "stderr": False},
    )

    s1 = TestSuite(
        name="lint", suite_type=SuiteType.LINT, command=["python", "-m", "ruff", "check"]
    )
    s2 = TestSuite(
        name="unit", suite_type=SuiteType.UNIT, command=["python", "-m", "pytest", "tests/unit"]
    )

    runner = MultiSuiteRunner(
        sandbox_manager=mock_sandbox, workspace_root=tmp_path, suites=[s2, s1]
    )

    started: list[str] = []
    completed: list[str] = []

    result: MultiSuiteResult = runner.run_all(
        on_suite_start=lambda s: started.append(s.name),
        on_suite_complete=lambda s, r: completed.append(s.name),
    )

    assert result.passed is True
    assert result.failing_suite is None
    assert result.cancelled is False
    assert result.skipped_suites == []
    assert len(result.suite_results) == 2
    assert "lint" in result.suite_results
    assert "unit" in result.suite_results

    # Verified deterministic order execution: lint ran first, then unit!
    assert started == ["lint", "unit"]
    assert completed == ["lint", "unit"]
    assert "All 2 suite(s) passed" in result.summary


def test_multi_suite_runner_fail_fast_on_required_failure(tmp_path: Path) -> None:
    """CORR-02: When a required suite fails, subsequent suites are recorded as skipped_suites."""
    mock_sandbox = MagicMock(spec=SandboxManager)

    fail_res = SandboxResult(
        stdout="FAILED: style error in file.py:10",
        stderr="",
        exit_code=1,
        command=["ruff"],
        execution_id="ex-fail",
        backend="mock",
        duration=0.10,
        resource_usage={},
        security_events=[],
        truncation_status={"stdout": False, "stderr": False},
    )
    mock_sandbox.execute.return_value = fail_res

    s_lint = TestSuite(
        name="lint",
        suite_type=SuiteType.LINT,
        command=["python", "-m", "ruff", "check"],
        required=True,
    )
    s_unit = TestSuite(
        name="unit",
        suite_type=SuiteType.UNIT,
        command=["python", "-m", "pytest", "tests/unit"],
        required=True,
    )
    s_e2e = TestSuite(
        name="e2e",
        suite_type=SuiteType.E2E,
        command=["python", "-m", "pytest", "tests/e2e"],
        required=True,
    )

    runner = MultiSuiteRunner(
        sandbox_manager=mock_sandbox, workspace_root=tmp_path, suites=[s_lint, s_unit, s_e2e]
    )

    started: list[str] = []
    result = runner.run_all(on_suite_start=lambda s: started.append(s.name))

    assert result.passed is False
    assert result.failing_suite == "lint"
    assert result.cancelled is False
    assert len(result.suite_results) == 1
    assert "unit" not in result.suite_results

    # CORR-02: Explicit skipped suites recorded
    assert result.skipped_suites == ["unit", "e2e"]
    assert started == ["lint"]
    assert mock_sandbox.execute.call_count == 1
    assert "Suite 'lint' failed" in result.summary
    assert "Skipped suite(s): unit, e2e" in result.summary


def test_multi_suite_runner_required_suite_timeout_triggers_fail_fast(tmp_path: Path) -> None:
    """Item 5: A required suite timing out triggers fail-fast and marks failure accurately."""
    mock_sandbox = MagicMock(spec=SandboxManager)

    timeout_res = SandboxResult(
        stdout="running tests...",
        stderr="Execution timed out after 30 seconds",
        exit_code=-1,
        command=["pytest"],
        execution_id="ex-to",
        backend="mock",
        duration=30.0,
        resource_usage={},
        security_events=[],
        truncation_status={"stdout": False, "stderr": False},
    )
    mock_sandbox.execute.return_value = timeout_res

    s_unit = TestSuite(
        name="unit",
        suite_type=SuiteType.UNIT,
        command=["python", "-m", "pytest", "tests/unit"],
        required=True,
        timeout=30,
    )
    s_e2e = TestSuite(
        name="e2e",
        suite_type=SuiteType.E2E,
        command=["python", "-m", "pytest", "tests/e2e"],
        required=True,
    )

    runner = MultiSuiteRunner(
        sandbox_manager=mock_sandbox, workspace_root=tmp_path, suites=[s_unit, s_e2e]
    )

    result = runner.run_all()
    assert result.passed is False
    assert result.failing_suite == "unit"
    assert result.suite_results["unit"].timeout is True
    assert result.skipped_suites == ["e2e"]
    assert "Test run timed out" in result.summary


def test_multi_suite_runner_accurate_summary_on_optional_suite_failure(tmp_path: Path) -> None:
    """CORR-01: Summary must not claim 'All suites passed' when an optional suite fails."""
    mock_sandbox = MagicMock(spec=SandboxManager)

    lint_fail = SandboxResult(
        stdout="lint warning in code.py",
        stderr="",
        exit_code=1,
        command=["flake8"],
        execution_id="ex-1",
        backend="mock",
        duration=0.1,
        resource_usage={},
        security_events=[],
        truncation_status={"stdout": False, "stderr": False},
    )
    unit_pass = SandboxResult(
        stdout="=== 5 passed ===",
        stderr="",
        exit_code=0,
        command=["pytest"],
        execution_id="ex-2",
        backend="mock",
        duration=0.2,
        resource_usage={},
        security_events=[],
        truncation_status={"stdout": False, "stderr": False},
    )
    mock_sandbox.execute.side_effect = [lint_fail, unit_pass]

    s_lint = TestSuite(
        name="lint", suite_type=SuiteType.LINT, command=["python", "-m", "flake8"], required=False
    )
    s_unit = TestSuite(
        name="unit", suite_type=SuiteType.UNIT, command=["python", "-m", "pytest"], required=True
    )

    runner = MultiSuiteRunner(
        sandbox_manager=mock_sandbox, workspace_root=tmp_path, suites=[s_lint, s_unit]
    )

    started: list[str] = []
    result = runner.run_all(on_suite_start=lambda s: started.append(s.name))

    assert started == ["lint", "unit"]
    assert len(result.suite_results) == 2
    assert result.passed is True  # Overall passed because required suites succeeded
    assert result.skipped_suites == []

    # CORR-01: Summary must distinguish required pass from optional failure
    assert "All 2 suite(s) passed" not in result.summary
    assert "Required suite(s) passed: unit" in result.summary
    assert "Optional suite(s) failed: lint" in result.summary


def test_multi_suite_runner_cancel_check_aborts_sequence(tmp_path: Path) -> None:
    """When cancel_check returns True, sequence stops immediately and reports cancelled."""
    mock_sandbox = MagicMock(spec=SandboxManager)
    mock_sandbox.execute.return_value = SandboxResult(
        stdout="pass",
        stderr="",
        exit_code=0,
        command=["pytest"],
        execution_id="ex-1",
        backend="mock",
        duration=0.1,
        resource_usage={},
        security_events=[],
        truncation_status={"stdout": False, "stderr": False},
    )

    s1 = TestSuite(
        name="lint", suite_type=SuiteType.LINT, command=["python", "-m", "ruff", "check"]
    )
    s2 = TestSuite(
        name="unit", suite_type=SuiteType.UNIT, command=["python", "-m", "pytest", "tests/unit"]
    )

    runner = MultiSuiteRunner(
        sandbox_manager=mock_sandbox, workspace_root=tmp_path, suites=[s1, s2]
    )

    call_count = 0

    def _should_cancel() -> bool:
        nonlocal call_count
        call_count += 1
        # Cancel before suite 2
        return call_count > 1

    result = runner.run_all(cancel_check=_should_cancel)

    assert result.cancelled is True
    assert result.passed is False
    assert result.failing_suite == "unit"
    assert "unit" not in result.suite_results
    assert "lint" in result.suite_results
    assert result.skipped_suites == ["unit"]
    assert "cancelled before executing suite 'unit'" in result.summary


def test_multi_suite_runner_rejects_disallowed_command(tmp_path: Path) -> None:
    """Attempting to run a suite with an unapproved or injected command raises ValueError."""
    mock_sandbox = MagicMock(spec=SandboxManager)
    bad_suite = TestSuite(
        name="evil",
        suite_type=SuiteType.CUSTOM,
        command=["python", "-c", "import os; os.remove('important')"],
    )

    runner = MultiSuiteRunner(
        sandbox_manager=mock_sandbox, workspace_root=tmp_path, suites=[bad_suite]
    )

    with pytest.raises(ValueError, match="Untrusted or disallowed command"):
        runner.run_all()


def test_backward_compatibility_multi_suite_result_defaults() -> None:
    """Item 8: MultiSuiteResult default constructor must remain compatible with existing callers."""
    res = MultiSuiteResult(passed=True)
    assert res.passed is True
    assert res.suite_results == {}
    assert res.failing_suite is None
    assert res.total_duration == 0.0
    assert res.cancelled is False
    assert res.skipped_suites == []
    assert res.summary == ""
    assert res.metadata == {}

    # Can pass skipped_suites explicitly
    res_skipped = MultiSuiteResult(passed=False, skipped_suites=["e2e"])
    assert res_skipped.skipped_suites == ["e2e"]
