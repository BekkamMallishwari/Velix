"""Bounded, read-only analysis of a software repository."""

from __future__ import annotations

import fnmatch
import json
import subprocess
import tomllib
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path

_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
    "coverage",
    ".tox",
}
_SENSITIVE_NAMES = {
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    "id_rsa",
    "id_ed25519",
    "credentials.json",
    "secrets.json",
    "credentials",
    "secrets",
    ".npmrc",
    ".pypirc",
}
_DOC_NAMES = {"readme", "contributing", "architecture", "changelog"}
_CONFIGS = {
    "pyproject.toml": ("Python", "Python"),
    "setup.py": ("Python", "Python"),
    "requirements.txt": ("Python", "pip"),
    "package.json": ("JavaScript/TypeScript", "npm"),
    "pnpm-lock.yaml": ("JavaScript/TypeScript", "pnpm"),
    "yarn.lock": ("JavaScript/TypeScript", "Yarn"),
    "package-lock.json": ("JavaScript/TypeScript", "npm"),
    "tsconfig.json": ("TypeScript", "npm"),
    "go.mod": ("Go", "Go modules"),
    "Cargo.toml": ("Rust", "Cargo"),
    "pom.xml": ("Java", "Maven"),
    "build.gradle": ("Java", "Gradle"),
    "Gemfile": ("Ruby", "Bundler"),
    "composer.json": ("PHP", "Composer"),
}
_ENTRY_NAMES = {
    "main.py",
    "app.py",
    "manage.py",
    "index.js",
    "index.ts",
    "main.go",
    "Main.java",
    "src/main.py",
    "src/index.ts",
    "src/index.js",
}
_LANGUAGE_SUFFIXES = {
    ".py": "Python",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".rb": "Ruby",
}


@dataclass(frozen=True)
class RepositorySummary:
    project_name: str
    repository_root: str
    is_git_repository: bool
    languages: list[str] = field(default_factory=list)
    frameworks: list[str] = field(default_factory=list)
    package_manager: str | None = None
    important_directories: list[str] = field(default_factory=list)
    entry_points: list[str] = field(default_factory=list)
    test_locations: list[str] = field(default_factory=list)
    configuration_files: list[str] = field(default_factory=list)
    git_status: str | None = None
    documentation: list[str] = field(default_factory=list)
    relevant_files: list[str] = field(default_factory=list)
    file_structure: list[str] = field(default_factory=list)
    dependencies: dict[str, list[str]] = field(default_factory=dict)
    changed_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class RepositoryAnalyzer:
    """Analyze only a supplied directory and its repository boundary."""

    def __init__(self, path: Path | str, max_files: int = 10000) -> None:
        candidate = Path(path).expanduser().resolve()
        if not candidate.is_dir():
            raise ValueError(f"Invalid repository path: {path}")
        if max_files <= 0:
            raise ValueError("max_files must be positive")
        self.path = candidate
        self.max_files = max_files

    def find_root(self) -> Path:
        current = self.path
        for directory in (current, *current.parents):
            if (directory / ".git").exists():
                return directory
        return self.path

    def analyze(self) -> RepositorySummary:
        root = self.find_root()
        ignored = self._ignored_patterns(root)
        files: list[Path] = []
        warnings: list[str] = []
        for directory, dirs, names in self._walk(root):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and d not in {".git"}]
            current_directory = Path(directory)
            dirs[:] = [
                d
                for d in dirs
                if not self._matches_ignore(
                    (current_directory / d).relative_to(root).as_posix(), ignored
                )
            ]
            dirs[:] = [d for d in dirs if not (current_directory / d).is_symlink()]
            for name in names:
                if self._is_sensitive_name(name):
                    continue
                if (current_directory / name).is_symlink():
                    continue
                if self._matches_ignore(
                    (current_directory / name).relative_to(root).as_posix(), ignored
                ):
                    continue
                files.append(current_directory / name)
                if len(files) >= self.max_files:
                    warnings.append(f"Analysis limited to {self.max_files} files.")
                    break
            if len(files) >= self.max_files:
                break
        rel = [p.relative_to(root).as_posix() for p in files]
        config = sorted({p for p in rel if Path(p).name in _CONFIGS})
        languages = sorted(
            {_CONFIGS[Path(p).name][0] for p in config}
            | {
                _LANGUAGE_SUFFIXES[Path(p).suffix]
                for p in rel
                if Path(p).suffix in _LANGUAGE_SUFFIXES
            }
        )
        managers = [_CONFIGS[Path(p).name][1] for p in config if Path(p).name in _CONFIGS]
        frameworks = self._frameworks(root, config)
        dependencies = self._dependencies(root, config)
        changed_files = self._changed_files(root)
        directories = sorted(
            {p.split("/", 1)[0] for p in rel if "/" in p and Path(p).parent != Path(".")}
        )
        tests = sorted(
            {
                p.split("/", 1)[0]
                for p in rel
                if Path(p).parts[0].lower() in {"test", "tests", "spec"} or "/test" in p.lower()
            }
        )
        entries = sorted(p for p in rel if p in _ENTRY_NAMES or Path(p).name in _ENTRY_NAMES)
        docs = sorted(p for p in rel if Path(p).stem.lower() in _DOC_NAMES)
        return RepositorySummary(
            project_name=root.name,
            repository_root=str(root),
            is_git_repository=(root / ".git").exists(),
            languages=languages,
            frameworks=frameworks,
            package_manager=managers[0] if managers else None,
            important_directories=directories,
            entry_points=entries,
            test_locations=tests,
            configuration_files=config,
            git_status=self._git_status(root),
            documentation=docs,
            relevant_files=sorted(set(config + entries + tests + docs)),
            file_structure=sorted(rel),
            dependencies=dependencies,
            changed_files=changed_files,
            warnings=warnings,
        )

    @staticmethod
    def _is_sensitive_name(name: str) -> bool:
        lowered = name.lower()
        return (
            name in _SENSITIVE_NAMES
            or lowered.startswith(".env")
            or lowered.endswith((".pem", ".key", ".p12", ".pfx"))
            or "secret" in lowered
            or "credential" in lowered
        )

    @staticmethod
    def _walk(root: Path) -> Iterator[tuple[str, list[str], list[str]]]:
        import os

        return os.walk(root, topdown=True, followlinks=False)

    @staticmethod
    def _ignored_patterns(root: Path) -> list[str]:
        try:
            return [
                line.strip()
                for line in (root / ".gitignore").read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
        except OSError:
            return []

    @staticmethod
    def _matches_ignore(relative: str, patterns: list[str]) -> bool:
        for pattern in patterns:
            negated = pattern.startswith("!")
            value = pattern[1:] if negated else pattern
            value = value.rstrip("/")
            matched = fnmatch.fnmatch(relative, value) or fnmatch.fnmatch(
                Path(relative).name, value
            )
            if matched and not negated:
                return True
        return False

    @staticmethod
    def _frameworks(root: Path, configs: list[str]) -> list[str]:
        frameworks: set[str] = set()
        if "pyproject.toml" in {Path(p).name for p in configs}:
            try:
                config_path = root / "pyproject.toml"
                if config_path.is_symlink():
                    return sorted(frameworks)
                text = config_path.read_text(encoding="utf-8", errors="ignore").lower()
                for name in ("django", "flask", "fastapi", "pytest"):
                    if name in text:
                        frameworks.add(name)
            except OSError:
                pass
        if "package.json" in {Path(p).name for p in configs}:
            try:
                package_path = root / "package.json"
                if package_path.is_symlink():
                    return sorted(frameworks)
                data = json.loads(package_path.read_text(encoding="utf-8"))
                deps = {**data.get("dependencies", {}), **data.get("devDependencies", {})}
                for name, label in (
                    ("react", "React"),
                    ("next", "Next.js"),
                    ("vue", "Vue"),
                    ("express", "Express"),
                    ("angular", "Angular"),
                ):
                    if name in deps:
                        frameworks.add(label)
            except (OSError, json.JSONDecodeError):
                pass
        return sorted(frameworks)

    @staticmethod
    def _dependencies(root: Path, configs: list[str]) -> dict[str, list[str]]:
        """Return dependency names only; never expose versions or values."""
        dependencies: dict[str, list[str]] = {}
        config_names = {Path(path).name for path in configs}
        if "package.json" in config_names:
            try:
                data = json.loads((root / "package.json").read_text(encoding="utf-8"))
                names: set[str] = set()
                for key in ("dependencies", "devDependencies", "peerDependencies"):
                    values = data.get(key, {})
                    if isinstance(values, dict):
                        names.update(str(name) for name in values)
                dependencies["package.json"] = sorted(names)
            except (OSError, json.JSONDecodeError):
                pass
        if "pyproject.toml" in config_names:
            try:
                data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
                project = data.get("project", {})
                values = project.get("dependencies", []) if isinstance(project, dict) else []
                if isinstance(values, list):
                    dependencies["pyproject.toml"] = sorted(
                        str(value).split("[", 1)[0].split(">", 1)[0]
                        .split("<", 1)[0].split("=", 1)[0].strip()
                        for value in values
                        if isinstance(value, str)
                    )
            except (OSError, tomllib.TOMLDecodeError):
                pass
        if "requirements.txt" in config_names:
            try:
                values = []
                for line in (root / "requirements.txt").read_text(encoding="utf-8").splitlines():
                    line = line.split("#", 1)[0].strip()
                    if line and not line.startswith(("-", "git+", "http:" , "https:")):
                        values.append(line.split("[", 1)[0].split(">", 1)[0]
                                      .split("<", 1)[0].split("=", 1)[0].strip())
                dependencies["requirements.txt"] = sorted(set(values))
            except OSError:
                pass
        return dependencies

    @staticmethod
    def _git_status(root: Path) -> str | None:
        if not (root / ".git").exists():
            return None
        try:
            result = subprocess.run(
                ["git", "-C", str(root), "status", "--short"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return "clean" if not result.stdout.strip() else "modified"
        except (OSError, subprocess.SubprocessError):
            return "unavailable"

    @staticmethod
    def _changed_files(root: Path) -> list[str]:
        if not (root / ".git").exists():
            return []
        try:
            result = subprocess.run(
                ["git", "-C", str(root), "status", "--short", "--porcelain=v1"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            changed = []
            for line in result.stdout.splitlines():
                if len(line) < 4:
                    continue
                path = line[3:].strip().split(" -> ", 1)[-1]
                if not RepositoryAnalyzer._is_sensitive_name(Path(path).name):
                    changed.append(path)
            return sorted(set(changed))
        except (OSError, subprocess.SubprocessError):
            return []

    def as_dict(self) -> dict[str, object]:
        return asdict(self.analyze())
