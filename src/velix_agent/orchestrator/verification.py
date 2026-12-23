"""Evidence-based verification for completed orchestration steps."""

from dataclasses import dataclass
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


class StepVerifier(Protocol):
    def verify(self, step: TaskStep) -> VerificationResult: ...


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

    def verify(self, step: TaskStep) -> VerificationResult:
        if not step.success_criteria:
            return VerificationResult(
                VerificationStatus.INCONCLUSIVE,
                "No explicit success criteria; independent verification is unavailable.",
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
        return VerificationResult(VerificationStatus.VERIFIED, "All success criteria verified.")
