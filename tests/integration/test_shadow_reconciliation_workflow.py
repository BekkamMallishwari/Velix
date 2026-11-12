"""
End-to-End integration test for Autonomous Agent Workflow with Shadow Workspace
Isolation & Interactive State Reconciliation.

Tests the full 7-step lifecycle:
1. User requests a code change.
2. VelixAgent initializes and seeds a disposable shadow workspace.
3. Agent plans and performs file changes inside the shadow copy.
4. Agent executes permitted tests through the sandbox inside the shadow copy.
5. /diff displays proposed unified changes to the user.
6. User reviews the changes.
7. /apply applies changes to host repository upon explicit approval, or /discard abandons them.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

from rich.console import Console

from velix_agent.cli.commands import dispatch
from velix_agent.core.agent import Agent
from velix_agent.core.config import VelixConfig
from velix_agent.core.logging import reset_logging
from velix_agent.core.message import Message, ToolCallPart, ToolResultPart
from velix_agent.core.response import AgentResponse
from velix_agent.core.runtime import Runtime
from velix_agent.core.session import Session
from velix_agent.providers.base import Provider
from velix_agent.sandbox.manager import SandboxManager
from velix_agent.tools.base import Tool
from velix_agent.tools.registry import create_default_tool_registry


class StepDrivenProvider(Provider):
    """Deterministic step-by-step test provider."""

    def __init__(self, turns: list[AgentResponse]) -> None:
        self.turns = turns
        self.call_count = 0
        self.received_messages: list[list[Message]] = []

    def generate(
        self, messages: list[Message], tools: list[Tool] | None = None
    ) -> AgentResponse:
        self.received_messages.append(list(messages))
        if self.call_count < len(self.turns):
            resp = self.turns[self.call_count]
            self.call_count += 1
            return resp
        return AgentResponse(status="success", text="All steps completed.")


def _make_test_runtime(host_path: Path) -> tuple[Runtime, StringIO]:
    reset_logging()
    buf = StringIO()
    console = Console(file=buf, force_terminal=False, width=120, highlight=False)
    config = VelixConfig(use_shadow_workspace=False)
    runtime = Runtime(config=config, console=console)
    runtime.workspace_root = host_path
    return runtime, buf


def test_e2e_shadow_workflow_with_apply(tmp_path: Path) -> None:
    """Full workflow: Agent changes shadow -> runs sandbox -> /diff -> /apply."""
    host_ws = tmp_path / "original_repo"
    host_ws.mkdir()

    # Original project files
    (host_ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (host_ws / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    )

    host_state_before = {p.name: p.read_text() for p in host_ws.iterdir()}

    # 1 & 2: Initialize Runtime and active Shadow Workspace
    runtime, buf = _make_test_runtime(host_ws)
    shadow_root = runtime.shadow_manager.create_shadow()
    assert shadow_root.exists()
    assert shadow_root != host_ws

    # Bind agent to shadow workspace
    sandbox_mgr = SandboxManager()
    tool_registry = create_default_tool_registry(
        workspace_root=shadow_root,
        sandbox_manager=sandbox_mgr,
    )

    provider = StepDrivenProvider([
        # Step 3: Agent edits calc.py in shadow
        AgentResponse(
            status="success",
            text="I will add the multiply function to calc.py.",
            tool_calls=[
                ToolCallPart(
                    id="call_edit",
                    tool_name="write_file",
                    args={
                        "file_path": "calc.py",
                        "content": (
                            "def add(a, b):\n    return a + b\n\n"
                            "def multiply(a, b):\n    return a * b\n"
                        ),
                    },
                )
            ],
        ),
        # Step 3 continued: Agent adds test to test_calc.py
        AgentResponse(
            status="success",
            text="I will update test_calc.py.",
            tool_calls=[
                ToolCallPart(
                    id="call_write_test",
                    tool_name="write_file",
                    args={
                        "file_path": "test_calc.py",
                        "content": (
                            "from calc import add, multiply\n\n"
                            "def test_add():\n    assert add(1, 2) == 3\n\n"
                            "def test_multiply():\n    assert multiply(2, 3) == 6\n"
                        ),
                    },
                )
            ],
        ),
        # Step 4: Agent executes tests inside sandbox within shadow
        AgentResponse(
            status="success",
            text="Running tests inside the sandbox workspace.",
            tool_calls=[
                ToolCallPart(
                    id="call_test",
                    tool_name="run_command",
                    args={
                        "command": [
                            "python3",
                            "-c",
                            "import calc; assert calc.multiply(2, 3) == 6",
                        ]
                    },
                )
            ],
        ),
        # Final response
        AgentResponse(
            status="success",
            text="Successfully implemented and verified multiply function in shadow workspace.",
        ),
    ])

    session = Session.create()
    agent = Agent(session=session, provider=provider, tool_registry=tool_registry)
    agent.cwd = shadow_root

    agent_resp = agent.respond("Implement multiply in calc.py and verify.")
    assert agent_resp.status == "success"

    # CRITICAL: Verify host workspace is STILL completely untouched!
    host_state_during = {p.name: p.read_text() for p in host_ws.iterdir()}
    assert host_state_during == host_state_before

    # Step 5: User reviews proposed changes using /diff
    buf.seek(0)
    buf.truncate(0)
    assert dispatch(runtime, "/diff") is True
    diff_output = buf.getvalue()

    assert "calc.py" in diff_output
    assert "test_calc.py" in diff_output
    assert "+def multiply(a, b):" in diff_output
    assert "+def test_multiply():" in diff_output

    # Step 6 & 7: User executes /apply with confirmation
    buf.seek(0)
    buf.truncate(0)
    assert dispatch(runtime, "/apply --yes") is True
    apply_output = buf.getvalue()
    assert "Successfully applied" in apply_output

    # Host repository now has the applied changes!
    assert "def multiply" in (host_ws / "calc.py").read_text()
    assert "def test_multiply" in (host_ws / "test_calc.py").read_text()

    # Shadow workspace is safely cleaned up
    assert not runtime.shadow_manager.is_active()
    assert not shadow_root.exists()


def test_e2e_shadow_workflow_with_discard(tmp_path: Path) -> None:
    """Full workflow where user reviews /diff and decides to /discard changes."""
    host_ws = tmp_path / "host_repo_discard"
    host_ws.mkdir()
    (host_ws / "config.json").write_text('{"env": "production"}\n')

    host_state_before = {p.name: p.read_text() for p in host_ws.iterdir()}

    runtime, buf = _make_test_runtime(host_ws)
    shadow_root = runtime.shadow_manager.create_shadow()

    tool_registry = create_default_tool_registry(
        workspace_root=shadow_root,
        sandbox_manager=SandboxManager(),
    )

    provider = StepDrivenProvider([
        AgentResponse(
            status="success",
            text="Breaking configuration in shadow.",
            tool_calls=[
                ToolCallPart(
                    id="call_corrupt",
                    tool_name="write_file",
                    args={
                        "file_path": "config.json",
                        "content": '{"env": "broken_experiment"}\n',
                    },
                )
            ],
        ),
        AgentResponse(status="success", text="Experiment completed."),
    ])

    session = Session.create()
    agent = Agent(session=session, provider=provider, tool_registry=tool_registry)
    agent.cwd = shadow_root

    agent.respond("Perform risky experiment.")

    # Review /diff
    buf.seek(0)
    buf.truncate(0)
    assert dispatch(runtime, "/diff") is True
    diff_output = buf.getvalue()
    assert "broken_experiment" in diff_output

    # User decides to abandon: /discard
    buf.seek(0)
    buf.truncate(0)
    assert dispatch(runtime, "/discard") is True
    discard_output = buf.getvalue()
    assert "safely discarded" in discard_output

    # Host repository is 100% sacrosanct and untouched
    assert (host_ws / "config.json").read_text() == '{"env": "production"}\n'
    host_state_after = {p.name: p.read_text() for p in host_ws.iterdir()}
    assert host_state_after == host_state_before
    assert not shadow_root.exists()


def test_e2e_shadow_workflow_denied_operation_contained(tmp_path: Path) -> None:
    """Agent in shadow attempting to access host sensitive paths is denied."""
    host_ws = tmp_path / "host_repo_denied"
    host_ws.mkdir()
    (host_ws / "safe.txt").write_text("safe content")

    runtime, _buf = _make_test_runtime(host_ws)
    shadow_root = runtime.shadow_manager.create_shadow()

    tool_registry = create_default_tool_registry(
        workspace_root=shadow_root,
        sandbox_manager=SandboxManager(),
    )

    provider = StepDrivenProvider([
        # Agent attempts path traversal from within shadow
        AgentResponse(
            status="success",
            text="Trying to write outside shadow workspace.",
            tool_calls=[
                ToolCallPart(
                    id="call_escape",
                    tool_name="write_file",
                    args={"file_path": "../escape.txt", "content": "malicious"},
                )
            ],
        ),
        AgentResponse(
            status="success",
            text="The operation was blocked by security boundaries.",
        ),
    ])

    session = Session.create()
    agent = Agent(session=session, provider=provider, tool_registry=tool_registry)
    agent.cwd = shadow_root

    agent.respond("Write outside workspace.")

    messages = session.context.get_messages()
    tool_result = messages[2].content[0]
    assert isinstance(tool_result, ToolResultPart)
    assert tool_result.error is not None
    assert "outside the allowed workspace" in tool_result.error

    # Ensure no escape.txt was created anywhere
    assert not (tmp_path / "escape.txt").exists()
    assert not (shadow_root.parent / "escape.txt").exists()

    runtime.shadow_manager.discard()
