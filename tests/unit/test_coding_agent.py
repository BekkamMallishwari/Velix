"""Tests for CodingAgent boundary."""

from typing import Any

from velix_agent.analysis.models import ResultClassification
from velix_agent.core.coding_agent import CodingAgent
from velix_agent.core.message import Message, ToolResultPart
from velix_agent.core.response import AgentResponse
from velix_agent.planning.models import TaskStep


class MockAgent:
    def __init__(self, turns: list[Any]) -> None:
        self.turns = turns
        self.turn_count = 0
        self.memory_injections: list[tuple[str, list[Any]]] = []

    def _inject_project_memory(self, user_input: str, parts: list[Any]) -> None:
        self.memory_injections.append((user_input, parts))
        parts.append("memory_injected")

    def execute_turn(self, new_messages: list[Message], budget: Any = None) -> AgentResponse | None:
        if self.turn_count >= len(self.turns):
            return AgentResponse(text="", status="success")

        turn = self.turns[self.turn_count]
        self.turn_count += 1

        if isinstance(turn, AgentResponse):
            return turn

        if isinstance(turn, ToolResultPart):
            new_messages.append(Message(role="user", content=[turn]))
            return None

        return None


class WorkspaceMockAgent(MockAgent):
    def __init__(self, turns: list[Any], cwd: str) -> None:
        super().__init__(turns)
        self.cwd = cwd

def test_coding_agent_successful_step() -> None:
    # LLM gives final response immediately
    agent = MockAgent([AgentResponse(text="Done", status="success")])
    coding_agent = CodingAgent(agent) # type: ignore

    step = TaskStep(step_id="1", title="test", description="test")
    res = coding_agent.execute_step(step)

    assert res.step_id == "1"
    assert res.analysis is not None
    assert res.analysis.classification == ResultClassification.SUCCESS
    assert agent.turn_count == 1

def test_coding_agent_tool_error_aborts() -> None:
    # LLM calls tool, tool returns error
    turn = ToolResultPart(tool_name="run_command", tool_call_id="1", error="Command failed")
    agent = MockAgent([turn])
    coding_agent = CodingAgent(agent) # type: ignore

    step = TaskStep(step_id="1", title="test", description="test")
    res = coding_agent.execute_step(step)

    assert res.analysis is not None
    assert res.analysis.classification == ResultClassification.RETRYABLE_FAILURE
    assert res.error == "Command failed"
    # It aborted after 1 turn
    assert agent.turn_count == 1


def test_retry_context_never_replays_raw_tool_errors() -> None:
    hostile = "Unexpected error: TOKEN=secret-value command=sh -c cat /private/secret"
    agent = MockAgent([AgentResponse(text="Done", status="success")])
    coding_agent = CodingAgent(agent)  # type: ignore

    step = TaskStep(
        step_id="1",
        title="retry",
        description="retry safely",
        retry_context=hostile,
    )
    coding_agent.execute_step(step)

    prompt = agent.memory_injections[0][0]
    assert "secret-value" not in prompt
    assert "/private/secret" not in prompt
    assert hostile not in prompt


def test_coding_agent_preserves_combined_lifecycle_failure_metadata() -> None:
    turn = ToolResultPart(
        tool_name="run_command",
        tool_call_id="1",
        error="Sandbox execution failed; lifecycle cleanup was incomplete.",
        data={
            "original_exception": ValueError("backend failure"),
            "cleanup_diagnostics": {"registry_cleanup": "RuntimeError"},
            "execution_id": "exec-1",
            "combined_failure": True,
            "lifecycle_cleanup_failed": True,
        },
    )
    result = CodingAgent(MockAgent([turn])).execute_step(
        TaskStep(step_id="1", title="test", description="test")
    )

    assert result.analysis is not None
    assert result.analysis.classification == ResultClassification.RETRYABLE_FAILURE
    assert result.execution_metadata["combined_failure"] is True
    assert result.execution_metadata["execution_id"] == "exec-1"

def test_coding_agent_run_command_failure_aborts() -> None:
    # Tool returns data but exit_code != 0
    turn = ToolResultPart(
        tool_name="run_command",
        tool_call_id="1",
        data={"exit_code": 1, "stdout": "", "stderr": "command not found"}
    )
    agent = MockAgent([turn])
    coding_agent = CodingAgent(agent) # type: ignore

    step = TaskStep(step_id="1", title="test", description="test")
    res = coding_agent.execute_step(step)

    assert res.analysis is not None
    assert res.analysis.classification == ResultClassification.RETRYABLE_FAILURE
    assert agent.turn_count == 1

def test_coding_agent_timeout() -> None:
    # LLM makes successful tool calls endlessly (exceeds MAX_STEPS = 5)
    turn = ToolResultPart(
        tool_name="list_directory",
        tool_call_id="1",
        data={"items": []}
    )
    # Give it 10 turns of successful tool calls
    agent = MockAgent([turn] * 10)
    coding_agent = CodingAgent(agent) # type: ignore

    step = TaskStep(step_id="1", title="test", description="test")
    res = coding_agent.execute_step(step)

    assert res.analysis is not None
    assert res.analysis.classification == ResultClassification.TIMEOUT
    assert agent.turn_count == 5  # Internal MAX_STEPS is 5

def test_coding_agent_memory_injection() -> None:
    agent = MockAgent([AgentResponse(text="Done", status="success")])
    coding_agent = CodingAgent(agent) # type: ignore

    step = TaskStep(step_id="1", title="memtest", description="memtest")
    coding_agent.execute_step(step)

    assert len(agent.memory_injections) == 1
    user_input, parts = agent.memory_injections[0]
    assert "memtest" in user_input
    assert "memory_injected" in parts


def test_coding_agent_reports_bounded_workspace_changes(tmp_path) -> None:
    (tmp_path / "existing.txt").write_text("old")
    agent = WorkspaceMockAgent([AgentResponse(text="Done", status="success")], str(tmp_path))
    result = CodingAgent(agent).execute_step(
        TaskStep(step_id="tracked", title="tracked", description="tracked")
    )
    assert result.execution_metadata["created_files"] == []
    assert result.execution_metadata["modified_files"] == []
    assert result.execution_metadata["change_tracking_complete"] is True
    assert result.execution_metadata["step_id"] == "tracked"
    assert "duration_seconds" in result.execution_metadata


def test_coding_agent_prompt_contains_bounded_task_metadata() -> None:
    agent = MockAgent([AgentResponse(text="Done", status="success")])
    step = TaskStep(
        step_id="step-1",
        title="metadata",
        description="do the work",
        preconditions=["working tree is available"],
        relevant_files=["src/example.py"],
        relevant_directories=["src"],
        expected_outcomes=["file is updated"],
        verification_steps=["run focused tests"],
        risks=["may conflict with user edits"],
    )

    CodingAgent(agent).execute_step(step)  # type: ignore

    prompt = agent.memory_injections[0][0]
    assert "BOUNDED TASK STEP METADATA" in prompt
    assert '"expected_outcomes": ["file is updated"]' in prompt
    assert "src/example.py" in prompt


def test_task_step_metadata_items_are_bounded() -> None:
    try:
        TaskStep(
            step_id="1", title="title", description="description",
            risks=["x" * 501],
        )
    except ValueError as error:
        assert "risks" in str(error)
    else:
        raise AssertionError("oversized metadata item was accepted")
