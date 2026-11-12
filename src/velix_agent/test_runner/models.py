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
