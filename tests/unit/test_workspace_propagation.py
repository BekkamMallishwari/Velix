from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from velix_agent.orchestrator.controller import OrchestratorController
from velix_agent.planning.planner import TaskPlanner
from velix_agent.runtime.models import RuntimeInfo, RuntimeStatus
from velix_agent.test_runner.runner import DynamicTestRunner
from velix_agent.workspace.models import WorkspaceContext


def context(tmp_path: Path) -> WorkspaceContext:
    original = tmp_path / "original"
    shadow = tmp_path / "shadow"
    original.mkdir()
    shadow.mkdir()
    return WorkspaceContext.from_shadow(original, shadow)


def test_planner_and_orchestrator_receive_active_shadow(tmp_path):
    second = tmp_path / "second"
    second.mkdir()
    ctx = context(second)
    runtime = Mock()
    runtime.detect_all.return_value = {
        "Python": RuntimeInfo(name="Python", status=RuntimeStatus.SUPPORTED)
    }
    planner = TaskPlanner(Mock(), runtime_manager=runtime, workspace_context=ctx)
    planner._build_context_prompt("inspect")
    assert runtime.detect_all.call_args.kwargs["workspace_root"] == ctx.active_root

    controller = OrchestratorController(
        Mock(), Mock(), runtime_manager=runtime, workspace_context=ctx
    )
    controller._check_capabilities(SimpleNamespace(required_capabilities=["Python"]))
    assert runtime.detect_all.call_args.kwargs["workspace_root"] == ctx.active_root


def test_dynamic_runner_passes_shadow_root(tmp_path):
    ctx = context(tmp_path)
    sandbox = Mock()
    sandbox.execute.return_value = Mock(
        exit_code=0, stdout="ok", stderr="", duration=0.01,
        truncation_status={}, security_events=[], command=["python", "-m", "pytest"],
    )
    runner = DynamicTestRunner(sandbox, ctx.active_root)
    result = runner.run_tests(command=["python", "-c", "pass"])
    assert result.passed
    assert sandbox.execute.call_args.kwargs["workspace_root"] == ctx.active_root


def test_workspace_context_rejects_missing_roots(tmp_path):
    with pytest.raises(ValueError):
        WorkspaceContext.from_shadow(tmp_path / "missing", tmp_path / "also-missing")


def test_workspace_context_rejects_same_root_and_symlink_alias(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(ValueError):
        WorkspaceContext.from_shadow(root, root)

    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError):
        WorkspaceContext.from_shadow(root, alias)


def test_discard_invalidates_context_and_deleted_root_fails_closed(tmp_path):
    ctx = context(tmp_path)
    ctx.active_root.rmdir()
    with pytest.raises(ValueError):
        ctx.require_active()

    second = tmp_path / "second"
    second.mkdir()
    ctx = context(second)
    ctx.invalidate()
    with pytest.raises(ValueError):
        ctx.require_active()
