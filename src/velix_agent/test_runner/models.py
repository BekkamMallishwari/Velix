"""Data models for test runner execution and results."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class TestFramework(StrEnum):
    """Supported or detected test frameworks."""

    __test__ = False

    PYTEST = "pytest"
    UNITTEST = "unittest"
    NPM = "npm"
    CUSTOM = "custom"
    UNKNOWN = "unknown"


@dataclass
class TestRunResult:
    """Result of running tests within the sandbox."""

    __test__ = False

    framework: TestFramework
    command: list[str]
    exit_code: int
    stdout: str
    stderr: str
    duration: float
    passed: bool
    timeout: bool = False
    truncated: bool = False
    summary: str = ""
    metadata: dict[str, object] = field(default_factory=dict)

class SuiteType(StrEnum):
    """Categorical classification of verification and test suites."""

    __test__ = False

    LINT = "lint"
    UNIT = "unit"
    INTEGRATION = "integration"
    E2E = "e2e"
    CUSTOM = "custom"


# Canonical execution order: lint -> unit -> integration -> e2e -> custom
SUITE_ORDER_MAP: dict[SuiteType, int] = {
    SuiteType.LINT: 10,
    SuiteType.UNIT: 20,
    SuiteType.INTEGRATION: 30,
    SuiteType.E2E: 40,
    SuiteType.CUSTOM: 50,
}


@dataclass
class TestSuite:
    """A discrete test or verification suite with an isolated command and boundary."""

    __test__ = False

    name: str
    suite_type: SuiteType
    command: list[str]
    timeout: int = 30
    required: bool = True
    framework: TestFramework = TestFramework.CUSTOM
    description: str = ""
    metadata: dict[str, object] = field(default_factory=dict)

    @property
    def order_rank(self) -> int:
        """Deterministic sorting rank based on suite type."""
        return SUITE_ORDER_MAP.get(self.suite_type, 99)


def sort_test_suites(suites: list[TestSuite]) -> list[TestSuite]:
    """Sort test suites deterministically by canonical order: lint -> unit -> integration -> e2e."""
    return sorted(suites, key=lambda s: (s.order_rank, s.name))


@dataclass
class MultiSuiteResult:
    """Aggregated outcome of multi-suite test orchestration."""

    __test__ = False

    passed: bool
    suite_results: dict[str, TestRunResult] = field(default_factory=dict)
    failing_suite: str | None = None
    total_duration: float = 0.0
    cancelled: bool = False
    skipped_suites: list[str] = field(default_factory=list)
    summary: str = ""
    metadata: dict[str, object] = field(default_factory=dict)
