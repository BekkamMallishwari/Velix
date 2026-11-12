"""Unit tests for the Autonomous Coding Loop and Self-Correction Pipeline."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from velix_agent.core.agent import Agent
from velix_agent.core.config import VelixConfig
from velix_agent.core.message import Message, ToolCallPart
from velix_agent.core.response import AgentResponse
from velix_agent.core.self_correction import SelfCorrectionPipeline
from velix_agent.core.session import Session
from velix_agent.providers.base import Provider
from velix_agent.sandbox.result import UnsupportedPlatformError
from velix_agent.test_runner.models import TestFramework, TestRunResult
from velix_agent.test_runner.runner import DynamicTestRunner
from velix_agent.tools.base import Tool
from velix_agent.tools.registry import create_default_tool_registry
from velix_agent.workspace.session import ShadowWorkspaceManager


class StepProvider(Provider):
    """Step-driven mock provider that yields predefined responses."""

    def __init__(self, responses: list[AgentResponse]) -> None:
        self.responses = list(responses)
        self.call_history: list[list[Message]] = []

    def generate(self, messages: list[Message], tools: list[Tool] | None = None) -> AgentResponse:
        self.call_history.append(messages)
        if self.responses:
            return self.responses.pop(0)
        return AgentResponse(status="success", text="All tasks completed.")

    @property
    def model_name(self) -> str:
        return "mock-step-provider"


def _make_agent(workspace_root: Path, provider: Provider) -> Agent:
    session = Session.create()
    config = VelixConfig(enable_memory=False, use_shadow_workspace=False)
    registry = create_default_tool_registry(workspace_root=workspace_root)
    agent = Agent(session=session, provider=provider, tool_registry=registry, config=config)
    agent.cwd = workspace_root
    return agent


def test_pipeline_first_try_success(tmp_path: Path) -> None:
    host_ws = tmp_path / "host"
    host_ws.mkdir()
    (host_ws / "main.py").write_text("def add(a, b): return a + b\n")

    provider = StepProvider([
        AgentResponse(status="success", text="I checked the code, it is correct."),
    ])
    agent = _make_agent(host_ws, provider)
    shadow_mgr = ShadowWorkspaceManager(host_ws)

    mock_runner = MagicMock(spec=DynamicTestRunner)
    mock_runner.workspace_root = host_ws
    mock_runner.run_tests.return_value = TestRunResult(
        framework=TestFramework.PYTEST,
        command=["pytest"],
        exit_code=0,
        stdout="1 passed\n",
        stderr="",
        duration=0.1,
        passed=True,
        summary="1 passed in 0.1s",
    )

    pipeline = SelfCorrectionPipeline(
        agent=agent,
        test_runner=mock_runner,
        shadow_manager=shadow_mgr,
        max_attempts=3,
    )

    result = pipeline.run(task_description="Verify add function")

    assert result.success is True
    assert result.total_attempts == 1
    assert result.stop_reason == "tests_passed"
    assert result.final_test_result is not None
    assert result.final_test_result.passed is True


def test_pipeline_self_corrects_and_passes_on_retry(tmp_path: Path) -> None:
    host_ws = tmp_path / "host"
    host_ws.mkdir()
    calc_file = host_ws / "calc.py"
    calc_file.write_text("def multiply(a, b): return a + b\n")  # Bug: + instead of *

    # Responses:
    # 1. Initial turn: Agent says it will write tests
    # 2. Repair turn: Agent fixes calc.py using write_file tool
    # 3. Final turn: Agent confirms fix
    provider = StepProvider([
        AgentResponse(status="success", text="Initial task initiated."),
        AgentResponse(
            status="success",
            text="Fixing multiplication logic.",
            tool_calls=[
                ToolCallPart(
                    id="call_fix",
                    tool_name="write_file",
                    args={"file_path": "calc.py", "content": "def multiply(a, b): return a * b\n"},
                )
            ],
        ),
        AgentResponse(status="success", text="Multiplication logic corrected."),
    ])

    agent = _make_agent(host_ws, provider)
    shadow_mgr = ShadowWorkspaceManager(host_ws)

    mock_runner = MagicMock(spec=DynamicTestRunner)
    mock_runner.workspace_root = host_ws

    # First test run fails; second test run passes
    fail_result = TestRunResult(
        framework=TestFramework.PYTEST,
        command=["pytest"],
        exit_code=1,
        stdout="FAILED tests/test_calc.py::test_mult - assert 4 == 6\n",
        stderr="",
        duration=0.1,
        passed=False,
        summary="FAILED tests/test_calc.py::test_mult",
    )
    pass_result = TestRunResult(
        framework=TestFramework.PYTEST,
        command=["pytest"],
        exit_code=0,
        stdout="1 passed\n",
        stderr="",
        duration=0.1,
        passed=True,
        summary="1 passed in 0.1s",
    )
    mock_runner.run_tests.side_effect = [fail_result, pass_result]

    pipeline = SelfCorrectionPipeline(
        agent=agent,
        test_runner=mock_runner,
        shadow_manager=shadow_mgr,
        max_attempts=3,
    )

    result = pipeline.run(task_description="Fix multiplication bug")

    assert result.success is True
    assert result.total_attempts == 2
    assert result.stop_reason == "tests_passed"
    assert len(result.attempts) == 1
    assert result.attempts[0].attempt_number == 1
    assert result.attempts[0].test_result.passed is False

    # Verify shadow workspace isolation: host remains untouched!
    assert calc_file.read_text() == "def multiply(a, b): return a + b\n"

    # Verify shadow workspace has the corrected file
    assert shadow_mgr.shadow_root is not None
    shadow_calc = shadow_mgr.shadow_root / "calc.py"
    assert shadow_calc.read_text() == "def multiply(a, b): return a * b\n"


def test_pipeline_exhausts_retries(tmp_path: Path) -> None:
    host_ws = tmp_path / "host"
    host_ws.mkdir()
    (host_ws / "code.py").write_text("x = 1\n")

    provider = StepProvider([
        AgentResponse(status="success", text="Initial attempt."),
        AgentResponse(status="success", text="Attempt 1 fix."),
        AgentResponse(status="success", text="Attempt 2 fix."),
    ])

    agent = _make_agent(host_ws, provider)
    shadow_mgr = ShadowWorkspaceManager(host_ws)

    mock_runner = MagicMock(spec=DynamicTestRunner)
    mock_runner.workspace_root = host_ws

    fail_result = TestRunResult(
        framework=TestFramework.PYTEST,
        command=["pytest"],
        exit_code=1,
        stdout="FAILED test_core.py::test_err\n",
        stderr="",
        duration=0.1,
        passed=False,
        summary="FAILED test_core.py::test_err",
    )
    mock_runner.run_tests.return_value = fail_result

    pipeline = SelfCorrectionPipeline(
        agent=agent,
        test_runner=mock_runner,
        shadow_manager=shadow_mgr,
        max_attempts=3,
    )

    result = pipeline.run(task_description="Fix persistent failure")

    assert result.success is False
    assert result.total_attempts == 3
    assert result.stop_reason == "max_retries_exhausted"
    assert len(result.attempts) == 3


def test_pipeline_provider_failure_handled(tmp_path: Path) -> None:
    host_ws = tmp_path / "host"
    host_ws.mkdir()

    provider = StepProvider([
        AgentResponse(text="", status="error", error="API Quota Exceeded"),
    ])

    agent = _make_agent(host_ws, provider)
    shadow_mgr = ShadowWorkspaceManager(host_ws)

    mock_runner = MagicMock(spec=DynamicTestRunner)
    pipeline = SelfCorrectionPipeline(
        agent=agent,
        test_runner=mock_runner,
        shadow_manager=shadow_mgr,
        max_attempts=3,
    )

    result = pipeline.run(task_description="Run initial task")
    assert result.success is False
    assert result.stop_reason == "initial_task_failed"


def test_pipeline_unsupported_linux() -> None:
    mock_agent = MagicMock(spec=Agent)
    mock_runner = MagicMock(spec=DynamicTestRunner)
    mock_shadow = MagicMock(spec=ShadowWorkspaceManager)

    with (
        patch("platform.system", return_value="Linux"),
        pytest.raises(UnsupportedPlatformError, match="Linux is unsupported"),
    ):
        SelfCorrectionPipeline(
            agent=mock_agent,
            test_runner=mock_runner,
            shadow_manager=mock_shadow,
        )


def test_pipeline_context_compaction_invokes_public_set_messages(tmp_path: Path) -> None:
    """Ensure context compaction in SelfCorrectionPipeline replaces context via set_messages."""
    host_ws = tmp_path / "host"
    host_ws.mkdir()
    (host_ws / "main.py").write_text("def run(): pass\n")

    provider = StepProvider([AgentResponse(status="success", text="ok")])
    agent = _make_agent(host_ws, provider)
    shadow_mgr = ShadowWorkspaceManager(host_ws)
    mock_runner = MagicMock(spec=DynamicTestRunner)

    # Populate context with long message history
    for i in range(10):
        agent.session.context.add_user_message(f"User message {i} with long text " * 50)
        agent.session.context.add_assistant_message(
            f"Assistant message {i} with long response " * 50
        )

    # Set threshold lower than current context size
    pipeline = SelfCorrectionPipeline(
        agent=agent,
        test_runner=mock_runner,
        shadow_manager=shadow_mgr,
        max_context_chars=500,
    )

    with patch.object(
        agent.session.context, "set_messages", wraps=agent.session.context.set_messages
    ) as mock_set:
        pipeline._maybe_compact_context()
        assert mock_set.called
        # Verify compacted messages are now in context
        compacted_msgs = agent.session.context.get_messages()
        assert any(
            (
                isinstance(m.content, list)
                and any("[Context Compaction" in getattr(p, "text", "") for p in m.content)
            )
            or (isinstance(m.content, str) and "[Context Compaction" in m.content)
            for m in compacted_msgs
        )
