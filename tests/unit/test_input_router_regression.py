from pathlib import Path

import pytest

from velix_agent.core.input_router import InputRouter
from velix_agent.core.message import DocumentPart, ErrorPart, TextPart


def test_trailing_punctuation_and_relative_path(tmp_path: Path):
    # Setup test file
    pdf = tmp_path / "TC_Request_Letter.pdf"
    pdf.write_bytes(b"dummy")

    # test bare filename
    parts1 = InputRouter.parse("Explain the contents of TC_Request_Letter.pdf", cwd=tmp_path)
    assert len(parts1) == 2
    assert isinstance(parts1[1], DocumentPart)
    assert parts1[1].mime_type == "application/pdf"

    # test relative path with punctuation
    parts2 = InputRouter.parse("What is written in ./TC_Request_Letter.pdf?", cwd=tmp_path)
    assert len(parts2) == 2
    assert isinstance(parts2[1], DocumentPart)
    assert parts2[1].mime_type == "application/pdf"


def test_missing_relative_with_punctuation(tmp_path: Path):
    parts = InputRouter.parse("What is written in ./nonexistent.pdf?", cwd=tmp_path)
    assert len(parts) == 2
    assert isinstance(parts[1], ErrorPart)
    # The punctuation shouldn't be in the error message as it's stripped
    assert "I couldn't find ./nonexistent.pdf in the current directory." in parts[1].error


def test_quoted_path_with_spaces_and_cwd(tmp_path: Path):
    pdf = tmp_path / "TC Request Letter.pdf"
    pdf.write_bytes(b"dummy")
    parts = InputRouter.parse('Explain "TC Request Letter.pdf"!', cwd=tmp_path)
    assert (
        len(parts) == 3
    )  # 'Explain', 'DocumentPart', '!' -> Wait, '!' is outside quotes, so it's TextPart('!')

    # Wait, '!' is text after. We just verify DocumentPart exists.
    assert any(isinstance(p, DocumentPart) for p in parts)


def test_windows_path_quoted_backslashes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Quoted Windows paths with backslashes must be parsed and routed."""
    from unittest.mock import MagicMock

    monkeypatch.setattr("pathlib.Path.exists", lambda self: True)
    monkeypatch.setattr("pathlib.Path.is_file", lambda self: True)
    monkeypatch.setattr(
        "pathlib.Path.stat",
        lambda self: MagicMock(st_size=100),
    )
    monkeypatch.setattr("pathlib.Path.read_bytes", lambda self: b"%PDF-1.4 mock")

    parts = InputRouter.parse(r'Explain "C:\reports\quarterly_report.pdf" please')
    assert len(parts) == 3
    assert isinstance(parts[0], TextPart) and parts[0].text == "Explain"
    assert isinstance(parts[1], DocumentPart)
    assert parts[1].mime_type == "application/pdf"
    assert isinstance(parts[2], TextPart) and parts[2].text == "please"


def test_windows_path_quoted_forward_slashes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Quoted Windows paths with forward slashes must be parsed and routed."""
    from unittest.mock import MagicMock

    monkeypatch.setattr("pathlib.Path.exists", lambda self: True)
    monkeypatch.setattr("pathlib.Path.is_file", lambda self: True)
    monkeypatch.setattr(
        "pathlib.Path.stat",
        lambda self: MagicMock(st_size=100),
    )
    monkeypatch.setattr("pathlib.Path.read_bytes", lambda self: b"%PDF-1.4 mock")

    parts = InputRouter.parse('Read "C:/data/analysis.pdf" now')
    assert len(parts) == 3
    assert isinstance(parts[0], TextPart) and parts[0].text == "Read"
    assert isinstance(parts[1], DocumentPart)
    assert parts[1].mime_type == "application/pdf"
    assert isinstance(parts[2], TextPart) and parts[2].text == "now"


def test_windows_path_quoted_with_spaces(monkeypatch: pytest.MonkeyPatch) -> None:
    """Quoted Windows paths containing spaces must be parsed as a single file part."""
    from unittest.mock import MagicMock

    monkeypatch.setattr("pathlib.Path.exists", lambda self: True)
    monkeypatch.setattr("pathlib.Path.is_file", lambda self: True)
    monkeypatch.setattr(
        "pathlib.Path.stat",
        lambda self: MagicMock(st_size=50),
    )
    monkeypatch.setattr("pathlib.Path.read_bytes", lambda self: b"hello world")

    parts = InputRouter.parse(r'View "D:\my projects\client data.txt" carefully')
    assert len(parts) == 3
    assert isinstance(parts[0], TextPart) and parts[0].text == "View"
    assert isinstance(parts[1], DocumentPart)
    assert parts[1].mime_type == "text/plain"
    assert isinstance(parts[2], TextPart) and parts[2].text == "carefully"


def test_windows_path_unquoted_backslashes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unquoted Windows paths with backslashes must be parsed and routed."""
    from unittest.mock import MagicMock

    monkeypatch.setattr("pathlib.Path.exists", lambda self: True)
    monkeypatch.setattr("pathlib.Path.is_file", lambda self: True)
    monkeypatch.setattr(
        "pathlib.Path.stat",
        lambda self: MagicMock(st_size=100),
    )
    monkeypatch.setattr("pathlib.Path.read_bytes", lambda self: b"%PDF-1.4 mock")

    parts = InputRouter.parse(r"Check C:\reports\summary.pdf now")
    assert len(parts) == 3
    assert isinstance(parts[0], TextPart) and parts[0].text == "Check"
    assert isinstance(parts[1], DocumentPart)
    assert parts[1].mime_type == "application/pdf"
    assert isinstance(parts[2], TextPart) and parts[2].text == "now"


def test_windows_path_unquoted_forward_slashes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unquoted Windows paths with forward slashes must be parsed and routed."""
    from unittest.mock import MagicMock

    monkeypatch.setattr("pathlib.Path.exists", lambda self: True)
    monkeypatch.setattr("pathlib.Path.is_file", lambda self: True)
    monkeypatch.setattr(
        "pathlib.Path.stat",
        lambda self: MagicMock(st_size=100),
    )
    monkeypatch.setattr("pathlib.Path.read_bytes", lambda self: b"print('ok')")

    parts = InputRouter.parse("Inspect C:/workspace/script.py now")
    assert len(parts) == 3
    assert isinstance(parts[0], TextPart) and parts[0].text == "Inspect"
    assert isinstance(parts[1], DocumentPart)
    assert parts[1].mime_type == "text/x-python"
    assert isinstance(parts[2], TextPart) and parts[2].text == "now"


def test_windows_path_missing_file_error() -> None:
    """Missing Windows paths must produce an ErrorPart without crashing."""
    parts = InputRouter.parse(r'Open "C:\nonexistent\missing_doc.pdf" please')
    assert len(parts) == 3
    assert isinstance(parts[0], TextPart) and parts[0].text == "Open"
    assert isinstance(parts[1], ErrorPart)
    assert "missing_doc.pdf in the current directory." in parts[1].error
    assert isinstance(parts[2], TextPart) and parts[2].text == "please"
