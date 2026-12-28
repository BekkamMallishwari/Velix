import ctypes
from unittest.mock import MagicMock

import pytest

import tests.native.test_windows_acl as native_acl_tests
import velix_agent.sandbox.backends.windows_acl as acl


def _windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acl.platform, "system", lambda: "Windows")


def test_read_descriptor_copies_before_localfree(monkeypatch: pytest.MonkeyPatch) -> None:
    _windows(monkeypatch)
    native = ctypes.create_string_buffer(b"descriptor-bytes")
    free = MagicMock(return_value=None)

    def get_named(*args: object) -> int:
        ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_void_p)).contents.value = (
            ctypes.addressof(native)
        )
        return 0

    monkeypatch.setattr(acl, "GetNamedSecurityInfoW", get_named)
    monkeypatch.setattr(acl, "IsValidSecurityDescriptor", lambda _: True)
    monkeypatch.setattr(acl, "GetSecurityDescriptorLength", lambda _: len(native.raw))
    monkeypatch.setattr(acl, "GetSecurityDescriptorDacl", lambda *args: True)
    monkeypatch.setattr(acl, "LocalFree", free)

    snapshot = acl.read_security_descriptor("C:\\workspace")

    assert snapshot.descriptor == native.raw
    assert snapshot.dacl == acl.DaclState(False, False, False)
    free.assert_called_once()


@pytest.mark.parametrize(
    ("present", "dacl_value", "expected"),
    [(False, 0, acl.DaclState(False, False, False)), (True, 0, acl.DaclState(True, False, True))],
)
def test_dacl_presence_states(
    monkeypatch: pytest.MonkeyPatch,
    present: bool,
    dacl_value: int,
    expected: acl.DaclState,
) -> None:
    _windows(monkeypatch)
    monkeypatch.setattr(
        acl,
        "GetSecurityDescriptorDacl",
        lambda _descriptor, p, d, defaulted: (
            setattr(ctypes.cast(p, ctypes.POINTER(ctypes.c_int)).contents, "value", present)
            or setattr(
                ctypes.cast(d, ctypes.POINTER(ctypes.c_void_p)).contents, "value", dacl_value
            )
            or setattr(
                ctypes.cast(defaulted, ctypes.POINTER(ctypes.c_int)).contents, "value", False
            )
            or True
        ),
    )
    monkeypatch.setattr(acl, "IsValidAcl", lambda _: True)

    assert acl.get_security_descriptor_dacl(ctypes.c_void_p(1)) == expected


def test_dacl_with_aces_is_not_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    _windows(monkeypatch)
    native_acl = (ctypes.c_ubyte * 12)(2, 0, 12, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    monkeypatch.setattr(
        acl,
        "GetSecurityDescriptorDacl",
        lambda _descriptor, p, d, defaulted: (
            setattr(ctypes.cast(p, ctypes.POINTER(ctypes.c_int)).contents, "value", True)
            or setattr(
                ctypes.cast(d, ctypes.POINTER(ctypes.c_void_p)).contents,
                "value",
                ctypes.addressof(native_acl),
            )
            or setattr(
                ctypes.cast(defaulted, ctypes.POINTER(ctypes.c_int)).contents, "value", False
            )
            or True
        ),
    )
    monkeypatch.setattr(acl, "IsValidAcl", lambda _: True)
    assert acl.get_security_descriptor_dacl(ctypes.c_void_p(1)).empty is False


def test_native_failure_does_not_call_localfree(monkeypatch: pytest.MonkeyPatch) -> None:
    _windows(monkeypatch)
    free = MagicMock()
    monkeypatch.setattr(acl, "GetNamedSecurityInfoW", lambda *args: 5)
    monkeypatch.setattr(acl, "LocalFree", free)

    with pytest.raises(acl.WindowsAclError, match="Win32 error 5"):
        acl.read_security_descriptor("C:\\workspace")
    free.assert_not_called()


def _snapshot(present: bool = True) -> acl.SecurityDescriptorSnapshot:
    return acl.SecurityDescriptorSnapshot(b"descriptor", acl.DaclState(present, False, True))


def test_construct_acl_uses_sid_mask_and_inheritance(monkeypatch: pytest.MonkeyPatch) -> None:
    _windows(monkeypatch)
    captured: dict[str, object] = {}
    allocated = ctypes.c_void_p(99)

    monkeypatch.setattr(acl, "IsValidSid", lambda sid: sid.value == 123)
    monkeypatch.setattr(acl, "IsValidAcl", lambda _: True)
    def get_dacl(_descriptor: object, present: object, dacl: object, defaulted: object) -> bool:
        ctypes.cast(present, ctypes.POINTER(ctypes.c_int)).contents.value = True
        ctypes.cast(dacl, ctypes.POINTER(ctypes.c_void_p)).contents.value = 0
        return True

    monkeypatch.setattr(acl, "GetSecurityDescriptorDacl", get_dacl)

    def set_entries(count: int, entry: object, old: object, result: object) -> int:
        captured["entry"] = acl.EXPLICIT_ACCESS_W.from_buffer_copy(
            ctypes.cast(entry, ctypes.POINTER(acl.EXPLICIT_ACCESS_W)).contents
        )
        ctypes.cast(result, ctypes.POINTER(ctypes.c_void_p)).contents.value = allocated.value
        return 0

    monkeypatch.setattr(acl, "SetEntriesInAclW", set_entries)
    free = MagicMock(return_value=None)
    monkeypatch.setattr(acl, "LocalFree", free)

    owned = acl.construct_derived_acl(_snapshot(), ctypes.c_void_p(123))
    entry = captured["entry"]
    assert isinstance(entry, acl.EXPLICIT_ACCESS_W)
    assert entry.grfAccessPermissions == acl.WORKSPACE_ACCESS_MASK
    assert entry.grfAccessMode == acl.GRANT_ACCESS
    assert entry.grfInheritance == acl.OBJECT_INHERIT_ACE | acl.CONTAINER_INHERIT_ACE
    assert entry.Trustee.TrusteeForm == acl.TRUSTEE_IS_SID
    assert entry.Trustee.ptstrName == 123
    owned.release()
    free.assert_called_once()


def test_construct_acl_rejects_absent_dacl_and_invalid_sid(monkeypatch: pytest.MonkeyPatch) -> None:
    _windows(monkeypatch)
    monkeypatch.setattr(acl, "SetEntriesInAclW", lambda *args: 0)
    monkeypatch.setattr(acl, "IsValidAcl", lambda _: True)
    monkeypatch.setattr(acl, "IsValidSid", lambda _: False)
    with pytest.raises(acl.WindowsAclError, match="absent DACL"):
        acl.construct_derived_acl(_snapshot(False), 123)
    with pytest.raises(acl.WindowsAclError, match="Invalid AppContainer SID"):
        acl.construct_derived_acl(_snapshot(), 123)


def test_construct_acl_native_failure_has_no_owned_result(monkeypatch: pytest.MonkeyPatch) -> None:
    _windows(monkeypatch)
    monkeypatch.setattr(acl, "IsValidSid", lambda _: True)
    monkeypatch.setattr(acl, "IsValidAcl", lambda _: True)
    def get_dacl(_descriptor: object, present: object, dacl: object, defaulted: object) -> bool:
        ctypes.cast(present, ctypes.POINTER(ctypes.c_int)).contents.value = True
        ctypes.cast(dacl, ctypes.POINTER(ctypes.c_void_p)).contents.value = 0
        return True

    monkeypatch.setattr(acl, "GetSecurityDescriptorDacl", get_dacl)
    monkeypatch.setattr(acl, "SetEntriesInAclW", lambda *args: 87)
    free = MagicMock()
    monkeypatch.setattr(acl, "LocalFree", free)
    with pytest.raises(acl.WindowsAclError, match="Win32 error 87"):
        acl.construct_derived_acl(_snapshot(), 123)
    free.assert_not_called()


def test_appcontainer_cleanup_attempts_both_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    sid = ctypes.c_void_p(123)
    free = MagicMock(return_value=1)
    delete = MagicMock(return_value=5)
    monkeypatch.setattr(native_acl_tests.windows, "FreeSid", free)
    monkeypatch.setattr(native_acl_tests.windows, "DeleteAppContainerProfile", delete)

    with pytest.raises(RuntimeError, match=r"FreeSid failed.*DeleteAppContainerProfile failed"):
        native_acl_tests.cleanup_appcontainer_resources("profile", sid)
    free.assert_called_once_with(sid)
    delete.assert_called_once_with("profile")


def test_appcontainer_cleanup_success_releases_sid_and_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = ctypes.c_void_p(123)
    free = MagicMock(return_value=0)
    delete = MagicMock(return_value=0)
    monkeypatch.setattr(native_acl_tests.windows, "FreeSid", free)
    monkeypatch.setattr(native_acl_tests.windows, "DeleteAppContainerProfile", delete)

    native_acl_tests.cleanup_appcontainer_resources("profile", sid)
    assert sid.value is None
    free.assert_called_once_with(sid)
    delete.assert_called_once_with("profile")


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("same", "same", acl.DescriptorComparison.EQUAL),
        ("same", "different", acl.DescriptorComparison.DIFFERENT),
        (None, "same", acl.DescriptorComparison.UNABLE_TO_COMPARE),
    ],
)
def test_semantic_descriptor_comparison_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    left: object,
    right: object,
    expected: acl.DescriptorComparison,
) -> None:
    monkeypatch.setattr(acl, "_semantic_descriptor", lambda snapshot: snapshot)
    assert acl.compare_security_descriptors(left, right) == expected


def test_semantic_difference_reports_ace_count_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    semantic = {
        "left": (True, False, 0x0004, (b"first",)),
        "right": (True, False, 0x0004, (b"first", b"second")),
    }
    monkeypatch.setattr(acl, "_semantic_descriptor", semantic.__getitem__)

    diagnostic = acl._describe_semantic_difference("left", "right")

    assert "ACE count 1 != 2" in diagnostic


@pytest.mark.parametrize("presence", [False, True])
def test_dacl_control_mask_ignores_serialization_and_unrelated_flags(presence: bool) -> None:
    irrelevant = 0x8000 | 0x0010 | 0x0020  # self-relative, SACL flags
    base = 0x0004 | (0x0008 if presence else 0)
    assert acl._dacl_control_flags(base) == acl._dacl_control_flags(base | irrelevant)


def test_dacl_control_mask_preserves_meaningful_flags() -> None:
    for flag in (0x0004, 0x0008, 0x0100, 0x0400, 0x1000):
        assert acl.DACL_CONTROL_MASK & flag
        assert acl._dacl_control_flags(0) != acl._dacl_control_flags(flag)


def test_grant_applies_only_dacl_to_canonical_workspace(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _windows(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    original = _snapshot()
    applied = _snapshot()
    owned = MagicMock()
    owned.pointer = ctypes.c_void_p(44)
    monkeypatch.setattr(acl, "IsValidSid", lambda _: True)
    monkeypatch.setattr(acl, "SetNamedSecurityInfoW", MagicMock(return_value=0))
    monkeypatch.setattr(acl, "read_security_descriptor", MagicMock(side_effect=[original, applied]))
    monkeypatch.setattr(acl, "construct_derived_acl", MagicMock(return_value=owned))
    monkeypatch.setattr(acl, "_verify_expected_ace", lambda *args: True)

    grant = acl.grant_workspace_access(workspace, 123)

    assert grant.workspace == workspace.resolve()
    call = acl.SetNamedSecurityInfoW.call_args
    assert call.args[0] == str(workspace.resolve())
    assert call.args[2] == acl.DACL_SECURITY_INFORMATION
    assert call.args[3:] == (None, None, owned.pointer, None)
    owned.release.assert_called_once()


def test_grant_verification_failure_is_uncertain(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    _windows(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    owned = MagicMock(pointer=ctypes.c_void_p(44))
    monkeypatch.setattr(acl, "IsValidSid", lambda _: True)
    monkeypatch.setattr(acl, "SetNamedSecurityInfoW", lambda *args: 0)
    monkeypatch.setattr(acl, "read_security_descriptor", lambda _: _snapshot())
    monkeypatch.setattr(acl, "construct_derived_acl", lambda *args: owned)
    monkeypatch.setattr(acl, "_verify_expected_ace", lambda *args: False)

    with pytest.raises(acl.WindowsAclError) as error:
        acl.grant_workspace_access(workspace, 123)
    assert error.value.mutation_uncertain is True


def _grant(tmp_path) -> acl.WorkspaceAclGrant:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    snapshot = _snapshot()
    return acl.WorkspaceAclGrant(workspace, ctypes.c_void_p(123), snapshot, snapshot, 1, 3)


def _present_dacl(_descriptor, present, dacl, defaulted) -> bool:
    ctypes.cast(present, ctypes.POINTER(ctypes.c_int)).contents.value = True
    ctypes.cast(dacl, ctypes.POINTER(ctypes.c_void_p)).contents.value = 0
    return True


def test_restore_is_idempotent_after_exact_match(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    _windows(monkeypatch)
    grant = _grant(tmp_path)
    monkeypatch.setattr(acl, "read_security_descriptor", lambda _: grant.applied)
    monkeypatch.setattr(
        acl, "compare_security_descriptors", lambda *_: acl.DescriptorComparison.EQUAL
    )
    monkeypatch.setattr(acl, "SetNamedSecurityInfoW", MagicMock(return_value=0))
    monkeypatch.setattr(acl, "GetSecurityDescriptorDacl", _present_dacl)

    acl.restore_workspace_access(grant)
    assert grant.state == "restored"
    acl.restore_workspace_access(grant)
    acl.SetNamedSecurityInfoW.assert_called_once()


def test_restore_refuses_concurrent_acl_change(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    _windows(monkeypatch)
    grant = _grant(tmp_path)
    changed = _snapshot()
    changed = acl.SecurityDescriptorSnapshot(b"changed", changed.dacl)
    monkeypatch.setattr(acl, "read_security_descriptor", lambda _: changed)
    monkeypatch.setattr(
        acl, "compare_security_descriptors", lambda *_: acl.DescriptorComparison.DIFFERENT
    )
    apply = MagicMock()
    monkeypatch.setattr(acl, "SetNamedSecurityInfoW", apply)
    with pytest.raises(acl.WindowsAclError, match="changed concurrently"):
        acl.restore_workspace_access(grant)
    assert grant.state == "conflict"
    apply.assert_not_called()


def test_restore_native_failure_is_unresolved(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    _windows(monkeypatch)
    grant = _grant(tmp_path)
    monkeypatch.setattr(acl, "read_security_descriptor", lambda _: grant.applied)
    monkeypatch.setattr(acl, "GetSecurityDescriptorDacl", _present_dacl)
    monkeypatch.setattr(acl, "SetNamedSecurityInfoW", lambda *args: 5)
    with pytest.raises(acl.WindowsAclError):
        acl.restore_workspace_access(grant)
    assert grant.state == "failed"
    assert grant.failure is not None
