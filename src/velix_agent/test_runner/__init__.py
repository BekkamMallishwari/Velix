"""Test runner package for VelixAgent."""

from velix_agent.test_runner.detector import detect_test_framework
from velix_agent.test_runner.models import TestFramework, TestRunResult
from velix_agent.test_runner.runner import DynamicTestRunner

__all__ = [
    "DynamicTestRunner",
    "TestFramework",
    "TestRunResult",
    "detect_test_framework",
]
