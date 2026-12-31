"""Tool for creating or overwriting file contents safely."""

from pathlib import Path
from typing import Any

from velix_agent.tools.base import Tool, ToolResult
from velix_agent.tools.guarded_io import guarded_replace

# 10 MB write limit to prevent disk exhaustion
MAX_WRITE_SIZE = 10 * 1024 * 1024


class WriteFileTool(Tool):
    """Tool for writing files securely within the allowed workspace."""

    def __init__(self, workspace_root: Path | str) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        if not self.workspace_root.is_dir():
            raise ValueError(f"Invalid workspace root: {self.workspace_root}")

    @property
    def name(self) -> str:
        return "write_file"

    @property
    def description(self) -> str:
        return (
            "Creates a new file or overwrites an existing file "
            "with the provided content within the allowed workspace."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": (
                        "Relative or absolute path to the file to write within the workspace."
                    ),
                },
                "content": {
                    "type": "string",
                    "description": "The full text content to write to the file.",
                },
                "expected_hash": {"type": "string", "description": "Optional SHA-256 version."},
            },
            "required": ["file_path", "content"],
        }

    def execute(self, **kwargs: Any) -> ToolResult:
        file_path_str = kwargs.get("file_path")
        content = kwargs.get("content")
        expected_hash = kwargs.get("expected_hash")

        if not file_path_str:
            return ToolResult(status="error", error="Missing required argument: 'file_path'")
        if content is None:
            return ToolResult(status="error", error="Missing required argument: 'content'")
        if not isinstance(content, str):
            return ToolResult(status="error", error="Argument 'content' must be a string.")
        if not isinstance(file_path_str, str):
            return ToolResult(status="error", error="Argument 'file_path' must be a string.")

        if len(content.encode("utf-8")) > MAX_WRITE_SIZE:
            return ToolResult(
                status="error",
                error=(
                    f"Content exceeds maximum write size of "
                    f"{MAX_WRITE_SIZE} bytes."
                ),
            )

        try:
            from velix_agent.utils.paths import resolve_safe_path

            lexical_path = (
                self.workspace_root / file_path_str
                if not Path(file_path_str).is_absolute()
                else Path(file_path_str)
            )
            if lexical_path.is_symlink():
                return ToolResult(
                    status="error", error="Unsafe path: symbolic links are not writable."
                )
            target_path = resolve_safe_path(self.workspace_root, file_path_str, is_write=True)

            if target_path.exists() and target_path.is_dir():
                return ToolResult(
                    status="error", error=f"Path is a directory, not a file: {file_path_str}"
                )

            # Create parent directories if they don't exist
            target_path.parent.mkdir(parents=True, exist_ok=True)

            if expected_hash is None and target_path.exists():
                # Existing callers retain overwrite compatibility; guarded callers do not.
                guarded_replace(target_path, content.encode("utf-8"), None)
            else:
                guarded_replace(target_path, content.encode("utf-8"), expected_hash)
            return ToolResult(
                status="success",
                data={"message": f"Successfully wrote to {file_path_str}", "size": len(content)},
            )

        except PermissionError as e:
            msg = str(e)
            if "Access denied" in msg:
                return ToolResult(status="error", error=msg)
            return ToolResult(
                status="error", error=f"Permission denied writing file: {file_path_str}"
            )
        except RuntimeError as e:
            return ToolResult(status="error", error=str(e))
        except Exception as e:
            return ToolResult(status="error", error=f"Unexpected error writing file: {e!s}")
