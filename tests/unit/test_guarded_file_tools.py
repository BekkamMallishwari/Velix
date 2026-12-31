from pathlib import Path

from velix_agent.tools.edit_file import EditFileTool
from velix_agent.tools.guarded_io import content_hash
from velix_agent.tools.read_file import ReadFileTool
from velix_agent.tools.write_file import WriteFileTool


def test_guarded_read_and_edit_reject_stale_hash(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"
    path.write_text("old")
    read = ReadFileTool(tmp_path).execute(file_path="a.txt")
    version = read.data["content_hash"]
    path.write_text("user")
    result = EditFileTool(tmp_path).execute(
        file_path="a.txt", old_text="user", new_text="agent", expected_hash=version
    )
    assert result.status == "error"
    assert "stale" in (result.error or "")
    assert path.read_text() == "user"


def test_guarded_write_create_and_overwrite(tmp_path: Path) -> None:
    tool = WriteFileTool(tmp_path)
    assert tool.execute(file_path="new.txt", content="one", expected_hash=None).status == "success"
    version = content_hash(b"one")
    assert (
        tool.execute(file_path="new.txt", content="two", expected_hash=version).status
        == "success"
    )
    assert (tmp_path / "new.txt").read_text() == "two"


def test_symlink_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_text("safe")
    (tmp_path / "link").symlink_to(target)
    result = WriteFileTool(tmp_path).execute(file_path="link", content="bad", expected_hash="x")
    assert result.status == "error"
    assert target.read_text() == "safe"
