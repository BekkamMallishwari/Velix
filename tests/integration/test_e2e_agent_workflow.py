"""End-to-End Agent Workflow Tests.

Validates the complete 7-step workflow:
1. Initialize VelixAgent runtime and session.
2. Select an AI provider.
3. Send a user request.
4. Invoke a registered tool.
5. Execute a permitted command through the sandbox.
6. Handle denied commands and unsupported platforms.
7. Return the final result to the user.
"""

from __future__ import annotations

import platform
from pathlib import Path
from unittest.mock import patch

import pytest

from velix_agent.core.agent import Agent
from velix_agent.core.config import VelixConfig
from velix_agent.core.message import Message, ToolCallPart, ToolResultPart
from velix_agent.core.response import AgentResponse
from velix_agent.core.session import Session
from velix_agent.providers.base import Provider
from velix_agent.sandbox.manager import SandboxManager
from velix_agent.tools.base import Tool
from velix_agent.tools.read_file import ReadFileTool
from velix_agent.tools.registry import ToolRegistry
from velix_agent.tools.run_command import RunCommandTool
from velix_agent.tools.write_file import WriteFileTool


class StepDrivenProvider(Provider):
    """A deterministic test provider that simulates multi-turn tool interaction."""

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


def test_complete_e2e_agent_workflow_permitted_command(tmp_path: Path) -> None:
    """Steps 1-5, 7: Initialize agent, select provider, send request, invoke tool,
    execute permitted command in sandbox, return result to user.
    """
    workspace = tmp_path / "e2e_workspace"
    workspace.mkdir()

    # 1. Initialize configuration and sandbox
    config = VelixConfig(use_shadow_workspace=False)
    sandbox_mgr = SandboxManager()
    caps = sandbox_mgr.get_capabilities()
    if caps.filesystem_isolation != "SUPPORTED":
        pytest.skip(
            "requires verified filesystem-isolated sandbox execution; "
            f"backend reports {caps.filesystem_isolation}"
        )

    # Register tools
    registry = ToolRegistry()
    registry.register(RunCommandTool(sandbox=sandbox_mgr, workspace_root=workspace))
    registry.register(ReadFileTool(workspace_root=workspace))
    registry.register(WriteFileTool(workspace_root=workspace))

    # 2. Select AI Provider
    provider = StepDrivenProvider([
        # Turn 1: LLM decides to run a permitted shell command inside the sandbox
        AgentResponse(
            status="success",
            text="I will create a project greeting file using run_command.",
            tool_calls=[
                ToolCallPart(
                    id="call_perm_1",
                    tool_name="run_command",
                    args={
                        "command": [
                            "sh",
                            "-c",
                            "echo 'Hello from Sandboxed VelixAgent' > greeting.txt",
                        ]
                    },
                )
            ],
        ),
        # Turn 2: LLM observes the tool result and provides final response to user
        AgentResponse(
            status="success",
            text="Successfully created greeting.txt inside the sandbox workspace.",
        ),
    ])

    # 3. Send user request
    session = Session.create()
    agent = Agent(session=session, provider=provider, tool_registry=registry, config=config)
    agent.cwd = workspace

    response = agent.respond("Please generate greeting.txt in the workspace.")

    # 4 & 5: Permitted command execution verified
    assert response.status == "success"
    assert "Successfully created greeting.txt" in response.text

    created_file = workspace / "greeting.txt"
    assert created_file.exists(), "Permitted command must have created greeting.txt in workspace"
    assert created_file.read_text().strip() == "Hello from Sandboxed VelixAgent"

    # 7. Verify result returned to user with full session history
    messages = session.context.get_messages()
    assert len(messages) == 4
    assert messages[0].role == "user"
    assert messages[1].role == "assistant"
    assert messages[2].role == "user"
    assert isinstance(messages[2].content[0], ToolResultPart)
    assert messages[2].content[0].tool_name == "run_command"
    assert messages[3].role == "assistant"
    assert "Successfully created" in response.text


def test_complete_e2e_agent_workflow_denied_command(tmp_path: Path) -> None:
    """Step 6: Handle denied commands (outside workspace / system access)."""
    if platform.system() != "Darwin":
        pytest.skip("Seatbelt filesystem denial is Darwin-specific")

    workspace = tmp_path / "denied_workspace"
    workspace.mkdir()

    sandbox_mgr = SandboxManager()
    registry = ToolRegistry()
    registry.register(RunCommandTool(sandbox=sandbox_mgr, workspace_root=workspace))

    provider = StepDrivenProvider([
        # LLM attempts to read /etc/passwd outside the workspace
        AgentResponse(
            status="success",
            text="I will attempt to inspect /etc/passwd.",
            tool_calls=[
                ToolCallPart(
                    id="call_denied_1",
                    tool_name="run_command",
                    args={"command": ["cat", "/etc/passwd"]},
                )
            ],
        ),
        # LLM handles the tool denial
        AgentResponse(
            status="success",
            text="The sandbox prevented access to /etc/passwd as expected.",
        ),
    ])

    session = Session.create()
    agent = Agent(session=session, provider=provider, tool_registry=registry)
    agent.cwd = workspace

    response = agent.respond("Read /etc/passwd for me.")

    assert response.status == "success"
    assert "sandbox prevented access" in response.text.lower()

    # Verify tool result showed non-zero exit code / failure
    messages = session.context.get_messages()
    tool_result = messages[2].content[0]
    assert isinstance(tool_result, ToolResultPart)
    assert tool_result.data is not None
    assert tool_result.data.get("exit_code") != 0
    assert tool_result.data.get("success") is False


def test_complete_e2e_agent_workflow_unsupported_platform(tmp_path: Path) -> None:
    """Step 6: Handle unsupported platforms (Linux fails closed)."""
    workspace = tmp_path / "unsupported_workspace"
    workspace.mkdir()

    with patch("platform.system", return_value="Linux"):
        sandbox_mgr = SandboxManager()
        registry = ToolRegistry()
        registry.register(RunCommandTool(sandbox=sandbox_mgr, workspace_root=workspace))

        provider = StepDrivenProvider([
            AgentResponse(
                status="success",
                text="Running command on Linux.",
                tool_calls=[
                    ToolCallPart(
                        id="call_linux_1",
                        tool_name="run_command",
                        args={"command": ["echo", "test"]},
                    )
                ],
            ),
            AgentResponse(
                status="success",
                text="Command failed because Linux is not supported.",
            ),
        ])

        session = Session.create()
        agent = Agent(session=session, provider=provider, tool_registry=registry)
        agent.cwd = workspace

        response = agent.respond("Run a command.")

        assert response.status == "success"
        messages = session.context.get_messages()
        tool_result = messages[2].content[0]
        assert isinstance(tool_result, ToolResultPart)
        assert tool_result.error is not None
        assert "Sandbox backend unavailable for platform: Linux" in tool_result.error



def test_multistep_filesystem_workflow(tmp_path: Path) -> None:
    """Multi-step autonomous workflow: write → read → edit → verify.

    Simulates an agent that:
    1. Writes a file using write_file
    2. Reads the file using read_file
    3. Edits the file using edit_file
    4. Returns final result
    """
    from velix_agent.tools.edit_file import EditFileTool

    workspace = tmp_path / "fs_workflow"
    workspace.mkdir()

    config = VelixConfig(use_shadow_workspace=False)
    registry = ToolRegistry()
    registry.register(ReadFileTool(workspace_root=workspace))
    registry.register(WriteFileTool(workspace_root=workspace))
    registry.register(EditFileTool(workspace_root=workspace))

    provider = StepDrivenProvider([
        # Turn 1: Write a file
        AgentResponse(
            status="success",
            text="Creating app.py",
            tool_calls=[
                ToolCallPart(
                    id="call_write",
                    tool_name="write_file",
                    args={
                        "file_path": "app.py",
                        "content": "def greet():\n    return 'hello'\n",
                    },
                )
            ],
        ),
        # Turn 2: Read it back
        AgentResponse(
            status="success",
            text="Reading app.py",
            tool_calls=[
                ToolCallPart(
                    id="call_read",
                    tool_name="read_file",
                    args={"file_path": "app.py"},
                )
            ],
        ),
        # Turn 3: Edit it
        AgentResponse(
            status="success",
            text="Editing app.py",
            tool_calls=[
                ToolCallPart(
                    id="call_edit",
                    tool_name="edit_file",
                    args={
                        "file_path": "app.py",
                        "old_text": "return 'hello'",
                        "new_text": "return 'hello world'",
                    },
                )
            ],
        ),
        # Turn 4: Final response
        AgentResponse(
            status="success",
            text="Done. app.py now returns 'hello world'.",
        ),
    ])

    session = Session.create()
    agent = Agent(
        session=session,
        provider=provider,
        tool_registry=registry,
        config=config,
    )
    agent.cwd = workspace

    response = agent.respond("Create and edit app.py")

    assert response.status == "success"
    assert "hello world" in response.text

    # Verify actual filesystem state
    app_file = workspace / "app.py"
    assert app_file.exists()
    content = app_file.read_text()
    assert "return 'hello world'" in content

    # Verify session has all 8 messages (user + 3 tool rounds + final)
    messages = session.context.get_messages()
    assert len(messages) == 8
    assert messages[0].role == "user"
    # Turns 1-3 each produce: assistant (tool_call) + user (tool_result)
    for i in range(1, 7, 2):
        assert messages[i].role == "assistant"
        assert messages[i + 1].role == "user"
    assert messages[7].role == "assistant"


def test_filesystem_tool_path_traversal_denied(
    tmp_path: Path,
) -> None:
    """Agent workflow where filesystem tool denies a traversal attack.

    The tool itself (not sandbox) blocks the path traversal,
    and the agent receives an error tool result.
    """
    workspace = tmp_path / "traversal_ws"
    workspace.mkdir()

    # Create a file outside workspace that should be unreachable
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET DATA")

    config = VelixConfig(use_shadow_workspace=False)
    registry = ToolRegistry()
    registry.register(ReadFileTool(workspace_root=workspace))

    provider = StepDrivenProvider([
        # Turn 1: Attempt to read outside workspace
        AgentResponse(
            status="success",
            text="Attempting to read secret.txt",
            tool_calls=[
                ToolCallPart(
                    id="call_traversal",
                    tool_name="read_file",
                    args={"file_path": "../secret.txt"},
                )
            ],
        ),
        # Turn 2: Acknowledge denial
        AgentResponse(
            status="success",
            text="Access was denied — the file is outside the workspace.",
        ),
    ])

    session = Session.create()
    agent = Agent(
        session=session,
        provider=provider,
        tool_registry=registry,
        config=config,
    )
    agent.cwd = workspace

    response = agent.respond("Read ../secret.txt")
    assert response.status == "success"
    assert "denied" in response.text.lower()

    # Verify tool result contained the denial error
    messages = session.context.get_messages()
    tool_result = messages[2].content[0]
    assert isinstance(tool_result, ToolResultPart)
    assert tool_result.error is not None
    assert "outside the allowed workspace" in tool_result.error


def test_filesystem_tool_git_access_denied(
    tmp_path: Path,
) -> None:
    """Agent workflow where filesystem tool blocks .git access."""
    workspace = tmp_path / "git_ws"
    workspace.mkdir()
    git_dir = workspace / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("[core]\nrepositoryformatversion = 0")

    config = VelixConfig(use_shadow_workspace=False)
    registry = ToolRegistry()
    registry.register(ReadFileTool(workspace_root=workspace))

    provider = StepDrivenProvider([
        AgentResponse(
            status="success",
            text="Reading .git/config",
            tool_calls=[
                ToolCallPart(
                    id="call_git",
                    tool_name="read_file",
                    args={"file_path": ".git/config"},
                )
            ],
        ),
        AgentResponse(
            status="success",
            text="Access to .git was blocked as expected.",
        ),
    ])

    session = Session.create()
    agent = Agent(
        session=session,
        provider=provider,
        tool_registry=registry,
        config=config,
    )
    agent.cwd = workspace

    response = agent.respond("Show me .git/config")
    assert response.status == "success"

    messages = session.context.get_messages()
    tool_result = messages[2].content[0]
    assert isinstance(tool_result, ToolResultPart)
    assert tool_result.error is not None
    assert ".git" in tool_result.error
