"""Evidence-based verification for completed orchestration steps."""

from dataclasses import dataclass, field
from enum import StrEnum
from threading import Event
from typing import Protocol

from velix_agent.planning.models import TaskStep
from velix_agent.test_runner.runner import DynamicTestRunner
from velix_agent.workspace.models import WorkspaceContext


class VerificationStatus(StrEnum):
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass(frozen=True)
class VerificationResult:
    status: VerificationStatus
    reason: str
    evidence: dict[str, object] = field(default_factory=dict)


class StepVerifier(Protocol):
    def verify(
        self, step: TaskStep, execution_metadata: dict[str, object] | None = None
    ) -> VerificationResult: ...


class EvidenceVerifier:
    """Evaluate the small, deliberately explicit criteria vocabulary we support."""

    def __init__(
        self,
        workspace_context: WorkspaceContext | None = None,
        test_runner: DynamicTestRunner | None = None,
        cancellation: Event | None = None,
    ) -> None:
        self.workspace_context = workspace_context
        self.test_runner = test_runner
        self.cancellation = cancellation

    def _cancelled(self) -> bool:
        return self.cancellation is not None and self.cancellation.is_set()

    def verify(
        self, step: TaskStep, execution_metadata: dict[str, object] | None = None
    ) -> VerificationResult:
        metadata = execution_metadata or {}
        if metadata.get("change_tracking_complete") is False or metadata.get(
            "ownership_unresolved"
        ) is True:
            return VerificationResult(
                VerificationStatus.INCONCLUSIVE,
                "Workspace change ownership is unresolved; verification cannot make a safe claim.",
                {"step_id": step.step_id, "tracking_complete": False},
            )
        if not step.success_criteria:
            return VerificationResult(
                VerificationStatus.INCONCLUSIVE,
                "No explicit success criteria; independent verification is unavailable.",
                {"step_id": step.step_id, "verification_steps": len(step.verification_steps)},
            )

        try:
            root = self.workspace_context.require_active() if self.workspace_context else None
        except (OSError, RuntimeError, ValueError):
                return VerificationResult(
                VerificationStatus.INCONCLUSIVE, "Active workspace is unavailable."
            )

        unknown: list[str] = []
        for criterion in step.success_criteria:
            if self._cancelled():
                return VerificationResult(
                    VerificationStatus.INCONCLUSIVE, "Verification cancelled."
                )
            text = criterion.strip()
            lower = text.lower()
            if lower.startswith(("file exists:", "required file:", "file: ")):
                if root is None:
                    return VerificationResult(
                        VerificationStatus.INCONCLUSIVE,
                        "File criteria require an active workspace.",
                    )
                rel = text.split(":", 1)[1].strip()
                candidate = (root / rel).resolve()
                try:
                    candidate.relative_to(root)
                except ValueError:
                    return VerificationResult(
                        VerificationStatus.FAILED,
                        "Required file is outside the active workspace.",
                    )
                if not candidate.is_file():
                    return VerificationResult(
                        VerificationStatus.FAILED, f"Required file is missing: {rel}"
                    )
            elif lower in {"tests pass", "tests passed", "test suite passes", "tests must pass"}:
                if self.test_runner is None:
                    return VerificationResult(
                        VerificationStatus.INCONCLUSIVE, "Test verification is unavailable."
                    )
                if root is None or self.test_runner.workspace_root != root:
                    return VerificationResult(
                        VerificationStatus.INCONCLUSIVE,
                        "Test runner is not bound to the active workspace.",
                    )
                result = self.test_runner.run_tests()
                if self._cancelled():
                    return VerificationResult(
                        VerificationStatus.INCONCLUSIVE, "Verification cancelled."
                    )
                if not result.passed:
                    return VerificationResult(
                        VerificationStatus.FAILED, "Test verification failed."
                    )
            else:
                unknown.append(text)

        if unknown:
            return VerificationResult(
                VerificationStatus.INCONCLUSIVE, "Unsupported success criteria."
            )
        if self._cancelled():
            return VerificationResult(VerificationStatus.INCONCLUSIVE, "Verification cancelled.")
        changed_files: list[str] = []
        for key in ("created_files", "modified_files", "deleted_files"):
            values = metadata.get(key, [])
            if isinstance(values, list):
                changed_files.extend(path for path in values if isinstance(path, str))
        return VerificationResult(
            VerificationStatus.VERIFIED,
            "All success criteria verified.",
            {
                "step_id": step.step_id,
                "changed_files": changed_files[:50],
                "expected_outcomes": len(step.expected_outcomes),
                "verification_steps": len(step.verification_steps),
            },
        )
