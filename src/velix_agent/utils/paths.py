"""Cross-platform path utilities for VelixAgent.

Uses platformdirs for OS-appropriate application directories and pathlib
for safe, portable path construction. Never hardcodes user-specific paths.
"""

import logging
from pathlib import Path

import platformdirs

logger = logging.getLogger("velix_agent.utils.paths")

APP_NAME = "velix-agent"
APP_AUTHOR = "VelixAgent"


def get_config_dir() -> Path:
    """Return the platform-specific configuration directory.

    - macOS:   ~/Library/Application Support/velix-agent
    - Linux:   ~/.config/velix-agent
    - Windows: C:\\Users\\<user>\\AppData\\Local\\velix-agent
    """
    return Path(platformdirs.user_config_dir(APP_NAME, APP_AUTHOR))


def get_data_dir() -> Path:
    """Return the platform-specific data directory.

    - macOS:   ~/Library/Application Support/velix-agent
    - Linux:   ~/.local/share/velix-agent
    - Windows: C:\\Users\\<user>\\AppData\\Local\\velix-agent
    """
    return Path(platformdirs.user_data_dir(APP_NAME, APP_AUTHOR))


def get_history_dir() -> Path:
    """Return the directory where command history is stored."""
    return get_data_dir() / "history"


def get_default_history_file() -> Path:
    """Return the default path for the REPL history file."""
    return get_history_dir() / "repl_history"


def ensure_parent_exists(path: Path) -> Path:
    """Create parent directories for *path* if they do not exist.

    Returns the original path for convenient chaining.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def expand_path(path: Path | str) -> Path:
    """Expand ``~`` and resolve the given path."""
    return Path(path).expanduser().resolve()


def resolve_safe_path(
    workspace_root: Path | str, target_path: Path | str, is_write: bool = False
) -> Path:
    """Resolve and validate a path against the workspace boundary and security rules.

    Raises PermissionError if the path violates security boundaries.
    """
    try:
        workspace = Path(workspace_root).resolve()
    except (OSError, RuntimeError) as e:
        raise PermissionError(
            f"Access denied: cannot resolve workspace root '{workspace_root}': {e}"
        ) from e
    raw = str(target_path)

    # 0. Null-byte injection check
    if "\x00" in raw:
        raise PermissionError(
            "Access denied: path contains null bytes."
        )

    path = Path(target_path)

    if not path.is_absolute():
        path = workspace / path

    try:
        resolved_path = path.resolve()
    except (OSError, RuntimeError) as e:
        raise PermissionError(
            f"Access denied: cannot resolve target path '{target_path}': {e}"
        ) from e

    # 1. Workspace boundary check
    if not resolved_path.is_relative_to(workspace):
        raise PermissionError(
            f"Access denied: {target_path} is outside "
            "the allowed workspace."
        )

    # 2. .git protection
    if ".git" in resolved_path.parts:
        raise PermissionError(
            "Access denied: Cannot access protected .git paths."
        )

    # 3. Sensitive directories protection
    _SENSITIVE_DIRS = (
        ".ssh",
        ".aws",
        ".kube",
        ".gnupg",
        ".gpg",
        ".azure",
        ".docker",
        ".password-store",
        ".config",
    )
    sensitive_paths: list[Path] = []

    home = Path.home()
    for s in _SENSITIVE_DIRS:
        sensitive_paths.append(home / s)

    sensitive_paths.extend([
        Path("/etc/passwd"),
        Path("/private/etc/passwd"),
        Path("/private/etc/master.passwd"),
    ])

    for sensitive in sensitive_paths:
        try:
            resolved_sensitive = sensitive.resolve()
            if (
                resolved_path == resolved_sensitive
                or resolved_path.is_relative_to(resolved_sensitive)
            ):
                raise PermissionError(
                    "Access denied: Path intersects with "
                    f"sensitive location {sensitive}"
                )
        except PermissionError:
            raise
        except Exception:
            logger.debug(
                "Could not resolve sensitive path %s, skipping",
                sensitive,
            )

    return resolved_path
