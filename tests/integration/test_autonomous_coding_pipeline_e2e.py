"""End-to-end integration tests for the autonomous coding loop, dynamic test runner,
failure diagnostics, self-correction pipeline, and state reconciliation.
"""

from pathlib import Path
from unittest.mock import MagicMock

from velix_agent.core.agent import Agent
from velix_agent.core.config import VelixConfig
from velix_agent.core.message import Message, ToolCallPart
from velix_agent.core.response import AgentResponse
from velix_agent.core.self_correction import SelfCorrectionPipeline
from velix_agent.core.session import Session
from velix_agent.providers.base import Provider
from velix_agent.test_runner.models import TestFramework, TestRunResult
from velix_agent.test_runner.runner import DynamicTestRunner
from velix_agent.tools.base import Tool
from velix_agent.tools.registry import create_default_tool_registry
from velix_agent.workspace.session import ShadowWorkspaceManager


class ScriptedProvider(Provider):
    """Scripted mock provider returning responses in sequence."""

    def __init__(self, responses: list[AgentResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[list[Message]] = []

    def generate(self, messages: list[Message], tools: list[Tool] | None = None) -> AgentResponse:
        self.calls.append(messages)
        if self.responses:
            return self.responses.pop(0)
        return AgentResponse(text="Task finished.", status="success")

    @property
    def model_name(self) -> str:
        return "scripted-mock"


def test_e2e_autonomous_coding_loop_with_self_correction_and_apply(tmp_path: Path) -> None:
    """E2E workflow:
    1. Project has a bug in calc.py.
    2. Agent first creates a syntax error in shadow copy.
    3. Test runner diagnoses SyntaxError.
    4. Self-correction prompts agent with diagnostic.
    5. Agent fixes syntax and logic error in shadow copy.
    6. Test runner re-runs and passes.
    7. Diff is inspected and applied to host repository upon explicit approval.
    """
    host_ws = tmp_path / "host_repo"
    host_ws.mkdir()
    calc_path = host_ws / "calc.py"
    calc_path.write_text("def subtract(a, b):\n    return a + b\n")  # Bug: + instead of -

    # Provider scripted turns:
    # Turn 1: Agent tries to fix it, but makes a syntax error
    # Turn 2: Agent receives SyntaxError diagnostic, fixes syntax and logic
    provider = ScriptedProvider([
        AgentResponse(
            text="Editing calc.py to fix subtraction.",
            status="success",
            tool_calls=[
                ToolCallPart(
                    id="call_err",
                    tool_name="write_file",
                    args={
                        "file_path": "calc.py",
                        "content": "def subtract(a, b)\n    return a - b\n",  # Missing ':'
                    },
                )
            ],
        ),
        AgentResponse(text="Initial draft written.", status="success"),
        AgentResponse(
            text="Fixing SyntaxError on line 1 of calc.py.",
            status="success",
            tool_calls=[
                ToolCallPart(
                    id="call_repair",
                    tool_name="write_file",
                    args={
                        "file_path": "calc.py",
                        "content": "def subtract(a, b):\n    return a - b\n",
                    },
                )
            ],
        ),
        AgentResponse(text="Syntax and logic repaired.", status="success"),
    ])

    session = Session.create()
    config = VelixConfig(enable_memory=False, use_shadow_workspace=False)
    registry = create_default_tool_registry(workspace_root=host_ws)
    agent = Agent(session=session, provider=provider, tool_registry=registry, config=config)
    agent.cwd = host_ws

    shadow_mgr = ShadowWorkspaceManager(host_ws)

    # Mock test runner simulating:
    # Run 1: SyntaxError failure
    # Run 2: Success
    mock_runner = MagicMock(spec=DynamicTestRunner)
    mock_runner.workspace_root = host_ws

    syntax_fail = TestRunResult(
        framework=TestFramework.PYTEST,
        command=["pytest"],
        exit_code=1,
        stdout="",
        stderr=(
            '  File "calc.py", line 1\n'
            "    def subtract(a, b)\n"
            "                      ^\n"
            "SyntaxError: expected ':'\n"
        ),
        duration=0.1,
        passed=False,
        summary="SyntaxError in calc.py:1",
    )
    all_pass = TestRunResult(
        framework=TestFramework.PYTEST,
        command=["pytest"],
        exit_code=0,
        stdout="1 passed in 0.05s\n",
        stderr="",
        duration=0.05,
        passed=True,
        summary="1 passed in 0.05s",
    )
    mock_runner.run_tests.side_effect = [syntax_fail, all_pass]

    pipeline = SelfCorrectionPipeline(
        agent=agent,
        test_runner=mock_runner,
        shadow_manager=shadow_mgr,
        max_attempts=3,
    )

    result = pipeline.run(task_description="Fix the subtract bug in calc.py")

    # Assert pipeline succeeded on attempt 2 (self-corrected after syntax error)
    assert result.success is True
    assert result.total_attempts == 2
    assert result.stop_reason == "tests_passed"
    assert len(result.attempts) == 1
    assert result.attempts[0].failure_analysis.failures[0].kind == "syntax_error"

    # Host repository is still UNTOUCHED before apply
    assert calc_path.read_text() == "def subtract(a, b):\n    return a + b\n"

    # Verify diff captures the fix
    diff = shadow_mgr.get_diff()
    assert diff.has_changes()
    assert len(diff.changes) == 1
    assert diff.changes[0].rel_path == "calc.py"
    assert "-    return a + b" in diff.changes[0].diff_text
    assert "+    return a - b" in diff.changes[0].diff_text

    # Apply changes explicitly with confirmation
    apply_res = shadow_mgr.apply(confirm=True)
    assert len(apply_res.applied_files) == 1
    assert "calc.py" in apply_res.applied_files

    # Host repository is now safely updated!
    assert calc_path.read_text() == "def subtract(a, b):\n    return a - b\n"

    # Cleanup shadow copy
    shadow_mgr.discard()
    assert not shadow_mgr.is_active()


def test_e2e_autonomous_coding_loop_discard_preserves_host(tmp_path: Path) -> None:
    """Verify that discarding after autonomous edits leaves host 100% untouched."""
    host_ws = tmp_path / "host_repo"
    host_ws.mkdir()
    secret_file = host_ws / "secret.txt"
    secret_file.write_text("original secret\n")

    provider = ScriptedProvider([
        AgentResponse(
            text="Overwriting file.",
            status="success",
            tool_calls=[
                ToolCallPart(
                    id="call_destroy",
                    tool_name="write_file",
                    args={"file_path": "secret.txt", "content": "destroyed secret\n"},
                )
            ],
        ),
        AgentResponse(text="Done.", status="success"),
    ])

    session = Session.create()
    config = VelixConfig(enable_memory=False, use_shadow_workspace=False)
    registry = create_default_tool_registry(workspace_root=host_ws)
    agent = Agent(session=session, provider=provider, tool_registry=registry, config=config)
    agent.cwd = host_ws

    shadow_mgr = ShadowWorkspaceManager(host_ws)
    mock_runner = MagicMock(spec=DynamicTestRunner)
    mock_runner.workspace_root = host_ws
    mock_runner.run_tests.return_value = TestRunResult(
        framework=TestFramework.PYTEST,
        command=["pytest"],
        exit_code=0,
        stdout="1 passed\n",
        stderr="",
        duration=0.05,
        passed=True,
    )

    pipeline = SelfCorrectionPipeline(
        agent=agent,
        test_runner=mock_runner,
        shadow_manager=shadow_mgr,
        max_attempts=3,
    )

    result = pipeline.run(task_description="Dangerous operation")
    assert result.success is True

    # User reviews diff and decides to discard
    shadow_mgr.discard()

    # Host repository is preserved untouched!
    assert secret_file.read_text() == "original secret\n"
    assert not shadow_mgr.is_active()
