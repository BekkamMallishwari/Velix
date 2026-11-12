"""Unit tests for test failure parsing and diagnostic generation."""

from velix_agent.analysis.test_failure_parser import FailureKind, parse_test_failures


def test_parse_syntax_error() -> None:
    stderr = (
        '  File "src/math.py", line 14\n'
        '    def calculate(x\n'
        '                   ^\n'
        'SyntaxError: was never closed\n'
    )
    analysis = parse_test_failures(stdout="", stderr=stderr, exit_code=1)
    assert analysis.has_failures is True
    assert len(analysis.failures) == 1

    f = analysis.failures[0]
    assert f.kind == FailureKind.SYNTAX_ERROR
    assert f.file == "src/math.py"
    assert f.line == 14
    assert "was never closed" in f.message

    prompt = analysis.to_agent_prompt()
    assert "SYNTAX_ERROR" in prompt
    assert "src/math.py:14" in prompt


def test_parse_indentation_error() -> None:
    stderr = (
        '  File "src/service.py", line 42\n'
        '    return True\n'
        '    ^\n'
        'IndentationError: unexpected indent\n'
    )
    analysis = parse_test_failures(stdout="", stderr=stderr, exit_code=1)
    assert analysis.has_failures is True
    assert analysis.failures[0].kind == FailureKind.INDENTATION_ERROR
    assert analysis.failures[0].file == "src/service.py"
    assert analysis.failures[0].line == 42


def test_parse_import_error() -> None:
    stderr = (
        'Traceback (most recent call last):\n'
        '  File "tests/test_api.py", line 3, in <module>\n'
        '    import missing_pkg\n'
        "ModuleNotFoundError: No module named 'missing_pkg'\n"
    )
    analysis = parse_test_failures(stdout="", stderr=stderr, exit_code=1)
    assert analysis.has_failures is True
    assert analysis.failures[0].kind == FailureKind.IMPORT_ERROR
    assert "missing_pkg" in analysis.failures[0].message


def test_parse_pytest_failures() -> None:
    stdout = (
        "============================= test session starts ==============================\n"
        "collected 2 items\n\n"
        "tests/test_core.py .F\n\n"
        "=================================== FAILURES ===================================\n"
        "__________________________________ test_calc ___________________________________\n"
        "tests/test_core.py:12: in test_calc\n"
        "    assert add(2, 2) == 5\n"
        "E   assert 4 == 5\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_core.py::test_calc - assert 4 == 5\n"
        "========================= 1 failed, 1 passed in 0.12s ==========================\n"
    )
    analysis = parse_test_failures(stdout=stdout, stderr="", exit_code=1)
    assert analysis.has_failures is True
    assert len(analysis.failures) == 1

    f = analysis.failures[0]
    assert f.kind == FailureKind.ASSERTION_FAILURE
    assert f.file == "tests/test_core.py"
    assert f.test_name == "test_calc"
    assert "assert 4 == 5" in f.message

    prompt = analysis.to_agent_prompt()
    assert "test_calc" in prompt
    assert "assert 4 == 5" in prompt


def test_parse_unittest_failures() -> None:
    stderr = (
        "======================================================================\n"
        "FAIL: test_divide (tests.test_math.TestMath.test_divide)\n"
        "----------------------------------------------------------------------\n"
        "Traceback (most recent call last):\n"
        '  File "/path/test_math.py", line 10, in test_divide\n'
        "    self.assertEqual(divide(4, 2), 3)\n"
        "AssertionError: 2 != 3\n"
        "----------------------------------------------------------------------\n"
        "Ran 1 test in 0.001s\n\n"
        "FAILED (failures=1)\n"
    )
    analysis = parse_test_failures(stdout="", stderr=stderr, exit_code=1)
    assert analysis.has_failures is True
    f = analysis.failures[0]
    assert f.kind == FailureKind.ASSERTION_FAILURE
    assert f.test_name is not None
    assert "test_divide" in f.test_name


def test_parse_timeout() -> None:
    stderr = "Process timed out after 30 seconds"
    analysis = parse_test_failures(stdout="", stderr=stderr, exit_code=-1)
    assert analysis.has_failures is True
    assert analysis.failures[0].kind == FailureKind.TIMEOUT


def test_parse_fallback_general_error() -> None:
    stdout = "Build failed with generic exit code\nUnknown error on line 5"
    analysis = parse_test_failures(stdout=stdout, stderr="", exit_code=2)
    assert analysis.has_failures is True
    assert analysis.failures[0].kind == FailureKind.GENERAL_ERROR
    assert "Unknown error" in analysis.failures[0].snippet


def test_to_agent_prompt_empty_when_no_failures() -> None:
    analysis = parse_test_failures(stdout="ok", stderr="", exit_code=0)
    assert analysis.has_failures is False
    prompt = analysis.to_agent_prompt()
    assert "The test execution failed" in prompt
