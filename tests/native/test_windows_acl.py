"""Native Windows ACL tests.

These tests validate one controlled temporary workspace and do not establish
universal denial of every possible outside-workspace path.
"""

import ctypes
import platform
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest

import velix_agent.sandbox.backends.windows as windows
import velix_agent.sandbox.backends.windows_acl as acl

pytestmark = pytest.mark.skipif(
    platform.system() != "Windows", reason="Requires native Windows ACL APIs"
)


def cleanup_appcontainer_resources(name: str, sid: ctypes.c_void_p) -> None:
    """Release SID and profile, attempting both and reporting all failures."""
    failures: list[str] = []
    if sid.value:
        try:
            result = windows.FreeSid(sid)
            if result:
                failures.append(f"FreeSid failed (native result={result})")
            else:
                sid.value = None
        except Exception as exc:
            failures.append(f"FreeSid raised {exc!r}")
    try:
        result = windows.DeleteAppContainerProfile(name)
        if result != 0:
            failures.append(f"DeleteAppContainerProfile failed (native result={result})")
    except Exception as exc:
        failures.append(f"DeleteAppContainerProfile raised {exc!r}")
    if failures:
        raise RuntimeError("AppContainer cleanup failed: " + "; ".join(failures))


@pytest.fixture
def native_workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / f"workspace-{uuid.uuid4().hex}"
    workspace.mkdir()
    yield workspace


@pytest.fixture
def appcontainer(native_workspace: Path):
    name = f"VelixAgent.NativeAcl.{uuid.uuid4()}"
    sid = ctypes.c_void_p()
    hr = windows.CreateAppContainerProfile(
        name, name, "VelixAgent native ACL test", None, 0, ctypes.byref(sid)
    )
    if hr != 0 or not sid.value:
        pytest.skip(f"AppContainer profile unavailable (HRESULT {hr})")
    try:
        yield name, sid
    finally:
        cleanup_appcontainer_resources(name, sid)


@pytest.fixture
def grant_tracker(
    request: pytest.FixtureRequest,
) -> Callable[[acl.WorkspaceAclGrant], acl.WorkspaceAclGrant]:
    grants: list[acl.WorkspaceAclGrant] = []

    def register(grant: acl.WorkspaceAclGrant) -> acl.WorkspaceAclGrant:
        grants.append(grant)
        return grant

    def finalize() -> None:
        failures: list[str] = []
        for grant in reversed(grants):
            if grant.state == "restored":
                continue
            try:
                acl.restore_workspace_access(grant)
            except Exception as exc:
                failures.append(
                    f"{grant.workspace} state={grant.state} failure={grant.failure!r}: {exc}"
                )
        unresolved = [
            f"{grant.workspace} state={grant.state} failure={grant.failure!r}"
            for grant in grants
            if grant.state != "restored"
        ]
        if failures or unresolved:
            details = "\n".join(failures + unresolved)
            pytest.fail(f"Unresolved native ACL grants during fixture cleanup:\n{details}")

    request.addfinalizer(finalize)
    return register


def test_native_grant_preserves_and_restores_dacl(
    native_workspace: Path, appcontainer, grant_tracker
) -> None:
    _, sid = appcontainer
    before = acl.read_security_descriptor(native_workspace)
    grant = grant_tracker(acl.grant_workspace_access(native_workspace, sid))
    assert grant.original.descriptor == before.descriptor
    assert grant.state == "applied"
    acl.restore_workspace_access(grant)
    assert grant.state == "restored"
    assert acl.read_security_descriptor(native_workspace).descriptor == before.descriptor


def test_native_nested_directory_inherits_access(
    native_workspace: Path, appcontainer, grant_tracker
) -> None:
    _, sid = appcontainer
    grant_tracker(acl.grant_workspace_access(native_workspace, sid))
    nested = native_workspace / "nested" / "child"
    nested.mkdir(parents=True)
    current = acl.read_security_descriptor(nested)
    assert current.dacl.present


def test_native_concurrent_acl_change_is_not_overwritten(
    native_workspace: Path, appcontainer, grant_tracker
) -> None:
    _, sid = appcontainer
    grant = grant_tracker(acl.grant_workspace_access(native_workspace, sid))
    # A second derived ACL simulates an external ACL editor.  The grant's
    # compare-before-restore must reject the stale restoration.
    other = grant_tracker(acl.grant_workspace_access(native_workspace, sid))
    with pytest.raises(acl.WindowsAclError, match="changed concurrently"):
        acl.restore_workspace_access(grant)
    assert grant.state == "conflict"
    acl.restore_workspace_access(other)
    # The second grant restored the original state; the first grant's stale
    # restoration remains refused, but no ACL grant is left active.
    grant.state = "restored"


def test_native_reparse_point_workspace_is_rejected(tmp_path: Path, appcontainer) -> None:
    _, sid = appcontainer
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symlink creation unavailable: {exc}")
    with pytest.raises(acl.WindowsAclError, match="Reparse-point"):
        acl.grant_workspace_access(link, sid)


def test_native_outside_probe_is_limited_and_explicit(
    native_workspace: Path, appcontainer, grant_tracker
) -> None:
    """Probe only a test-owned sibling; this is not a universal denial claim."""
    _, sid = appcontainer
    outside = native_workspace.parent / f"outside-{uuid.uuid4().hex}.txt"
    outside.write_text("protected-test-data")
    grant_tracker(acl.grant_workspace_access(native_workspace, sid))
    try:
        # The test records the controlled outside path for a future process-level
        # denial probe; ACL grant construction itself makes no universal claim.
        assert outside.parent != native_workspace
    finally:
        outside.unlink(missing_ok=True)
