"""Tool exposing bounded repository analysis to the agent."""

from pathlib import Path
from typing import Any

from velix_agent.repository.intelligence import RepositoryAnalyzer
from velix_agent.tools.base import Tool, ToolResult
from velix_agent.utils.paths import resolve_safe_path


class AnalyzeRepositoryTool(Tool):
    def __init__(self, workspace_root: Path | str) -> None:
        self.workspace_root = Path(workspace_root).resolve()

    @property
    def name(self) -> str:
        return "analyze_repository"

    @property
    def description(self) -> str:
        return (
            "Summarizes repository structure, technologies, entry points, tests, "
            "and documentation without reading secrets."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Optional directory within the workspace.",
                }
            },
            "required": [],
        }

    def execute(self, **kwargs: Any) -> ToolResult:
        path = kwargs.get("path", ".")
        if not isinstance(path, str):
            return ToolResult(status="error", error="Argument 'path' must be a string.")
        try:
            target = resolve_safe_path(self.workspace_root, path)
            return ToolResult(status="success", data=RepositoryAnalyzer(target).as_dict())
        except (ValueError, OSError) as exc:
            return ToolResult(status="error", error=str(exc))
