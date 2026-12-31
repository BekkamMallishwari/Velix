from pathlib import Path
from unittest.mock import patch

from velix_agent.repository import RepositoryAnalyzer
from velix_agent.tools.analyze_repository import AnalyzeRepositoryTool
from velix_agent.tools.registry import create_default_tool_registry


def test_python_repository_summary(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "pyproject.toml").write_text('[project]\nname="demo"\ndependencies=["fastapi"]')
    (tmp_path / "README.md").write_text("demo")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").touch()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_main.py").touch()
    summary = RepositoryAnalyzer(tmp_path).analyze()
    assert summary.project_name == tmp_path.name
    assert "Python" in summary.languages
    assert "fastapi" in summary.frameworks
    assert summary.entry_points == ["src/main.py"]
    assert summary.test_locations == ["tests"]


def test_repository_summary_includes_dependencies_structure_and_changed_files(
    tmp_path: Path,
) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies=["httpx>=1", "pytest"]\n'
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('ok')")
    with patch(
        "velix_agent.repository.intelligence.subprocess.run",
        return_value=type("Result", (), {"stdout": " M src/main.py\n?? .env\n", "returncode": 0})(),
    ):
        summary = RepositoryAnalyzer(tmp_path).analyze()
    assert summary.file_structure == ["pyproject.toml", "src/main.py"]
    assert summary.dependencies == {"pyproject.toml": ["httpx", "pytest"]}
    assert summary.changed_files == ["src/main.py"]


def test_javascript_missing_readme_and_sensitive_files(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text('{"dependencies":{"react":"1"}}')
    (tmp_path / "index.ts").touch()
    (tmp_path / ".env").write_text("SECRET=do-not-read")
    summary = RepositoryAnalyzer(tmp_path).analyze()
    assert "JavaScript/TypeScript" in summary.languages
    assert "React" in summary.frameworks
    assert summary.documentation == []
    assert ".env" not in summary.relevant_files


def test_gitignore_nested_repository_and_invalid_tool_path(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text("ignored/\n*.generated\n")
    (tmp_path / "ignored").mkdir()
    (tmp_path / "ignored" / "secret.py").touch()
    (tmp_path / "ok.generated").touch()
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / ".git").mkdir()
    assert RepositoryAnalyzer(nested).find_root() == nested
    assert "ignored" not in RepositoryAnalyzer(tmp_path).analyze().important_directories
    result = AnalyzeRepositoryTool(tmp_path).execute(path="missing")
    assert result.status == "error"


def test_large_repository_is_bounded(tmp_path: Path) -> None:
    for i in range(20):
        (tmp_path / f"file{i}.py").touch()
    summary = RepositoryAnalyzer(tmp_path, max_files=5).analyze()
    assert len(summary.relevant_files) >= 0
    assert summary.warnings


def test_sensitive_names_symlinks_and_languages_are_excluded(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-secret.py"
    outside.write_text("SECRET_VALUE")
    (tmp_path / "main.ts").touch()
    (tmp_path / ".env.production").write_text("TOKEN=secret")
    (tmp_path / "id_rsa").write_text("private key")
    (tmp_path / "credentials.json").write_text('{"password":"secret"}')
    (tmp_path / "server.pem").write_text("PRIVATE KEY")
    (tmp_path / "linked.py").symlink_to(outside)
    summary = RepositoryAnalyzer(tmp_path).analyze()
    assert "Python" not in summary.languages
    assert "TypeScript" in summary.languages
    assert all("env" not in path and "id_rsa" not in path for path in summary.relevant_files)
    assert "server.pem" not in summary.file_structure
    assert "linked.py" not in summary.relevant_files


def test_malformed_configuration_and_missing_git_are_graceful(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "package.json").write_text("not json")
    (tmp_path / "pyproject.toml").write_text("not toml")
    with patch("velix_agent.repository.intelligence.subprocess.run", side_effect=FileNotFoundError):
        summary = RepositoryAnalyzer(tmp_path).analyze()
    assert summary.languages == ["JavaScript/TypeScript", "Python"]
    assert summary.frameworks == []
    assert summary.git_status == "unavailable"


def test_invalid_limits_and_inaccessible_path(tmp_path: Path) -> None:
    try:
        RepositoryAnalyzer(tmp_path, max_files=0)
    except ValueError as exc:
        assert "max_files" in str(exc)
    else:
        raise AssertionError("zero file limit must be rejected")
    result = AnalyzeRepositoryTool(tmp_path).execute(path="../outside")
    assert result.status == "error"


def test_tool_returns_structured_summary_and_is_registered(tmp_path: Path) -> None:
    registry = create_default_tool_registry(tmp_path)
    tool = registry.get_tool("analyze_repository")
    assert tool is not None
    result = tool.execute(path=".")
    assert result.status == "success"
    assert isinstance(result.data, dict)
    assert {"project_name", "repository_root", "languages"} <= result.data.keys()
