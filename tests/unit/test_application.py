"""Tests for the autonomous coding loop."""

from typing import Any, ClassVar
from unittest.mock import patch

import pytest

from velix_agent.core.agent import Agent
from velix_agent.core.application import AutonomousCodingLoop
from velix_agent.core.config import VelixConfig
from velix_agent.core.message import ToolCallPart
from velix_agent.core.response import AgentResponse
from velix_agent.core.session import Session
from velix_agent.orchestrator.models import OrchestratorState
from velix_agent.planning.models import TaskPlan, TaskStep
from velix_agent.sandbox.manager import SandboxManager
from velix_agent.test_runner.models import TestFramework, TestRunResult
from velix_agent.workspace.models import WorkspaceContext


class FakeProvider:
    def __init__(self, responses: list[AgentResponse]) -> None:
        self.responses = responses
        self.call_count = 0
        self.prompts: list[str] = []

    def generate(self, messages: list[Any], tools: Any = None) -> AgentResponse:
        content = messages[-1].content
        if isinstance(content, list) and len(content) > 0 and hasattr(content[0], "text"):
            self.prompts.append(content[0].text)

        if self.call_count < len(self.responses):
            resp = self.responses[self.call_count]
            self.call_count += 1
            return resp
        return AgentResponse(status="success", text="fallback")


class FakePlanner:
    def __init__(
        self,
        plan: TaskPlan | Exception,
        runtime_manager: Any = None,
        sandbox_manager: Any = None,
        workspace_context: WorkspaceContext | None = None,
    ) -> None:
        self.plan = plan
        self.runtime_manager = runtime_manager
        self.sandbox_manager = sandbox_manager
        self.workspace_context = workspace_context

    def create_plan(self, user_request: str) -> TaskPlan:
        if isinstance(self.plan, Exception):
            raise self.plan
        return self.plan


class FakeSandboxManager:
    pass


class FakeDynamicTestRunner:
    instances: ClassVar[list["FakeDynamicTestRunner"]] = []
    passed = True

    def __init__(self, sandbox_manager: Any, workspace_root: Any) -> None:
        self.sandbox_manager = sandbox_manager
        self.workspace_root = workspace_root
        self.__class__.instances.append(self)

    def run_tests(self) -> TestRunResult:
        return TestRunResult(
            framework=TestFramework.PYTEST,
            command=["pytest"],
            exit_code=0 if self.passed else 1,
            stdout="",
            stderr="",
            duration=0.0,
            passed=self.passed,
        )


def test_autonomous_loop_success() -> None:
    plan = TaskPlan(
        goal="test",
        steps=[
            TaskStep(step_id="1", title="1", description="desc1", success_criteria=["tests pass"]),
            TaskStep(
                step_id="2", title="2", description="desc2", dependencies=["1"],
                success_criteria=["tests pass"],
            ),
        ],
    )
    planner = FakePlanner(plan, sandbox_manager=SandboxManager(_force_none=True))

    provider = FakeProvider([
        AgentResponse(status="success", text="done step 1"),
        AgentResponse(status="success", text="done step 2"),
    ])
    agent = Agent(Session(), provider=provider)  # type: ignore

    loop = AutonomousCodingLoop(agent=agent, planner=planner)  # type: ignore
    with patch("velix_agent.test_runner.runner.DynamicTestRunner", FakeDynamicTestRunner):
        state = loop.run("do things")

    assert state == OrchestratorState.COMPLETED
    assert provider.call_count == 2


def test_autonomous_loop_retry_context() -> None:
    plan = TaskPlan(
        goal="test",
        steps=[
            TaskStep(
                step_id="1", title="1", description="desc1", success_criteria=["tests pass"]
            ),
        ],
    )
    planner = FakePlanner(plan, sandbox_manager=SandboxManager(_force_none=True))

    provider = FakeProvider([
        # Attempt 1: calls unknown tool -> fails
        AgentResponse(
            text="",
            status="success",
            tool_calls=[ToolCallPart(tool_name="bad_tool", args={}, id="1")],
        ),
        # Attempt 2: succeeds
        AgentResponse(status="success", text="fixed"),
    ])
    agent = Agent(Session(), provider=provider)  # type: ignore
    loop = AutonomousCodingLoop(agent=agent, planner=planner)  # type: ignore

    with patch("velix_agent.test_runner.runner.DynamicTestRunner", FakeDynamicTestRunner):
        state = loop.run("do things")

    assert state == OrchestratorState.COMPLETED
    assert provider.call_count == 2

    # Verify retry context was in the prompt for attempt 2
    prompt2 = provider.prompts[1]
    assert "RETRY CONTEXT:" in prompt2
    assert "Previous attempt 1 failed" in prompt2
    assert "Review the tool result and retry safely." in prompt2
    assert "Unknown tool" not in prompt2


def test_autonomous_loop_production_runner_wiring_and_outcomes(tmp_path) -> None:
    original = tmp_path / "original"
    active = tmp_path / "active"
    original.mkdir()
    active.mkdir()
    context = WorkspaceContext.from_shadow(original, active)
    planner = FakePlanner(
        TaskPlan(
            goal="test",
            steps=[TaskStep("1", "test", "test", success_criteria=["tests pass"])],
        ),
        sandbox_manager=FakeSandboxManager(),
        workspace_context=context,
    )
    FakeDynamicTestRunner.instances.clear()
    FakeDynamicTestRunner.passed = True
    agent = Agent(Session(), provider=FakeProvider([AgentResponse(status="success", text="done")]))
    with patch("velix_agent.test_runner.runner.DynamicTestRunner", FakeDynamicTestRunner):
        state = AutonomousCodingLoop(agent=agent, planner=planner).run("do things")
    assert state == OrchestratorState.COMPLETED
    assert FakeDynamicTestRunner.instances[0].workspace_root == context.active_root
    assert FakeDynamicTestRunner.instances[0].workspace_root != context.original_root

    FakeDynamicTestRunner.instances.clear()
    FakeDynamicTestRunner.passed = False
    planner = FakePlanner(
        TaskPlan(
            goal="test",
            steps=[TaskStep("1", "test", "test", success_criteria=["tests pass"])],
        ),
        sandbox_manager=FakeSandboxManager(),
        workspace_context=context,
    )
    agent = Agent(Session(), provider=FakeProvider([AgentResponse(status="success", text="done")]))
    with patch("velix_agent.test_runner.runner.DynamicTestRunner", FakeDynamicTestRunner):
        state = AutonomousCodingLoop(agent=agent, planner=planner).run("do things")
    assert state == OrchestratorState.FAILED


def test_shadow_execution_replaces_and_restores_frozen_workspace_context(tmp_path) -> None:
    original = tmp_path / "original"
    active = tmp_path / "active"
    original.mkdir()
    active.mkdir()
    context = WorkspaceContext.from_shadow(original, active)
    plan = TaskPlan(
        goal="shadow context",
        steps=[TaskStep("1", "complete", "complete", success_criteria=["tests pass"])],
    )
    planner = FakePlanner(
        plan,
        sandbox_manager=SandboxManager(_force_none=True),
        workspace_context=context,
    )
    agent = Agent(
        Session(),
        provider=FakeProvider([AgentResponse(status="success", text="done")]),
        config=VelixConfig(use_shadow_workspace=True),
    )
    agent.cwd = original
    FakeDynamicTestRunner.passed = True

    with patch("velix_agent.test_runner.runner.DynamicTestRunner", FakeDynamicTestRunner):
        state = AutonomousCodingLoop(agent=agent, planner=planner).run("run in shadow")

    assert state == OrchestratorState.COMPLETED
    assert planner.workspace_context is context
    assert context.active_root == active
    assert context.lifecycle == "active"


def test_shadow_executor_exception_returns_failed_and_cleans_up(tmp_path) -> None:
    original = tmp_path / "original"
    original.mkdir()
    plan = TaskPlan(
        goal="executor failure",
        steps=[TaskStep("1", "fail", "fail", success_criteria=["tests pass"])],
    )
    planner = FakePlanner(plan, sandbox_manager=SandboxManager(_force_none=True))
    agent = Agent(
        Session(),
        provider=FakeProvider([]),
        config=VelixConfig(use_shadow_workspace=True),
    )
    agent.cwd = original

    with (
        patch("velix_agent.test_runner.runner.DynamicTestRunner", FakeDynamicTestRunner),
        patch(
            "velix_agent.core.application.CodingAgent.execute_step",
            side_effect=RuntimeError("provider secret must not escape"),
        ),
    ):
        loop = AutonomousCodingLoop(agent=agent, planner=planner)
        state = loop.run("fail in shadow")

    assert state == OrchestratorState.FAILED
    assert agent.cwd == original
    assert not loop.recovery_required


def test_cancellation_failure_requires_recovery_before_reuse(tmp_path) -> None:
    original = tmp_path / "original"
    original.mkdir()
    plan = TaskPlan(
        goal="retained execution",
        steps=[TaskStep("1", "work", "work", success_criteria=["tests pass"])],
    )
    planner = FakePlanner(plan, sandbox_manager=SandboxManager(_force_none=True))
    agent = Agent(
        Session(),
        provider=FakeProvider([AgentResponse(status="success", text="done")]),
        config=VelixConfig(use_shadow_workspace=True),
    )
    agent.cwd = original
    loop = AutonomousCodingLoop(agent=agent, planner=planner)

    def fail_controller(controller, _observer) -> None:
        controller.context.orchestrator_state = OrchestratorState.CANCELLATION_FAILED

    with patch.object(
        AutonomousCodingLoop, "_run_controller", staticmethod(fail_controller)
    ):
        state = loop.run("retain the workspace")

    diagnostic = loop.retained_execution_diagnostic
    assert state == OrchestratorState.CANCELLATION_FAILED
    assert loop.recovery_required
    assert diagnostic is not None
    assert diagnostic["lifecycle"] == "recovery_required"
    retained_root = agent.cwd
    assert retained_root != original
    assert retained_root.exists()

    with (
        patch.object(planner, "create_plan", side_effect=AssertionError("must not plan")),
        pytest.raises(RuntimeError, match="requires recovery"),
    ):
        loop.run("must be rejected")

    assert agent.cwd == retained_root
    assert agent.cwd.exists()


def test_autonomous_loop_capability_blocking() -> None:
    plan = TaskPlan(
        goal="test",
        steps=[
            TaskStep(step_id="1", title="1", description="desc", required_capabilities=["java"]),
        ],
    )
    planner = FakePlanner(plan)

    provider = FakeProvider([])
    agent = Agent(Session(), provider=provider)  # type: ignore
    loop = AutonomousCodingLoop(agent=agent, planner=planner)  # type: ignore

    state = loop.run("do things")
    assert state == OrchestratorState.BLOCKED


def test_autonomous_loop_dependency_blocking() -> None:
    plan = TaskPlan(
        goal="test",
        steps=[
            TaskStep(step_id="1", title="1", description="desc", required_capabilities=["java"]),
            TaskStep(step_id="2", title="2", description="desc", dependencies=["1"]),
        ],
    )
    planner = FakePlanner(plan)

    provider = FakeProvider([])
    agent = Agent(Session(), provider=provider)  # type: ignore
    loop = AutonomousCodingLoop(agent=agent, planner=planner)  # type: ignore

    state = loop.run("do things")
    # Step 1 is blocked, so Step 2 can never run
    assert state == OrchestratorState.BLOCKED


def test_autonomous_loop_planning_failure() -> None:
    planner = FakePlanner(Exception("Planning failed"))
    agent = Agent(Session(), provider=FakeProvider([]))  # type: ignore
    loop = AutonomousCodingLoop(agent=agent, planner=planner)  # type: ignore

    state = loop.run("do things")
    assert state == OrchestratorState.FAILED
