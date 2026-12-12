"""Slash-command dispatch for the interactive REPL.

Each command is a plain function that receives the Runtime and returns
a boolean indicating whether the REPL should continue (True) or exit
(False).
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from velix_agent import __version__
from velix_agent.cli.console import print_error, print_info, print_warning

if TYPE_CHECKING:
    from velix_agent.core.runtime import Runtime


def handle_help(runtime: Runtime) -> bool:
    """Display available REPL commands."""
    help_text = (
        "[bold]Available commands:[/bold]\n"
        "\n"
        "  [cyan]/help[/cyan]       Show this help message\n"
        "  [cyan]/clear[/cyan]      Clear the screen and conversation context\n"
        "  [cyan]/status[/cyan]     Show agent status and session info\n"
        "  [cyan]/config[/cyan]     Show current configuration\n"
        "  [cyan]/workspace[/cyan]  Show workspace summary\n"
        "  [cyan]/diff[/cyan]       Show differences between shadow and original workspace\n"
        "  [cyan]/test[/cyan]       Run tests in workspace or active shadow copy\n"
        "  [cyan]/auto[/cyan]       Run autonomous coding and self-correction pipeline\n"
        "  [cyan]/apply[/cyan]      Apply verified changes to the original repository\n"
        "  [cyan]/discard[/cyan]    Discard the shadow workspace and abandon changes\n"
        "  [cyan]/version[/cyan]    Show VelixAgent version\n"
        "  [cyan]/exit[/cyan]       Exit VelixAgent\n"
        "  [cyan]/quit[/cyan]       Exit VelixAgent\n"
        "\n"
        "  Any other text is treated as a coding task."
    )
    runtime.console.print(help_text)
    return True


def handle_run(runtime: Runtime, command_str: str) -> bool:
    """Execute a shell command inside the sandbox."""
    import shlex

    from velix_agent.sandbox.manager import SandboxManager
    from velix_agent.sandbox.result import SandboxError

    parts = shlex.split(command_str)
    if not parts:
        print_warning(runtime.console, "Usage: /run <command>")
        return True

    try:
        manager = SandboxManager()
        active_root = runtime.workspace_context.require_active()
        result = manager.execute(parts, workspace_root=active_root)

        runtime.console.print(
            f"[bold cyan]Command exited with code: {result.exit_code}[/bold cyan]"
        )
        if result.stdout:
            runtime.console.print("[dim]STDOUT:[/dim]")
            runtime.console.print(result.stdout)
        if result.stderr:
            runtime.console.print("[dim red]STDERR:[/dim red]")
            runtime.console.print(result.stderr)

    except (SandboxError, ValueError) as e:
        runtime.console.print(f"[bold red]Sandbox Error:[/bold red] {e}")

    return True


def handle_clear(runtime: Runtime) -> bool:
    """Clear the terminal screen and conversation context."""
    runtime.console.clear()
    runtime.session.clear_conversation()
    print_info(runtime.console, "Conversation context cleared.")
    return True


def handle_status(runtime: Runtime) -> bool:
    """Show agent status and session info."""
    provider = runtime.config.default_provider

    configured = []
    if getattr(runtime.config, "gemini_api_key", None):
        configured.append("Gemini")
    if getattr(runtime.config, "openai_api_key", None):
        configured.append("OpenAI")
    if getattr(runtime.config, "anthropic_api_key", None):
        configured.append("Anthropic")

    # Local provider is always available if configured
    if runtime.config.local_provider:
        configured.append("Local")

    if not configured:
        configured.append("None")

    import time
    from datetime import datetime

    status_text = (
        "[bold]VelixAgent Status[/bold]\n\n"
        f"Phase: 4 — Multimodal Input\n"
        f"Session: {runtime.session.session_id}\n\n"
    )

    fallback_chain = [provider.capitalize()]
    provider_chain = runtime.config.provider_chain
    if provider_chain:
        fallback_chain.extend(
            [fb.capitalize() for fb in provider_chain if fb.lower() != provider.lower()]
        )

    status_text += "Provider Chain:\n"
    for i, p_name in enumerate(fallback_chain, 1):
        status_text += f"{i}. {p_name} — available\n"

    status_text += "\nCooldowns:\n"

    from typing import Any

    active_provider: Any | None = getattr(runtime.agent, "_provider", None)
    cooldowns_dict = getattr(active_provider, "cooldowns", {}) if active_provider else {}

    current_time = time.time()
    for p_name in fallback_chain:
        p_lower = p_name.lower()
        expire_time = cooldowns_dict.get(p_lower, 0)
        if current_time < expire_time:
            expire_dt = datetime.fromtimestamp(expire_time)
            status_text += f"{p_name} — cooldown until {expire_dt.strftime('%H:%M:%S')}\n"
        else:
            if p_lower == "local" and active_provider:
                # Find LocalProvider instance
                local_prov = None
                if active_provider.primary_name == "local":
                    local_prov = active_provider.primary
                else:
                    for fb_name, fb_prov in active_provider.fallbacks:
                        if fb_name == "local":
                            local_prov = fb_prov
                            break
                if local_prov and hasattr(local_prov, "check_availability"):
                    is_avail, reason = local_prov.check_availability()
                    if not is_avail:
                        status_text += f"{p_name} — unavailable ({reason})\n"
                    else:
                        status_text += f"{p_name} — available\n"
                else:
                    status_text += f"{p_name} — available\n"
            else:
                status_text += f"{p_name} — available\n"

    runtime.console.print(status_text)
    return True


def handle_config(runtime: Runtime) -> bool:
    """Display the currently resolved configuration."""
    config = runtime.config
    runtime.console.print("\n[bold]Current Configuration:[/bold]\n")
    for field_name, value in config.model_dump().items():
        runtime.console.print(f"  [cyan]{field_name}[/cyan] = {value}")
    runtime.console.print()
    return True


def handle_version(runtime: Runtime) -> bool:
    """Display the application version."""
    print_info(runtime.console, f"VelixAgent v{__version__}")
    return True


def handle_exit(runtime: Runtime) -> bool:
    """Exit the REPL cleanly."""
    print_info(runtime.console, "Goodbye!")
    return False


def handle_workspace(runtime: Runtime) -> bool:
    """Display workspace state summary.

    Shows the workspace root, file counts, directory counts,
    and total size.  Read-only inspection — does not bypass
    sandbox permissions.
    """
    try:
        ws_path = runtime.workspace_context.require_active()
    except ValueError as exc:
        print_warning(runtime.console, f"Workspace unavailable: {exc}")
        return True

    if not ws_path.is_dir():
        print_warning(
            runtime.console,
            f"Workspace root is not a directory: {ws_path}",
        )
        return True

    file_count = 0
    dir_count = 0
    total_bytes = 0
    _SKIP = {
        ".git", ".venv", "venv", "env", "node_modules",
        "__pycache__", ".pytest_cache", ".mypy_cache",
        ".ruff_cache", "dist", "build",
    }

    try:
        for dirpath, dirnames, filenames in os.walk(ws_path):
            # Prune skipped directories in-place
            dirnames[:] = [
                d for d in dirnames if d not in _SKIP
            ]
            dir_count += len(dirnames)
            for fname in filenames:
                fpath = Path(dirpath) / fname
                with contextlib.suppress(OSError):
                    total_bytes += fpath.stat().st_size
                file_count += 1
    except OSError as exc:
        print_warning(
            runtime.console,
            f"Error walking workspace: {exc}",
        )
        return True

    def _fmt_size(n: int) -> str:
        if n < 1024:
            return f"{n} B"
        if n < 1024 * 1024:
            return f"{n / 1024:.1f} KB"
        return f"{n / (1024 * 1024):.1f} MB"

    ws_text = (
        "[bold]Workspace Summary[/bold]\n\n"
        f"  Root:        {ws_path}\n"
        f"  Files:       {file_count}\n"
        f"  Directories: {dir_count}\n"
        f"  Total size:  {_fmt_size(total_bytes)}\n"
    )
    runtime.console.print(ws_text)
    return True


def handle_diff(runtime: Runtime) -> bool:
    """Compare original workspace and shadow workspace, displaying unified diffs."""
    shadow_mgr = getattr(runtime, "shadow_manager", None)
    if shadow_mgr is None or not shadow_mgr.is_active():
        print_info(runtime.console, "No active shadow workspace.")
        return True

    diff = shadow_mgr.get_diff()
    if not diff.has_changes():
        print_info(runtime.console, "No changes detected between original and shadow workspace.")
        return True

    from velix_agent.workspace.models import FileChangeType

    runtime.console.print(f"\n[bold cyan]Proposed Changes ({diff.summary()}):[/bold cyan]\n")
    for change in diff.changes:
        if change.change_type == FileChangeType.ADDED:
            runtime.console.print(f"  [green]+ {change.rel_path}[/green]")
        elif change.change_type == FileChangeType.MODIFIED:
            runtime.console.print(f"  [yellow]~ {change.rel_path}[/yellow]")
        elif change.change_type == FileChangeType.DELETED:
            runtime.console.print(f"  [red]- {change.rel_path}[/red]")

    runtime.console.print("\n[bold]Diff Detail:[/bold]\n")
    for change in diff.changes:
        if not change.diff_text:
            continue
        for line in change.diff_text.splitlines():
            if line.startswith("+++") or line.startswith("---"):
                runtime.console.print(f"[bold]{line}[/bold]")
            elif line.startswith("+"):
                runtime.console.print(f"[green]{line}[/green]")
            elif line.startswith("-"):
                runtime.console.print(f"[red]{line}[/red]")
            elif line.startswith("@@"):
                runtime.console.print(f"[cyan]{line}[/cyan]")
            else:
                runtime.console.print(line)

    return True


def handle_apply(runtime: Runtime, args: str = "") -> bool:
    """Apply verified changes from shadow workspace to the host repository."""
    shadow_mgr = getattr(runtime, "shadow_manager", None)
    if shadow_mgr is None or not shadow_mgr.is_active():
        print_warning(runtime.console, "No active shadow workspace to apply.")
        return True

    diff = shadow_mgr.get_diff()
    if not diff.has_changes():
        print_info(runtime.console, "No changes to apply.")
        return True

    flags = [a.strip().lower() for a in args.split() if a.strip()]
    auto_confirm = any(f in ("--yes", "-y", "--force") for f in flags)

    if not auto_confirm:
        runtime.console.print(
            f"[bold yellow]Changes to be applied ({diff.summary()}):[/bold yellow]"
        )
        for c in diff.changes:
            runtime.console.print(f"  {c.change_type.value}: {c.rel_path}")

        try:
            answer = input("\nApply these changes to the original repository? [y/N]: ")
            confirmed = answer.strip().lower() in ("y", "yes")
        except (EOFError, KeyboardInterrupt):
            confirmed = False

        if not confirmed:
            print_info(
                runtime.console,
                "Apply cancelled. Proposed changes remain in shadow workspace.",
            )
            return True

    try:
        from velix_agent.workspace.models import ApplyFailedError, ConflictError

        result = shadow_mgr.apply(confirm=True)
        print_info(
            runtime.console,
            f"Successfully applied {len(result.applied_files)} file(s) to original repository.",
        )
        shadow_mgr.discard()
        # Reset agent cwd and registry if needed
        if hasattr(runtime, "agent"):
            ws_root = (
                Path(runtime.workspace_root)
                if runtime.workspace_root is not None
                else Path.cwd()
            )
            runtime.agent.cwd = ws_root
            from velix_agent.tools.registry import create_default_tool_registry

            sandbox_mgr = (
                getattr(runtime.planner, "sandbox_manager", None)
                if hasattr(runtime, "planner")
                else None
            )
            agent_mem = getattr(runtime.agent, "memory_manager", None)
            mem_store = getattr(agent_mem, "store", None) if agent_mem is not None else None
            runtime.agent.tool_registry = create_default_tool_registry(
                ws_root,
                sandbox_manager=sandbox_mgr,
                memory_store=mem_store,
            )
    except ConflictError as ce:
        print_error(runtime.console, f"Apply aborted due to conflict: {ce}")
    except PermissionError as pe:
        print_error(runtime.console, f"Apply rejected for security reasons: {pe}")
    except ApplyFailedError as afe:
        print_error(runtime.console, f"Apply failed with rollback: {afe}")
    except Exception as e:
        print_error(runtime.console, f"Unexpected error during apply: {e}")

    return True


def handle_discard(runtime: Runtime) -> bool:
    """Safely delete the disposable shadow workspace, preserving the host repository untouched."""
    shadow_mgr = getattr(runtime, "shadow_manager", None)
    if shadow_mgr is None or not shadow_mgr.is_active():
        print_info(runtime.console, "No active shadow workspace to discard.")
        return True

    shadow_mgr.discard()
    if hasattr(runtime, "agent"):
        ws_root = (
            Path(runtime.workspace_root)
            if runtime.workspace_root is not None
            else Path.cwd()
        )
        runtime.agent.cwd = ws_root
        from velix_agent.tools.registry import create_default_tool_registry

        sandbox_mgr = (
            getattr(runtime.planner, "sandbox_manager", None)
            if hasattr(runtime, "planner")
            else None
        )
        agent_mem = getattr(runtime.agent, "memory_manager", None)
        mem_store = getattr(agent_mem, "store", None) if agent_mem is not None else None
        runtime.agent.tool_registry = create_default_tool_registry(
            ws_root,
            sandbox_manager=sandbox_mgr,
            memory_store=mem_store,
        )

    print_info(
        runtime.console,
        "Shadow workspace safely discarded. Original repository is untouched.",
    )
    return True


def handle_test(runtime: Runtime, test_args: str = "") -> bool:
    """Execute tests inside the active shadow workspace (or host workspace)."""
    from velix_agent.analysis.test_failure_parser import parse_test_failures
    from velix_agent.sandbox.manager import SandboxManager
    from velix_agent.test_runner.runner import DynamicTestRunner

    shadow_mgr = getattr(runtime, "shadow_manager", None)
    if shadow_mgr and shadow_mgr.is_active() and shadow_mgr.shadow_root:
        target_ws = shadow_mgr.shadow_root
        ws_label = "shadow workspace"
    else:
        try:
            target_ws = runtime.workspace_context.require_active()
        except ValueError as exc:
            print_error(runtime.console, f"Workspace unavailable: {exc}")
            return True
        ws_label = "active workspace"

    print_info(runtime.console, f"Running tests in {ws_label} ({target_ws})...")
    sandbox = getattr(runtime.planner, "sandbox_manager", None) or SandboxManager()
    runner = DynamicTestRunner(sandbox_manager=sandbox, workspace_root=target_ws)

    cmd = test_args.strip() if test_args.strip() else None
    result = runner.run_tests(command=cmd)

    if result.passed:
        print_info(
            runtime.console,
            f"[bold green]✓ Tests passed![/bold green] ({result.duration:.2f}s)\n{result.summary}",
        )
    else:
        print_error(
            runtime.console,
            f"[bold red]✗ Tests failed![/bold red] "
            f"(exit code {result.exit_code}, {result.duration:.2f}s)\n{result.summary}",
        )
        if result.stdout:
            runtime.console.print(f"[dim]{result.stdout[-1500:]}[/dim]")
        if result.stderr:
            runtime.console.print(f"[red]{result.stderr[-1000:]}[/red]")
        analysis = parse_test_failures(result.stdout, result.stderr, result.exit_code)
        if analysis.failures:
            print_warning(runtime.console, f"Diagnosed {len(analysis.failures)} failure(s).")

    return True


def handle_auto(runtime: Runtime, task_str: str) -> bool:
    """Run autonomous coding and self-correction pipeline inside the shadow workspace."""
    if not task_str.strip():
        print_warning(runtime.console, "Usage: /auto <task description>")
        return True

    from velix_agent.core.self_correction import SelfCorrectionPipeline
    from velix_agent.sandbox.manager import SandboxManager
    from velix_agent.test_runner.runner import DynamicTestRunner

    shadow_mgr = getattr(runtime, "shadow_manager", None)
    if shadow_mgr is None:
        print_error(runtime.console, "Shadow workspace manager unavailable.")
        return True

    sandbox = getattr(runtime.planner, "sandbox_manager", None) or SandboxManager()
    try:
        runtime.workspace_context.require_active()
    except ValueError as exc:
        print_error(runtime.console, f"Workspace unavailable: {exc}")
        return True
    if not shadow_mgr.is_active() or shadow_mgr.shadow_root is None:
        print_error(
            runtime.console,
            "No active shadow workspace; autonomous execution stopped safely.",
        )
        return True
    ws_root = shadow_mgr.shadow_root
    runner = DynamicTestRunner(sandbox_manager=sandbox, workspace_root=ws_root)

    pipeline = SelfCorrectionPipeline(
        agent=runtime.agent,
        test_runner=runner,
        shadow_manager=shadow_mgr,
        max_attempts=3,
    )

    def _on_progress(phase: str, detail: str) -> None:
        print_info(runtime.console, f"[{phase.upper()}] {detail}")

    result = pipeline.run(task_description=task_str, on_progress=_on_progress)

    if result.success:
        print_info(
            runtime.console,
            f"[bold green]✓ Pipeline succeeded in {result.total_attempts} attempt(s)![/bold green]",
        )
        if result.diff and result.diff.has_changes():
            print_info(
                runtime.console,
                f"Proposed changes: {len(result.diff.changes)} file(s). "
                "Use `/diff` to inspect, `/apply` to accept, or `/discard` to abandon.",
            )
    else:
        print_warning(
            runtime.console,
            f"Pipeline finished with reason: '{result.stop_reason}' "
            f"after {result.total_attempts} attempt(s). "
            "Use `/diff` to inspect changes, `/apply` to accept, or `/discard` to abandon.",
        )

    return True


# ---------------------------------------------------------------------------
# Dispatch table
# ---------------------------------------------------------------------------

COMMANDS: dict[str, Callable[[Runtime], bool]] = {
    "/help": handle_help,
    "/clear": handle_clear,
    "/status": handle_status,
    "/config": handle_config,
    "/version": handle_version,
    "/workspace": handle_workspace,
    "/diff": handle_diff,
    "/test": lambda r: handle_test(r, ""),
    "/auto": lambda r: handle_auto(r, ""),
    "/apply": lambda r: handle_apply(r, ""),
    "/discard": handle_discard,
    "/exit": handle_exit,
    "/quit": handle_exit,
}


def dispatch(runtime: Runtime, user_input: str) -> bool | None:
    """Route *user_input* to the appropriate command handler.

    Returns
    -------
    True   - continue the REPL loop
    False  - exit the REPL loop
    None   - input was not a slash command (caller should handle as task)
    """
    command = user_input.strip().lower()

    handler = COMMANDS.get(command)
    if handler is not None:
        return handler(runtime)

    if command.startswith("/run "):
        return handle_run(runtime, command[5:].strip())

    if command.startswith("/test "):
        return handle_test(runtime, user_input.strip()[6:].strip())

    if command.startswith("/auto "):
        return handle_auto(runtime, user_input.strip()[6:].strip())

    if command.startswith("/apply "):
        return handle_apply(runtime, user_input.strip()[6:].strip())

    if command.startswith("/"):
        print_warning(runtime.console, f"Unknown command: {command}")
        return True

    # Not a slash command.
    return None
