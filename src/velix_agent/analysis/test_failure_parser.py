"""Parsing and structured extraction of test failures, syntax errors, and tracebacks."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum


class FailureKind(StrEnum):
    """Categorized kind of test or code failure."""

    SYNTAX_ERROR = "syntax_error"
    INDENTATION_ERROR = "indentation_error"
    IMPORT_ERROR = "import_error"
    ASSERTION_FAILURE = "assertion_failure"
    TIMEOUT = "timeout"
    GENERAL_ERROR = "general_error"


@dataclass
class ParsedFailure:
    """A single diagnosed failure location and description."""

    kind: FailureKind
    message: str
    file: str | None = None
    line: int | None = None
    column: int | None = None
    test_name: str | None = None
    snippet: str = ""


@dataclass
class FailureAnalysis:
    """Collection of parsed failures with formatted prompt context."""

    failures: list[ParsedFailure] = field(default_factory=list)
    raw_summary: str = ""

    @property
    def has_failures(self) -> bool:
        return len(self.failures) > 0

    def to_agent_prompt(self) -> str:
        """Render a concise, high-signal diagnostic prompt for LLM self-correction."""
        if not self.failures:
            return (
                "The test execution failed, but no specific assertion "
                "or syntax error was extracted.\n"
                f"Raw summary: {self.raw_summary}\n"
                "Please review the test output and correct any anomalies."
            )

        lines = [
            f"Detected {len(self.failures)} failure(s) during test execution:",
            "",
        ]

        for idx, f in enumerate(self.failures, 1):
            lines.append(f"[{idx}] {f.kind.upper()}: {f.message}")
            if f.file:
                loc = f.file
                if f.line is not None:
                    loc += f":{f.line}"
                if f.column is not None:
                    loc += f":{f.column}"
                lines.append(f"    Location: {loc}")
            if f.test_name:
                lines.append(f"    Test: {f.test_name}")
            if f.snippet:
                lines.append("    Snippet:")
                for snip_line in f.snippet.strip().splitlines():
                    lines.append(f"      {snip_line}")
            lines.append("")

        lines.append(
            "Instructions:\n"
            "- Inspect and modify only the necessary files in the workspace to fix these errors.\n"
            "- Do not bypass tests or weaken assertions.\n"
            "- Verify that imports, syntax, and logic align with project conventions."
        )
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Regex patterns
# ---------------------------------------------------------------------------

SYNTAX_RE = re.compile(
    r'File\s+"(?P<file>[^"]+)",\s+line\s+(?P<line>\d+)(?:,\s+column\s+(?P<col>\d+))?'
    r'(?:[^\n]*\n)(?P<snippet>[^\n]*\n\s*[\^~]+\n)?'
    r'(?P<err_type>SyntaxError|IndentationError):\s*(?P<msg>[^\n]+)'
)

IMPORT_RE = re.compile(
    r'(?:File\s+"(?P<file>[^"]+)",\s+line\s+(?P<line>\d+)[^\n]*\n)?'
    r'(?P<err_type>ModuleNotFoundError|ImportError):\s*(?P<msg>[^\n]+)'
)

PYTEST_FAILED_LINE_RE = re.compile(
    r"^FAILED\s+(?P<file>[^:\s]+)::(?P<test>[^\s]+)(?:\s+-\s+(?P<msg>.+))?$",
    re.MULTILINE,
)

UNITTEST_FAIL_RE = re.compile(
    r"^(?P<type>FAIL|ERROR):\s+(?P<test>[^\s]+)\s+\((?P<module>[^\)]+)\)",
    re.MULTILINE,
)


def parse_test_failures(stdout: str, stderr: str, exit_code: int = 1) -> FailureAnalysis:
    """Analyze test stdout/stderr and extract structured failure diagnostics."""
    combined = stdout + "\n" + stderr
    failures: list[ParsedFailure] = []

    # 1. Check for Syntax or Indentation errors
    for match in SYNTAX_RE.finditer(combined):
        err_type = match.group("err_type")
        kind = (
            FailureKind.INDENTATION_ERROR
            if "Indentation" in err_type
            else FailureKind.SYNTAX_ERROR
        )
        failures.append(
            ParsedFailure(
                kind=kind,
                message=match.group("msg").strip(),
                file=match.group("file"),
                line=int(match.group("line")),
                column=int(match.group("col")) if match.group("col") else None,
                snippet=(match.group("snippet") or "").strip(),
            )
        )

    # 2. Check for ImportError / ModuleNotFoundError
    for match in IMPORT_RE.finditer(combined):
        f = match.group("file")
        ln = int(match.group("line")) if match.group("line") else None
        failures.append(
            ParsedFailure(
                kind=FailureKind.IMPORT_ERROR,
                message=match.group("msg").strip(),
                file=f,
                line=ln,
            )
        )

    # 3. Check for pytest assertion failures
    for match in PYTEST_FAILED_LINE_RE.finditer(stdout):
        test_file = match.group("file")
        test_name = match.group("test")
        msg = (match.group("msg") or "").strip()
        if not msg:
            # Try to find corresponding E   assertion message in traceback
            msg = "Assertion or test execution failure"
        failures.append(
            ParsedFailure(
                kind=FailureKind.ASSERTION_FAILURE,
                message=msg,
                file=test_file,
                test_name=test_name,
            )
        )

    # 4. Check for unittest failures
    for match in UNITTEST_FAIL_RE.finditer(combined):
        test_name = match.group("test")
        module_name = match.group("module")
        failures.append(
            ParsedFailure(
                kind=FailureKind.ASSERTION_FAILURE,
                message=f"{match.group('type')}: {test_name}",
                test_name=f"{module_name}.{test_name}",
            )
        )

    # 5. Check for timeout
    if exit_code == -1 and "timed out" in combined.lower():
        failures.append(
            ParsedFailure(
                kind=FailureKind.TIMEOUT,
                message="Execution timed out before tests completed.",
            )
        )

    # 6. Fallback if no structured failures matched but exit code != 0
    if not failures and exit_code != 0:
        # Take last non-empty lines
        non_empty = [line.strip() for line in combined.splitlines() if line.strip()]
        snippet = "\n".join(non_empty[-8:]) if non_empty else "Non-zero exit code"
        failures.append(
            ParsedFailure(
                kind=FailureKind.GENERAL_ERROR,
                message="Test execution returned non-zero exit status.",
                snippet=snippet,
            )
        )

    raw_summary = (
        failures[0].message if failures else "Tests completed without failure diagnostics."
    )
    return FailureAnalysis(failures=failures, raw_summary=raw_summary)
