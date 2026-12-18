"""Integration tests for the VelixAgent REPL.

Tests exercise the slash-command dispatch logic and REPL-level input
handling without actually launching a full prompt_toolkit session.
"""

from __future__ import annotations

from io import StringIO

from rich.console import Console

from velix_agent import __version__
from velix_agent.cli.commands import dispatch
from velix_agent.cli.console import print_task_placeholder
from velix_agent.core.config import VelixConfig
from velix_agent.core.logging import reset_logging
from velix_agent.core.runtime import Runtime


def _make_runtime() -> Runtime:
    """Create a Runtime with a captured console (no real terminal)."""
    reset_logging()
    buf = StringIO()
    console = Console(file=buf, force_terminal=False, width=120, highlight=False)
    config = VelixConfig()
    return Runtime(config=config, console=console)


def _get_output(runtime: Runtime) -> str:
    """Extract captured output from the Runtime's console."""
    runtime.console.file.seek(0)  # type: ignore[union-attr]
    return runtime.console.file.read()  # type: ignore[union-attr]


class TestHelpCommand:
    """Test /help command."""

    def test_returns_true(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/help") is True

    def test_output_contains_commands(self) -> None:
        runtime = _make_runtime()
        dispatch(runtime, "/help")
        output = _get_output(runtime)
        assert "help" in output
        assert "exit" in output
        assert "config" in output
        assert "version" in output


class TestClearCommand:
    """Test /clear command."""

    def test_returns_true(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/clear") is True


class TestConfigCommand:
    """Test /config command."""

    def test_returns_true(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/config") is True

    def test_output_contains_fields(self) -> None:
        runtime = _make_runtime()
        dispatch(runtime, "/config")
        output = _get_output(runtime)
        assert "debug" in output
        assert "log_level" in output
        assert "history_enabled" in output


class TestVersionCommand:
    """Test /version command."""

    def test_returns_true(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/version") is True

    def test_output_contains_version(self) -> None:
        runtime = _make_runtime()
        dispatch(runtime, "/version")
        output = _get_output(runtime)
        assert __version__ in output


class TestExitCommand:
    """Test /exit command."""

    def test_returns_false(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/exit") is False

    def test_output_contains_goodbye(self) -> None:
        runtime = _make_runtime()
        dispatch(runtime, "/exit")
        output = _get_output(runtime)
        assert "Goodbye" in output


class TestQuitCommand:
    """Test /quit command."""

    def test_returns_false(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/quit") is False


class TestUnknownSlashCommand:
    """Test unknown slash commands."""

    def test_returns_true(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/unknown") is True

    def test_output_contains_unknown(self) -> None:
        runtime = _make_runtime()
        dispatch(runtime, "/unknown")
        output = _get_output(runtime)
        assert "Unknown command" in output
        assert "/unknown" in output


class TestNonSlashInput:
    """Test that non-slash text returns None (task delegation)."""

    def test_plain_text_returns_none(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "fix the tests") is None

    def test_empty_string_returns_none(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "") is None


class TestEmptyAndWhitespace:
    """Test that empty/whitespace input is handled."""

    def test_whitespace_only_returns_none(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "   ") is None


class TestTaskPlaceholder:
    """Test that task placeholder renders correctly."""

    def test_placeholder_contains_task(self) -> None:
        runtime = _make_runtime()
        print_task_placeholder(runtime.console, "fix the failing tests")
        output = _get_output(runtime)
        assert "fix the failing tests" in output
        assert "not available yet" in output


class TestCaseInsensitivity:
    """Test that commands are case-insensitive."""

    def test_uppercase_help(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/HELP") is True

    def test_mixed_case_exit(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/Exit") is False

    def test_uppercase_config(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/CONFIG") is True


class TestWorkspaceCommand:
    """Test /workspace command."""

    def test_returns_true(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/workspace") is True

    def test_output_contains_workspace_root(self, tmp_path) -> None:
        runtime = _make_runtime()
        runtime.workspace_root = str(tmp_path)
        (tmp_path / "file.txt").write_text("hello")
        (tmp_path / "subdir").mkdir()

        dispatch(runtime, "/workspace")
        output = _get_output(runtime)
        assert "Workspace Summary" in output
        assert "Root:" in output
        assert "Files:" in output
        assert "Directories:" in output

    def test_output_counts_files(self, tmp_path) -> None:
        runtime = _make_runtime()
        runtime.workspace_root = str(tmp_path)
        (tmp_path / "a.txt").write_text("x")
        (tmp_path / "b.txt").write_text("y")
        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "c.txt").write_text("z")

        dispatch(runtime, "/workspace")
        output = _get_output(runtime)
        assert "3" in output  # 3 files

    def test_skips_git_directory(self, tmp_path) -> None:
        runtime = _make_runtime()
        runtime.workspace_root = str(tmp_path)
        (tmp_path / "a.txt").write_text("x")
        git_dir = tmp_path / ".git"
        git_dir.mkdir()
        (git_dir / "config").write_text("git stuff")

        dispatch(runtime, "/workspace")
        output = _get_output(runtime)
        # Should count 1 file, not 2 (.git/config excluded)
        assert "1" in output

    def test_help_includes_workspace(self) -> None:
        runtime = _make_runtime()
        dispatch(runtime, "/help")
        output = _get_output(runtime)
        assert "workspace" in output.lower()


class TestDiffCommand:
    """Test /diff command."""

    def test_diff_no_active_shadow(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/diff") is True
        output = _get_output(runtime)
        assert "No active shadow workspace" in output

    def test_diff_no_changes(self, tmp_path) -> None:
        runtime = _make_runtime()
        runtime.workspace_root = tmp_path
        (tmp_path / "hello.txt").write_text("hello")
        runtime.shadow_manager.create_shadow()

        try:
            assert dispatch(runtime, "/diff") is True
            output = _get_output(runtime)
            assert "No changes detected" in output
        finally:
            runtime.shadow_manager.discard()

    def test_diff_with_changes(self, tmp_path) -> None:
        runtime = _make_runtime()
        runtime.workspace_root = tmp_path
        (tmp_path / "hello.txt").write_text("hello")
        shadow_root = runtime.shadow_manager.create_shadow()

        try:
            # Modify in shadow
            (shadow_root / "hello.txt").write_text("hello world")
            (shadow_root / "new.txt").write_text("brand new")

            assert dispatch(runtime, "/diff") is True
            output = _get_output(runtime)
            assert "Proposed Changes" in output
            assert "hello.txt" in output
            assert "new.txt" in output
            assert "+hello world" in output
        finally:
            runtime.shadow_manager.discard()


class TestApplyCommand:
    """Test /apply command."""

    def test_apply_no_active_shadow(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/apply") is True
        output = _get_output(runtime)
        assert "No active shadow workspace" in output

    def test_apply_with_yes_flag(self, tmp_path) -> None:
        runtime = _make_runtime()
        runtime.workspace_root = tmp_path
        (tmp_path / "orig.txt").write_text("v1")
        shadow_root = runtime.shadow_manager.create_shadow()

        (shadow_root / "orig.txt").write_text("v2")
        (shadow_root / "added.txt").write_text("added")

        assert dispatch(runtime, "/apply --yes") is True
        output = _get_output(runtime)
        assert "Successfully applied" in output

        # Host workspace now has changes
        assert (tmp_path / "orig.txt").read_text() == "v2"
        assert (tmp_path / "added.txt").read_text() == "added"
        # Shadow manager discarded
        assert not runtime.shadow_manager.is_active()

    def test_apply_cancelled_without_confirmation(self, tmp_path, monkeypatch) -> None:
        runtime = _make_runtime()
        runtime.workspace_root = tmp_path
        (tmp_path / "orig.txt").write_text("v1")
        shadow_root = runtime.shadow_manager.create_shadow()

        (shadow_root / "orig.txt").write_text("v2")

        # Simulate user pressing 'n' to prompt
        monkeypatch.setattr("builtins.input", lambda _: "n")

        try:
            assert dispatch(runtime, "/apply") is True
            output = _get_output(runtime)
            assert "Apply cancelled" in output
            # Host workspace untouched!
            assert (tmp_path / "orig.txt").read_text() == "v1"
        finally:
            runtime.shadow_manager.discard()

    def test_apply_with_short_y_flag(self, tmp_path) -> None:
        runtime = _make_runtime()
        runtime.workspace_root = tmp_path
        (tmp_path / "file.txt").write_text("before")
        shadow_root = runtime.shadow_manager.create_shadow()
        (shadow_root / "file.txt").write_text("after")

        assert dispatch(runtime, "/apply -y") is True
        output = _get_output(runtime)
        assert "Successfully applied" in output
        assert (tmp_path / "file.txt").read_text() == "after"
        assert not runtime.shadow_manager.is_active()

    def test_apply_with_force_flag(self, tmp_path) -> None:
        runtime = _make_runtime()
        runtime.workspace_root = tmp_path
        (tmp_path / "file.txt").write_text("before")
        shadow_root = runtime.shadow_manager.create_shadow()
        (shadow_root / "file.txt").write_text("after")

        assert dispatch(runtime, "/apply --force") is True
        output = _get_output(runtime)
        assert "Successfully applied" in output
        assert (tmp_path / "file.txt").read_text() == "after"
        assert not runtime.shadow_manager.is_active()

    def test_apply_interactive_confirmation_yes(self, tmp_path, monkeypatch) -> None:
        runtime = _make_runtime()
        runtime.workspace_root = tmp_path
        (tmp_path / "file.txt").write_text("initial")
        shadow_root = runtime.shadow_manager.create_shadow()
        (shadow_root / "file.txt").write_text("updated")

        monkeypatch.setattr("builtins.input", lambda _: "yes")

        assert dispatch(runtime, "/apply") is True
        output = _get_output(runtime)
        assert "Successfully applied" in output
        assert (tmp_path / "file.txt").read_text() == "updated"
        assert not runtime.shadow_manager.is_active()

    def test_apply_cancelled_on_eof(self, tmp_path, monkeypatch) -> None:
        runtime = _make_runtime()
        runtime.workspace_root = tmp_path
        (tmp_path / "file.txt").write_text("initial")
        shadow_root = runtime.shadow_manager.create_shadow()
        (shadow_root / "file.txt").write_text("updated")

        def _raise_eof(_):
            raise EOFError

        monkeypatch.setattr("builtins.input", _raise_eof)

        try:
            assert dispatch(runtime, "/apply") is True
            output = _get_output(runtime)
            assert "Apply cancelled" in output
            assert (tmp_path / "file.txt").read_text() == "initial"
        finally:
            runtime.shadow_manager.discard()

    def test_apply_no_changes(self, tmp_path) -> None:
        runtime = _make_runtime()
        runtime.workspace_root = tmp_path
        (tmp_path / "file.txt").write_text("same")
        runtime.shadow_manager.create_shadow()

        try:
            assert dispatch(runtime, "/apply") is True
            output = _get_output(runtime)
            assert "No changes to apply" in output
        finally:
            runtime.shadow_manager.discard()


class TestDiscardCommand:
    """Test /discard command."""

    def test_discard_no_active_shadow(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/discard") is True
        output = _get_output(runtime)
        assert "No active shadow workspace" in output

    def test_discard_active_shadow(self, tmp_path) -> None:
        runtime = _make_runtime()
        runtime.workspace_root = tmp_path
        (tmp_path / "sacrosanct.txt").write_text("original content")
        shadow_root = runtime.shadow_manager.create_shadow()

        # Modify and add files in shadow
        (shadow_root / "sacrosanct.txt").write_text("corrupted content")
        (shadow_root / "evil.txt").write_text("evil")

        assert dispatch(runtime, "/discard") is True
        output = _get_output(runtime)
        assert "safely discarded" in output
        assert not shadow_root.exists()
        assert not runtime.shadow_manager.is_active()

        # Host repository is 100% sacrosanct and untouched
        assert (tmp_path / "sacrosanct.txt").read_text() == "original content"
        assert not (tmp_path / "evil.txt").exists()


class TestTestCommand:
    """Test /test command."""

    def test_help_includes_test_and_auto(self) -> None:
        runtime = _make_runtime()
        dispatch(runtime, "/help")
        output = _get_output(runtime)
        assert "/test" in output
        assert "/auto" in output

    def test_test_runs_in_shadow_when_active(self, tmp_path, monkeypatch) -> None:
        from unittest.mock import MagicMock

        from velix_agent.test_runner.models import TestFramework, TestRunResult
        from velix_agent.test_runner.runner import DynamicTestRunner

        runtime = _make_runtime()
        runtime.workspace_root = tmp_path
        runtime.shadow_manager.create_shadow()

        mock_runner = MagicMock(spec=DynamicTestRunner)
        mock_runner.run_tests.return_value = TestRunResult(
            framework=TestFramework.PYTEST,
            command=["pytest"],
            exit_code=0,
            stdout="2 passed in 0.05s\n",
            stderr="",
            duration=0.05,
            passed=True,
            summary="2 passed in 0.05s",
        )

        monkeypatch.setattr(
            "velix_agent.test_runner.runner.DynamicTestRunner",
            lambda **kwargs: mock_runner,
        )

        try:
            assert dispatch(runtime, "/test") is True
            output = _get_output(runtime)
            assert "Tests passed" in output
            assert "2 passed in 0.05s" in output
        finally:
            runtime.shadow_manager.discard()

    def test_test_command_failure_reports_diagnostics(self, tmp_path, monkeypatch) -> None:
        from unittest.mock import MagicMock

        from velix_agent.test_runner.models import TestFramework, TestRunResult

        runtime = _make_runtime()
        runtime.workspace_root = tmp_path

        mock_runner = MagicMock()
        mock_runner.run_tests.return_value = TestRunResult(
            framework=TestFramework.PYTEST,
            command=["pytest"],
            exit_code=1,
            stdout="FAILED test_calc.py::test_fail - assert 1 == 2\n",
            stderr="",
            duration=0.1,
            passed=False,
            summary="FAILED test_calc.py::test_fail",
        )

        monkeypatch.setattr(
            "velix_agent.test_runner.runner.DynamicTestRunner",
            lambda **kwargs: mock_runner,
        )

        assert dispatch(runtime, "/test pytest -k test_calc") is True
        output = _get_output(runtime)
        assert "Tests failed" in output
        assert "Diagnosed 1 failure" in output


class TestAutoCommand:
    """Test /auto command."""

    def test_auto_usage_without_args(self) -> None:
        runtime = _make_runtime()
        assert dispatch(runtime, "/auto") is True
        output = _get_output(runtime)
        assert "Usage: /auto <task description>" in output

    def test_auto_triggers_pipeline(self, tmp_path, monkeypatch) -> None:
        from unittest.mock import MagicMock

        from velix_agent.core.self_correction import SelfCorrectionResult
        from velix_agent.test_runner.models import TestFramework, TestRunResult
        from velix_agent.workspace.models import WorkspaceDiff

        runtime = _make_runtime()
        runtime.workspace_root = tmp_path
        shadow_root = runtime.shadow_manager.create_shadow()
        object.__setattr__(runtime.workspace_context, "active_root", shadow_root)
        object.__setattr__(runtime.workspace_context, "lifecycle", "active")

        mock_pipeline = MagicMock()
        mock_pipeline.run.return_value = SelfCorrectionResult(
            success=True,
            total_attempts=1,
            stop_reason="tests_passed",
            diff=WorkspaceDiff(),
            final_test_result=TestRunResult(
                framework=TestFramework.PYTEST,
                command=["pytest"],
                exit_code=0,
                stdout="1 passed\n",
                stderr="",
                duration=0.05,
                passed=True,
            ),
        )

        monkeypatch.setattr(
            "velix_agent.core.self_correction.SelfCorrectionPipeline",
            lambda **kwargs: mock_pipeline,
        )

        try:
            assert dispatch(runtime, "/auto fix the math bug") is True
            output = _get_output(runtime)
            assert "Pipeline succeeded in 1 attempt" in output
        finally:
            runtime.shadow_manager.discard()
