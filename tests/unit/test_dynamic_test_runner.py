"""Unit tests for the Dynamic Test Runner and Framework Detection."""

from pathlib import Path
from unittest.mock import MagicMock

from velix_agent.sandbox.manager import SandboxManager
from velix_agent.sandbox.result import SandboxError, SandboxResult
from velix_agent.test_runner.detector import detect_test_framework
from velix_agent.test_runner.models import TestFramework
from velix_agent.test_runner.runner import DynamicTestRunner


def test_detect_pytest_from_ini(tmp_path: Path) -> None:
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    fw, cmd = detect_test_framework(tmp_path)
    assert fw == TestFramework.PYTEST
    assert any("pytest" in c for c in cmd)


def test_detect_pytest_from_tests_dir(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    fw, cmd = detect_test_framework(tmp_path)
    assert fw == TestFramework.PYTEST
    assert any("pytest" in c for c in cmd)


def test_detect_unittest(tmp_path: Path) -> None:
    (tmp_path / "test_math.py").write_text("import unittest\n")
    fw, cmd = detect_test_framework(tmp_path)
    assert fw == TestFramework.UNITTEST
    assert cmd[-2:] == ["unittest", "discover"]


def test_detect_npm(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text('{"scripts": {"test": "jest"}}')
    fw, cmd = detect_test_framework(tmp_path)
    assert fw == TestFramework.NPM
    assert cmd == ["npm", "test"]


def test_detect_unknown_empty_dir(tmp_path: Path) -> None:
    fw, cmd = detect_test_framework(tmp_path)
    assert fw == TestFramework.UNKNOWN
    assert cmd == []


def test_runner_executes_custom_command(tmp_path: Path) -> None:
    mock_sandbox = MagicMock(spec=SandboxManager)
    mock_sandbox.execute.return_value = SandboxResult(
        stdout="1 passed\n",
        stderr="",
        exit_code=0,
        command=["python", "-m", "pytest"],
        duration=0.1,
    )

    runner = DynamicTestRunner(mock_sandbox, tmp_path)
    result = runner.run_tests(command=["python", "-m", "pytest"])

    assert result.passed is True
    assert result.exit_code == 0
    assert result.framework == TestFramework.CUSTOM
    assert "1 passed" in result.stdout
    mock_sandbox.execute.assert_called_once_with(
        command=["python", "-m", "pytest"],
        workspace_root=tmp_path.resolve(),
        timeout=30,
    )


def test_runner_handles_timeout(tmp_path: Path) -> None:
    mock_sandbox = MagicMock(spec=SandboxManager)
    mock_sandbox.execute.return_value = SandboxResult(
        stdout="",
        stderr="Process timed out after 30 seconds",
        exit_code=-1,
        command=["pytest"],
        duration=30.0,
    )

    runner = DynamicTestRunner(mock_sandbox, tmp_path, timeout=30)
    result = runner.run_tests(command=["pytest"])

    assert result.passed is False
    assert result.timeout is True
    assert result.exit_code == -1
    assert "timed out" in result.summary.lower()


def test_runner_truncates_large_output(tmp_path: Path) -> None:
    mock_sandbox = MagicMock(spec=SandboxManager)
    huge_stdout = "x" * 20_000
    mock_sandbox.execute.return_value = SandboxResult(
        stdout=huge_stdout,
        stderr="",
        exit_code=0,
        command=["pytest"],
        duration=0.5,
    )

    runner = DynamicTestRunner(mock_sandbox, tmp_path, max_output_size=1000)
    result = runner.run_tests(command=["pytest"])

    assert result.truncated is True
    assert len(result.stdout) < 2000
    assert "[Output truncated]" in result.stdout


def test_runner_handles_sandbox_error(tmp_path: Path) -> None:
    mock_sandbox = MagicMock(spec=SandboxManager)
    mock_sandbox.execute.side_effect = SandboxError("Workspace root invalid")

    runner = DynamicTestRunner(mock_sandbox, tmp_path)
    result = runner.run_tests(command=["pytest"])

    assert result.passed is False
    assert result.exit_code == -1
    assert "Sandbox error" in result.stderr
