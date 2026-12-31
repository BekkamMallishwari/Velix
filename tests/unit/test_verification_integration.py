from pathlib import Path

from velix_agent.orchestrator.verification import EvidenceVerifier, VerificationStatus
from velix_agent.planning.models import TaskStep
from velix_agent.workspace.models import WorkspaceContext


def test_verifier_preserves_step_and_changed_file_evidence(tmp_path: Path) -> None:
    result = EvidenceVerifier(WorkspaceContext(tmp_path, tmp_path, lifecycle="host")).verify(
        TaskStep(
            "s1", "verify", "verify", success_criteria=["file exists: output.txt"],
            expected_outcomes=["output exists"], verification_steps=["inspect output"],
        ),
        {"created_files": ["output.txt"], "change_tracking_complete": True},
    )
    assert result.status == VerificationStatus.FAILED
    assert result.evidence == {}


def test_incomplete_tracking_is_inconclusive() -> None:
    step = TaskStep("s1", "verify", "verify", success_criteria=["file exists: output.txt"])
    result = EvidenceVerifier().verify(
        step, {"change_tracking_complete": False, "ownership_unresolved": True}
    )
    assert result.status == VerificationStatus.INCONCLUSIVE
    assert result.evidence["tracking_complete"] is False
