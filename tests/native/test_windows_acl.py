"""Native Windows ACL tests.

These tests validate one controlled temporary workspace and do not establish
universal denial of every possible outside-workspace path.
"""

import ctypes
import platform
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

import velix_agent.sandbox.backends.windows as windows
import velix_agent.sandbox.backends.windows_acl as acl

pytestmark = pytest.mark.skipif(
    platform.system() != "Windows", reason="Requires native Windows ACL APIs"
)


@dataclass
class GrantCleanupState:
    """Shared teardown state between grant and AppContainer fixtures."""

    grant_cleanup_completed: bool = False
    profile_cleanup_safe: bool = False
    unresolved_grants: list[str] = field(default_factory=list)


def cleanup_appcontainer_resources(
    name: str, sid: ctypes.c_void_p, cleanup_state: GrantCleanupState | None = None
) -> None:
    """Release SID and profile, attempting both and reporting all failures."""
    if cleanup_state is not None and (
        not cleanup_state.grant_cleanup_completed or not cleanup_state.profile_cleanup_safe
    ):
        details = "\n".join(cleanup_state.unresolved_grants) or (
            "grant cleanup was not explicitly completed successfully"
        )
        raise RuntimeError(
            f"AppContainer cleanup refused for profile {name} SID {sid.value}:\n{details}"
        )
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
def grant_cleanup_state() -> GrantCleanupState:
    return GrantCleanupState()


@pytest.fixture
def appcontainer(native_workspace: Path, grant_cleanup_state: GrantCleanupState):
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
        cleanup_appcontainer_resources(name, sid, grant_cleanup_state)


@pytest.fixture
def grant_tracker(
    request: pytest.FixtureRequest,
    appcontainer,
    grant_cleanup_state: GrantCleanupState,
) -> Callable[[acl.WorkspaceAclGrant], acl.WorkspaceAclGrant]:
    # This dependency makes this finalizer run before the AppContainer fixture
    # can release the SID and delete the original profile.
    del appcontainer
    grants: list[acl.WorkspaceAclGrant] = []

    def register(grant: acl.WorkspaceAclGrant) -> acl.WorkspaceAclGrant:
        grants.append(grant)
        return grant

    def finalize() -> None:
        failures, unresolved = finalize_grants(grants, grant_cleanup_state)
        if failures or unresolved:
            details = "\n".join(failures + unresolved)
            pytest.fail(f"Unresolved native ACL grants during fixture cleanup:\n{details}")

    request.addfinalizer(finalize)
    return register


def finalize_grants(
    grants: list[acl.WorkspaceAclGrant], cleanup_state: GrantCleanupState
) -> tuple[list[str], list[str]]:
    """Restore tracked grants and update the shared profile-cleanup gate."""
    cleanup_state.grant_cleanup_completed = False
    cleanup_state.profile_cleanup_safe = False
    cleanup_state.unresolved_grants.clear()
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
    cleanup_state.unresolved_grants.extend(failures + unresolved)
    if not failures and not unresolved:
        cleanup_state.grant_cleanup_completed = True
        cleanup_state.profile_cleanup_safe = True
    return failures, unresolved


def finalize_secondary_profile_cleanup(
    name: str,
    sid: ctypes.c_void_p,
    restoration_confirmed: bool,
    restoration_failure: Exception | None,
) -> None:
    """Delete the secondary profile only after ACL restoration is confirmed."""
    if restoration_confirmed:
        cleanup_appcontainer_resources(name, sid)
    else:
        pytest.fail(
            "ACL restoration remains unresolved; second AppContainer "
            f"profile cleanup was not attempted: {restoration_failure!r}"
        )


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
    restored = acl.read_security_descriptor(native_workspace)
    assert (
        acl.compare_security_descriptors(restored, before)
        == acl.DescriptorComparison.EQUAL
    )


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
    before = acl.read_security_descriptor(native_workspace)
    grant = grant_tracker(acl.grant_workspace_access(native_workspace, sid))
    second_name = f"VelixAgent.Acl2.{uuid.uuid4().hex}"
    second_sid = ctypes.c_void_p()
    hr = windows.CreateAppContainerProfile(
        second_name,
        second_name,
        "VelixAgent concurrent native ACL test",
        None,
        0,
        ctypes.byref(second_sid),
    )
    if hr != 0 or not second_sid.value:
        # CreateAppContainerProfile can return a SID even when reporting a
        # failure.  The helper releases that SID once and also attempts to
        # remove a possibly partially-created profile.  Preserve the creation
        # result if either cleanup operation fails.
        try:
            cleanup_appcontainer_resources(second_name, second_sid)
        except Exception as exc:
            cleanup_diagnostics = f"cleanup also failed: {exc!r}"
        else:
            cleanup_diagnostics = "cleanup completed"
        if hr != 0 and cleanup_diagnostics != "cleanup completed":
            pytest.fail(
                f"Second AppContainer profile creation failed (HRESULT {hr}); "
                f"{cleanup_diagnostics}"
            )
        pytest.skip(
            f"Second AppContainer profile unavailable (HRESULT {hr}); "
            f"{cleanup_diagnostics}"
        )

    cleanup: acl.WorkspaceAclGrant | None = None
    restoration_confirmed = False
    try:
        # A distinct SID ensures Windows cannot consolidate the mutation with
        # the original grant's ACE.
        independent = acl.construct_derived_acl(grant.applied, second_sid)
        try:
            result = acl.SetNamedSecurityInfoW(
                str(native_workspace),
                acl.SE_FILE_OBJECT,
                acl.DACL_SECURITY_INFORMATION,
                None,
                None,
                independent.pointer,
                None,
            )
            assert result == acl.ERROR_SUCCESS
        finally:
            independent.release()

        mutated = acl.read_security_descriptor(native_workspace)
        cleanup = grant_tracker(
            acl.WorkspaceAclGrant(
                native_workspace,
                sid,
                before,
                mutated,
                acl.WORKSPACE_ACCESS_MASK,
                acl.OBJECT_INHERIT_ACE | acl.CONTAINER_INHERIT_ACE,
            )
        )
        assert (
            acl.compare_security_descriptors(mutated, grant.applied)
            == acl.DescriptorComparison.DIFFERENT
        )
        with pytest.raises(acl.WindowsAclError, match="changed concurrently"):
            acl.restore_workspace_access(grant)
        assert grant.state == "conflict"
        acl.restore_workspace_access(cleanup)
        assert cleanup.state == "restored"
        restored = acl.read_security_descriptor(native_workspace)
        assert (
            acl.compare_security_descriptors(restored, before)
            == acl.DescriptorComparison.EQUAL
        )
        grant.acknowledge_external_restoration(restored)
        restoration_confirmed = True
    finally:
        restoration_failure: Exception | None = None
        try:
            if cleanup is not None and cleanup.state != "restored":
                acl.restore_workspace_access(cleanup)
            if grant.state == "conflict":
                restored = acl.read_security_descriptor(native_workspace)
                assert (
                    acl.compare_security_descriptors(restored, before)
                    == acl.DescriptorComparison.EQUAL
                )
                grant.acknowledge_external_restoration(restored)
            restoration_confirmed = grant.state == "restored"
        except Exception as exc:
            restoration_failure = exc
        finally:
            finalize_secondary_profile_cleanup(
                second_name, second_sid, restoration_confirmed, restoration_failure
            )


def test_native_reparse_point_workspace_is_rejected(
    tmp_path: Path, appcontainer, grant_tracker
) -> None:
    _, sid = appcontainer
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.fail(f"Native symlink creation failed; reparse rejection was not tested: {exc}")
    assert acl.GetFileAttributesW is not None
    link_attributes = int(acl.GetFileAttributesW(str(link)))
    with pytest.raises(acl.WindowsAclError, match="Reparse-point") as link_error:
        acl.grant_workspace_access(link, sid)
    assert str(link) in str(link_error.value)
    assert f"attributes=0x{link_attributes:08X}" in str(link_error.value)
    junction = tmp_path / "junction"
    result = subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(junction), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(
            "Native directory junction creation failed; reparse rejection was not tested: "
            f"stdout={result.stdout!r} stderr={result.stderr!r}"
        )
    try:
        junction_attributes = int(acl.GetFileAttributesW(str(junction)))
        with pytest.raises(acl.WindowsAclError, match="Reparse-point") as junction_error:
            acl.grant_workspace_access(junction, sid)
        assert str(junction) in str(junction_error.value)
        assert f"attributes=0x{junction_attributes:08X}" in str(junction_error.value)
    finally:
        junction.rmdir()


def test_native_outside_probe_is_limited_and_explicit(
    native_workspace: Path, appcontainer, grant_tracker
) -> None:
    """Path-boundary fixture only; this is not an isolation or denial claim."""
    _, sid = appcontainer
    outside = native_workspace.parent / f"outside-{uuid.uuid4().hex}.txt"
    outside.write_text("protected-test-data")
    grant_tracker(acl.grant_workspace_access(native_workspace, sid))
    try:
        # This records a controlled sibling path for future process-level tests;
        # it does not test AppContainer access or prove outside denial.
        assert outside.parent != native_workspace
    finally:
        outside.unlink(missing_ok=True)
