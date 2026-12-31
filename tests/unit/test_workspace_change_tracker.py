from pathlib import Path

from velix_agent.workspace.change_tracker import WorkspaceChangeTracker


def tracker(root: Path, **limits: int) -> WorkspaceChangeTracker:
    return WorkspaceChangeTracker(root, **limits)


def test_tracks_created_modified_deleted_and_unchanged(tmp_path: Path) -> None:
    (tmp_path / "same").write_text("same")
    (tmp_path / "edit").write_text("old")
    (tmp_path / "gone").write_text("gone")
    t = tracker(tmp_path)
    before = t.snapshot()
    (tmp_path / "edit").write_text("new")
    (tmp_path / "gone").unlink()
    (tmp_path / "new").write_text("new")
    report = t.compare(before, t.snapshot())
    assert report.created_files == ["new"]
    assert report.modified_files == ["edit"]
    assert report.deleted_files == ["gone"]
    assert report.unchanged_files == ["same"]


def test_excludes_sensitive_and_symlink_escape(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("secret")
    outside = tmp_path.parent / "outside-secret"
    outside.write_text("secret")
    (tmp_path / "escape").symlink_to(outside)
    snapshot = tracker(tmp_path).snapshot()
    assert ".env" not in snapshot.files
    assert "escape" not in snapshot.files
    assert not snapshot.complete


def test_limits_and_unreadable_are_incomplete(tmp_path: Path) -> None:
    (tmp_path / "a").write_text("12345")
    snapshot = tracker(tmp_path, max_files=1, max_file_size=2).snapshot()
    assert not snapshot.complete
    assert snapshot.files == {}
    assert snapshot.errors


def test_preexisting_modification_is_not_agent_change(tmp_path: Path) -> None:
    path = tmp_path / "file"
    path.write_text("original")
    t = tracker(tmp_path)
    baseline = t.snapshot()
    path.write_text("user change")
    before = t.snapshot()
    path.write_text("agent change")
    report = t.compare_with_baseline(baseline, before, t.snapshot())
    assert report.modified_files == []
    assert report.preexisting_modified_files == ["file"]
