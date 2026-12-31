"""End-to-end regression coverage for Phase 5 execution and verification."""

from pathlib import Path

from velix_agent.core.coding_agent import CodingAgent
from velix_agent.core.response import AgentResponse
from velix_agent.orchestrator.verification import EvidenceVerifier, VerificationStatus
from velix_agent.planning.models import TaskStep
from velix_agent.tools.edit_file import EditFileTool
from velix_agent.tools.read_file import ReadFileTool
from velix_agent.tools.write_file import WriteFileTool
from velix_agent.workspace.change_tracker import WorkspaceChangeTracker
from velix_agent.workspace.models import WorkspaceContext


class Agent:
    def __init__(self, root: Path, turns: list[object]) -> None:
        self.cwd = root
        self.turns = turns
        self.index = 0
        self.memory: list[str] = []

    def _inject_project_memory(self, prompt: str, parts: list[object]) -> None:
        self.memory.append(prompt)

    def execute_turn(self, messages, budget=None, cancellation=None):  # type: ignore[no-untyped-def]
        turn = self.turns[self.index]
        self.index += 1
        if isinstance(turn, AgentResponse):
            return turn
        messages.append(type(messages[0])(role="user", content=[turn]))
        return None


def test_complete_creation_tracking_and_verification(tmp_path: Path) -> None:
    agent = Agent(tmp_path, [AgentResponse(text="done", status="success")])
    tracker = WorkspaceChangeTracker(tmp_path)
    before = tracker.snapshot()
    assert WriteFileTool(tmp_path).execute(file_path="out.txt", content="ok").status == "success"
    result = CodingAgent(agent).execute_step(
        TaskStep("s1", "create", "create", success_criteria=["file exists: out.txt"])
    )
    # The operation occurred before this step, so it is intentionally baseline/pre-existing.
    assert result.execution_metadata["change_tracking_complete"] is True
    assert EvidenceVerifier(WorkspaceContext(tmp_path, tmp_path, lifecycle="host")).verify(
        TaskStep("s1", "verify", "verify", success_criteria=["file exists: out.txt"]),
        {"change_tracking_complete": True, "created_files": ["out.txt"]},
    ).status == VerificationStatus.VERIFIED
    assert before.complete


def test_stale_edit_and_exact_mismatch_preserve_file(tmp_path: Path) -> None:
    path = tmp_path / "code.py"
    path.write_text("old")
    version = ReadFileTool(tmp_path).execute(file_path="code.py").data["content_hash"]
    path.write_text("user")
    stale = EditFileTool(tmp_path).execute(
        file_path="code.py", old_text="user", new_text="agent", expected_hash=version
    )
    mismatch = EditFileTool(tmp_path).execute(file_path="code.py", old_text="missing", new_text="x")
    assert stale.status == "error" and mismatch.status == "error"
    assert path.read_text() == "user"


def test_incomplete_tracking_cannot_verify_success(tmp_path: Path) -> None:
    step = TaskStep("s1", "verify", "verify", success_criteria=["file exists: x"])
    result = EvidenceVerifier().verify(
        step, {"change_tracking_complete": False, "ownership_unresolved": True}
    )
    assert result.status == VerificationStatus.INCONCLUSIVE


def test_deleted_file_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "gone.txt"
    path.write_text("gone")
    tracker = WorkspaceChangeTracker(tmp_path)
    before = tracker.snapshot()
    path.unlink()
    report = tracker.compare(before, tracker.snapshot())
    assert report.deleted_files == ["gone.txt"]
