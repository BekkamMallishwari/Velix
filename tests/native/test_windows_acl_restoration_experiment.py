"""Native probes for Windows full-descriptor ACL restoration.

The SetNamedSecurityInfoW cases remain diagnostic comparisons.  The production
restoration path is exercised through SetFileSecurityW with the captured,
self-relative descriptor.
"""

from __future__ import annotations

import ctypes
import platform
import sys
import uuid
from ctypes import wintypes
from pathlib import Path

import pytest

import velix_agent.sandbox.backends.windows as windows
import velix_agent.sandbox.backends.windows_acl as acl

pytestmark = pytest.mark.skipif(
    platform.system() != "Windows", reason="Requires native Windows ACL APIs"
)

PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000
SE_DACL_PRESENT = 0x0004
SE_DACL_DEFAULTED = 0x0008
SE_DACL_PROTECTED = 0x1000
ACL_INFORMATION_REVISION = 2
ACCESS_ALLOWED_ACE_TYPES = {0, 5, 9, 11}
ACCESS_DENIED_ACE_TYPES = {1, 6, 10, 12}
SYSTEM_AUDIT_ACE_TYPES = {2, 7, 13}
SYSTEM_ALARM_ACE_TYPES = {3, 8, 14}
OBJECT_ACE_TYPES = {5, 6, 7, 8, 11, 12, 13, 14}
ACE_OBJECT_TYPE_PRESENT = 0x1
ACE_INHERITED_OBJECT_TYPE_PRESENT = 0x2
ACE_OBJECT_FLAGS_MASK = ACE_OBJECT_TYPE_PRESENT | ACE_INHERITED_OBJECT_TYPE_PRESENT
def _advapi():
    return ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]


def _sid_text(pointer: ctypes.c_void_p) -> str:
    if not pointer.value:
        return "<null>"
    convert = _advapi().ConvertSidToStringSidW
    convert.restype = wintypes.BOOL
    convert.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    rendered = wintypes.LPWSTR()
    if not convert(pointer, ctypes.byref(rendered)):
        return f"<sid-error-{ctypes.get_last_error()}>"
    try:
        return rendered.value or "<empty>"
    finally:
        acl.LocalFree(ctypes.cast(rendered, ctypes.c_void_p))


def _ace_sid_offset(ace_type: int, raw: bytes) -> int | None:
    """Return the SID offset for supported ACE layouts, or None."""
    if ace_type not in (
        ACCESS_ALLOWED_ACE_TYPES
        | ACCESS_DENIED_ACE_TYPES
        | SYSTEM_AUDIT_ACE_TYPES
        | SYSTEM_ALARM_ACE_TYPES
    ):
        return None
    if ace_type not in OBJECT_ACE_TYPES:
        return 8
    if len(raw) < 12:
        return None
    object_flags = int.from_bytes(raw[8:12], "little")
    if object_flags & ~ACE_OBJECT_FLAGS_MASK:
        return None
    offset = 12
    if object_flags & ACE_OBJECT_TYPE_PRESENT:
        offset += 16
    if object_flags & ACE_INHERITED_OBJECT_TYPE_PRESENT:
        offset += 16
    return offset if offset + 4 <= len(raw) else None


def _sid_from_ace(raw: bytes, sid_offset: int | None) -> str:
    if sid_offset is None:
        return "<unavailable-unsupported-ace-layout>"
    if sid_offset < 0 or sid_offset + 8 > len(raw):
        return "<unavailable-truncated-sid-header>"
    subauthority_count = raw[sid_offset + 1]
    sid_length = 8 + (4 * subauthority_count)
    if sid_offset + sid_length > len(raw):
        return "<unavailable-truncated-sid>"
    sid_buffer = ctypes.create_string_buffer(raw[sid_offset : sid_offset + sid_length])
    sid_pointer = ctypes.cast(sid_buffer, ctypes.c_void_p)
    if acl.IsValidSid is None or not acl.IsValidSid(sid_pointer):
        return "<unavailable-invalid-sid>"
    return _sid_text(sid_pointer)


def _descriptor_report(snapshot: acl.SecurityDescriptorSnapshot) -> str:
    buffer = ctypes.create_string_buffer(snapshot.descriptor)
    present = wintypes.BOOL()
    dacl = ctypes.c_void_p()
    defaulted = wintypes.BOOL()
    if not acl.GetSecurityDescriptorDacl(
        buffer, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
    ):
        return "DACL inspection failed"
    control = wintypes.WORD()
    revision = wintypes.DWORD()
    if not acl.GetSecurityDescriptorControl(
        buffer, ctypes.byref(control), ctypes.byref(revision)
    ):
        return "control inspection failed"
    lines = [
        f"control=0x{int(control.value):04X}",
        f"dacl_present={bool(present.value)}",
        f"dacl_defaulted={bool(defaulted.value)}",
        f"dacl_protected={bool(int(control.value) & SE_DACL_PROTECTED)}",
    ]
    if not present.value or not dacl.value:
        lines.append("acl_revision=<none> ace_count=0")
        return " ".join(lines)
    info = acl.ACL_SIZE_INFORMATION()
    if not acl.GetAclInformation(
        dacl, ctypes.byref(info), ctypes.sizeof(info), ACL_INFORMATION_REVISION
    ):
        lines.append("ACL inspection failed")
        return " ".join(lines)
    lines.append(f"acl_revision={int(ctypes.c_ubyte.from_address(dacl.value).value)}")
    lines.append(f"ace_count={int(info.AceCount)}")
    acl_start = dacl.value
    acl_end = acl_start + int(info.AclBytesInUse)
    for index in range(int(info.AceCount)):
        ace = ctypes.c_void_p()
        if not acl.GetAce(dacl, index, ctypes.byref(ace)) or not ace.value:
            lines.append(f"ace[{index}]=<unreadable>")
            continue
        if ace.value < acl_start or ace.value + 4 > acl_end:
            lines.append(f"ace[{index}]=<outside-acl-boundary>")
            continue
        ace_header = ctypes.string_at(ace, 4)
        ace_size = int.from_bytes(ace_header[2:4], "little")
        if ace_size < 4 or ace.value + ace_size > acl_end:
            lines.append(f"ace[{index}]=<invalid-size-{ace_size}>")
            continue
        raw = ctypes.string_at(ace, ace_size)
        ace_type = raw[0]
        ace_flags = raw[1]
        mask = int.from_bytes(raw[4:8], "little") if len(raw) >= 8 else None
        sid_offset = _ace_sid_offset(ace_type, raw)
        sid = _sid_from_ace(raw, sid_offset)
        lines.append(
            f"ace[{index}] type=0x{ace_type:02X} flags=0x{ace_flags:02X} "
            f"mask={f'0x{mask:08X}' if mask is not None else '<none>'} "
            f"sid={sid} raw={raw.hex()}"
        )
    return " ".join(lines)


def _descriptor_difference_report(
    current: acl.SecurityDescriptorSnapshot,
    original: acl.SecurityDescriptorSnapshot,
) -> str:
    """Render strict semantic differences without normalizing either descriptor."""
    current_semantic = acl._semantic_descriptor(current)
    original_semantic = acl._semantic_descriptor(original)
    if current_semantic is None or original_semantic is None:
        return "semantic_difference=unavailable"
    current_present, current_defaulted, current_flags, current_aces = current_semantic
    original_present, original_defaulted, original_flags, original_aces = original_semantic
    differences: list[str] = []
    if current_flags != original_flags:
        differences.append(
            f"control_flags=0x{current_flags:04X}->0x{original_flags:04X}"
        )
    if current_present != original_present:
        differences.append(f"dacl_present={current_present!r}->{original_present!r}")
    if current_defaulted != original_defaulted:
        differences.append(f"dacl_defaulted={current_defaulted!r}->{original_defaulted!r}")
    if current_aces != original_aces:
        differences.append(
            f"aces={list(current_aces)!r}->{list(original_aces)!r}"
        )
    return "semantic_difference=" + (", ".join(differences) or "none")


def _print_descriptor_diagnostics(
    label: str,
    original: acl.SecurityDescriptorSnapshot,
    after_grant: acl.SecurityDescriptorSnapshot | None,
    after_restore: acl.SecurityDescriptorSnapshot | None,
    exception: Exception | None = None,
) -> None:
    """Print complete native diagnostics and flush them for CI visibility."""
    print(f"\n{label} diagnostics", flush=True)
    print(f"exception={exception!r}", flush=True)
    print(f"original: {_descriptor_report(original)}", flush=True)
    if after_grant is None:
        print("after_grant: <unavailable>", flush=True)
    else:
        print(f"after_grant: {_descriptor_report(after_grant)}", flush=True)
    if after_restore is None:
        print("after_restore: <unavailable>", flush=True)
    else:
        print(f"after_restore: {_descriptor_report(after_restore)}", flush=True)
        comparison = acl.compare_security_descriptors(after_restore, original)
        print(f"semantic_comparison={comparison.value}", flush=True)
        print(_descriptor_difference_report(after_restore, original), flush=True)


def _set_dacl(
    workspace: Path,
    snapshot: acl.SecurityDescriptorSnapshot,
    security_info: int,
) -> int:
    buffer, dacl = acl._snapshot_dacl(snapshot)
    # Keep the descriptor buffer alive while SetNamedSecurityInfoW consumes dacl.
    result = int(
        acl.SetNamedSecurityInfoW(
            str(workspace), acl.SE_FILE_OBJECT, security_info, None, None, dacl, None
        )
    )
    del buffer
    return result


def _restore_full_descriptor(
    workspace: Path, original: acl.SecurityDescriptorSnapshot
) -> None:
    """Restore the captured self-relative descriptor through the production API."""
    descriptor_buffer = ctypes.create_string_buffer(original.descriptor)
    # The buffer must remain alive while SetFileSecurityW reads the descriptor.
    if not acl.SetFileSecurityW(
        str(workspace), acl.DACL_SECURITY_INFORMATION, descriptor_buffer
    ):
        error = acl._last_error()
        raise RuntimeError(f"SetFileSecurityW failed (Win32 error {error})")


def _run_full_descriptor_strategy(
    root: Path,
) -> tuple[bool, acl.SecurityDescriptorSnapshot, acl.SecurityDescriptorSnapshot]:
    workspace = root / "full_descriptor"
    workspace.mkdir()
    original = acl.read_security_descriptor(workspace)
    with acl.construct_derived_acl(original, _CURRENT_SID.value) as derived:
        apply_code = int(
            acl.SetNamedSecurityInfoW(
                str(workspace), acl.SE_FILE_OBJECT, acl.DACL_SECURITY_INFORMATION,
                None, None, derived.pointer, None,
            )
        )
    after_apply = acl.read_security_descriptor(workspace)
    restoration_error: Exception | None = None
    try:
        _restore_full_descriptor(workspace, original)
    except Exception as exc:
        restoration_error = exc
    after_restore = acl.read_security_descriptor(workspace)
    print(f"\nSTRATEGY full_descriptor workspace={workspace}", flush=True)
    print(f"apply_return_code={apply_code}", flush=True)
    _print_descriptor_diagnostics(
        "STRATEGY full_descriptor", original, after_apply, after_restore,
        restoration_error,
    )
    assert apply_code == acl.ERROR_SUCCESS
    comparison = acl.compare_security_descriptors(after_restore, original)
    confirmed = restoration_error is None and comparison == acl.DescriptorComparison.EQUAL
    print(
        f"restoration_result={'confirmed' if confirmed else 'unresolved'} "
        f"workspace={workspace} strategy=full_descriptor profile={_CURRENT_PROFILE} "
        f"sid={_CURRENT_SID.value}",
        flush=True,
    )
    return confirmed, original, after_restore


def _run_strategy(
    root: Path,
    name: str,
    security_info: int,
) -> tuple[
    bool,
    acl.SecurityDescriptorSnapshot,
    acl.SecurityDescriptorSnapshot,
    acl.SecurityDescriptorSnapshot,
]:
    workspace = root / name
    workspace.mkdir()
    original = acl.read_security_descriptor(workspace)
    with acl.construct_derived_acl(original, _CURRENT_SID.value) as derived:
        apply_code = int(
            acl.SetNamedSecurityInfoW(
                str(workspace), acl.SE_FILE_OBJECT, acl.DACL_SECURITY_INFORMATION,
                None, None, derived.pointer, None,
            )
        )
    after_apply = acl.read_security_descriptor(workspace)
    restoration_error: Exception | None = None
    try:
        restore_code = _set_dacl(workspace, original, security_info)
        after_restore = acl.read_security_descriptor(workspace)
    except Exception as exc:
        restoration_error = exc
        restore_code = None
        after_restore = acl.read_security_descriptor(workspace)
    print(f"\nSTRATEGY {name} workspace={workspace}", flush=True)
    print(f"apply_return_code={apply_code} restore_return_code={restore_code}", flush=True)
    _print_descriptor_diagnostics(
        f"STRATEGY {name}", original, after_apply, after_restore, restoration_error
    )
    assert apply_code == acl.ERROR_SUCCESS
    semantic_equal = acl.compare_security_descriptors(after_restore, original)
    confirmed = (
        restore_code == acl.ERROR_SUCCESS
        and restoration_error is None
        and semantic_equal == acl.DescriptorComparison.EQUAL
    )
    print(
        f"restoration_result={'confirmed' if confirmed else 'unresolved'} "
        f"workspace={workspace} strategy={name} profile={_CURRENT_PROFILE} "
        f"sid={_CURRENT_SID.value}",
        flush=True,
    )
    return confirmed, original, after_apply, after_restore


def _cleanup_diagnostic_strategy(
    name: str,
    result: tuple[
        bool,
        acl.SecurityDescriptorSnapshot,
        acl.SecurityDescriptorSnapshot,
        acl.SecurityDescriptorSnapshot,
    ],
    workspace: Path,
) -> bool:
    """Clean up an unresolved diagnostic result without masking its outcome."""
    strategy_result, original, _after_grant, after_restore = result
    if strategy_result:
        cleanup_result = True
    else:
        current = acl.read_security_descriptor(workspace)
        if (
            acl.compare_security_descriptors(current, after_restore)
            != acl.DescriptorComparison.EQUAL
        ):
            cleanup_result = False
            print(
                f"cleanup_result=unresolved workspace={workspace} strategy={name} "
                "reason=concurrent_acl_change",
                flush=True,
            )
        else:
            try:
                _restore_full_descriptor(workspace, original)
                reread = acl.read_security_descriptor(workspace)
                cleanup_result = (
                    acl.compare_security_descriptors(reread, original)
                    == acl.DescriptorComparison.EQUAL
                )
            except Exception as exc:
                cleanup_result = False
                print(f"cleanup_error={exc!r}", flush=True)
    print(
        f"strategy_result={'confirmed' if strategy_result else 'unresolved'} "
        f"cleanup_result={'confirmed' if cleanup_result else 'unresolved'} "
        f"workspace={workspace} strategy={name}",
        flush=True,
    )
    return cleanup_result


def _control_flags(snapshot: acl.SecurityDescriptorSnapshot) -> int:
    buffer = ctypes.create_string_buffer(snapshot.descriptor)
    control = wintypes.WORD()
    revision = wintypes.DWORD()
    if not acl.GetSecurityDescriptorControl(
        buffer, ctypes.byref(control), ctypes.byref(revision)
    ):
        raise RuntimeError("GetSecurityDescriptorControl failed")
    return int(control.value)


_CURRENT_SID = ctypes.c_void_p()
_CURRENT_PROFILE = "<not-created>"


def test_windows_acl_restoration_experiment(tmp_path: Path) -> None:
    profile = f"VelixAgent.Restore.{uuid.uuid4().hex}"
    global _CURRENT_PROFILE
    _CURRENT_PROFILE = profile
    _CURRENT_SID.value = None
    hr = windows.CreateAppContainerProfile(
        profile, profile, "VelixAgent DACL restoration experiment", None, 0,
        ctypes.byref(_CURRENT_SID),
    )
    if hr != 0 or not _CURRENT_SID.value:
        if _CURRENT_SID.value:
            cleanup_failures: list[str] = []
            if windows.FreeSid(_CURRENT_SID):
                cleanup_failures.append("FreeSid failed")
            else:
                _CURRENT_SID.value = None
            if windows.DeleteAppContainerProfile(profile) != 0:
                cleanup_failures.append("DeleteAppContainerProfile failed")
            if cleanup_failures:
                pytest.fail(
                    f"CreateAppContainerProfile failed (HRESULT {hr}); "
                    f"partial cleanup failed: {cleanup_failures}"
                )
        pytest.fail(f"CreateAppContainerProfile failed (HRESULT {hr})")

    baseline_workspace = tmp_path / "baseline"
    baseline_workspace.mkdir()
    baseline_grant: acl.WorkspaceAclGrant | None = None
    baseline_cleanup_confirmed = False
    strategy_results: dict[
        str,
        tuple[
            bool,
            acl.SecurityDescriptorSnapshot,
            acl.SecurityDescriptorSnapshot,
            acl.SecurityDescriptorSnapshot,
        ]
        | None,
    ] = {}
    strategy_cleanup_confirmed: dict[str, bool] = {}
    try:
        original = acl.read_security_descriptor(baseline_workspace)
        baseline_grant = acl.grant_workspace_access(baseline_workspace, _CURRENT_SID)
        after_grant = acl.read_security_descriptor(baseline_workspace)
        restoration_error: Exception | None = None
        try:
            acl.restore_workspace_access(baseline_grant)
            baseline_cleanup_confirmed = restoration_error is None
        except Exception as exc:
            restoration_error = exc
        after_restore = acl.read_security_descriptor(baseline_workspace)
        print("\nBASELINE restore_workspace_access", flush=True)
        print(f"returned_successfully={restoration_error is None}", flush=True)
        _print_descriptor_diagnostics(
            "BASELINE", original, after_grant, after_restore, restoration_error
        )
        baseline_equal = (
            acl.compare_security_descriptors(after_restore, original)
            == acl.DescriptorComparison.EQUAL
        )
        baseline_cleanup_confirmed = baseline_cleanup_confirmed and baseline_equal
        if not baseline_cleanup_confirmed:
            print(
                "Baseline restoration unresolved; profile/SID retained: "
                f"workspace={baseline_workspace} profile={profile} SID={_CURRENT_SID.value} "
                f"restoration_result=unresolved "
                f"state={baseline_grant.state} failure={baseline_grant.failure!r} "
                f"error={restoration_error!r}"
            )

        original_protection = (
            PROTECTED_DACL_SECURITY_INFORMATION
            if _control_flags(original) & SE_DACL_PROTECTED
            else UNPROTECTED_DACL_SECURITY_INFORMATION
        )
        for name, security_info in (
            ("dacl_only", acl.DACL_SECURITY_INFORMATION),
            ("original_protection", acl.DACL_SECURITY_INFORMATION | original_protection),
            (
                "explicit_protected",
                acl.DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
            ),
            (
                "explicit_unprotected",
                acl.DACL_SECURITY_INFORMATION | UNPROTECTED_DACL_SECURITY_INFORMATION,
            ),
        ):
            try:
                strategy_result = _run_strategy(tmp_path, name, security_info)
                strategy_results[name] = strategy_result
                strategy_confirmed = _cleanup_diagnostic_strategy(
                    name, strategy_result, tmp_path / name
                )
            except Exception as exc:
                strategy_results[name] = None
                strategy_confirmed = False
                print(
                    f"restoration_result=unresolved workspace={tmp_path / name} "
                    f"strategy={name} profile={profile} sid={_CURRENT_SID.value} "
                    f"error={exc!r}",
                    flush=True,
                )
                print(
                    f"STRATEGY {name} diagnostics unavailable: "
                    f"exception={exc!r}; original/after_grant/after_restore "
                    "were not returned by the strategy",
                    flush=True,
                )
            strategy_cleanup_confirmed[name] = strategy_confirmed
        try:
            full_result = _run_full_descriptor_strategy(tmp_path)
            strategy_results["full_descriptor"] = full_result
            strategy_cleanup_confirmed["full_descriptor"] = full_result[0]
        except Exception as exc:
            strategy_results["full_descriptor"] = None
            strategy_cleanup_confirmed["full_descriptor"] = False
            print(
                f"restoration_result=unresolved workspace={tmp_path / 'full_descriptor'} "
                f"strategy=full_descriptor profile={profile} sid={_CURRENT_SID.value} "
                f"error={exc!r}",
                flush=True,
            )
        # This gate is intentionally based only on cleanup confirmations.  The
        # diagnostic outcomes may be unresolved when their full-descriptor
        # fallback cleanup succeeded; production restoration remains an
        # independent required workspace cleanup entry.
        production_cleanup_confirmed = strategy_cleanup_confirmed.get(
            "full_descriptor", False
        )
        all_workspace_cleanup_confirmed = all(strategy_cleanup_confirmed.values())
        all_cleanup_confirmed = (
            baseline_cleanup_confirmed
            and all_workspace_cleanup_confirmed
            and production_cleanup_confirmed
        )
        print(
            "\nCLEANUP confirmation: "
            f"baseline={baseline_cleanup_confirmed} "
            f"strategies={strategy_cleanup_confirmed}"
        )
        if not all_cleanup_confirmed:
            pytest.fail(
                "ACL restoration unresolved; profile/SID retained: "
                f"profile={profile} SID={_CURRENT_SID.value} "
                f"baseline={baseline_cleanup_confirmed} "
                f"strategies={strategy_cleanup_confirmed}"
            )
    finally:
        if (
            baseline_cleanup_confirmed
            and strategy_cleanup_confirmed
            and all(strategy_cleanup_confirmed.values())
            and _CURRENT_SID.value
        ):
            cleanup_failures: list[str] = []
            if windows.FreeSid(_CURRENT_SID):
                cleanup_failures.append("FreeSid failed")
            else:
                _CURRENT_SID.value = None
            if windows.DeleteAppContainerProfile(profile) != 0:
                cleanup_failures.append("DeleteAppContainerProfile failed")
            if cleanup_failures:
                cleanup_message = "Experiment cleanup failed: " + "; ".join(cleanup_failures)
                active_exception = sys.exc_info()[1]
                if active_exception is not None:
                    active_exception.add_note(cleanup_message)
                else:
                    pytest.fail(cleanup_message)
        elif _CURRENT_SID.value:
            cleanup_message = (
                f"Unresolved cleanup; retained profile={profile} SID={_CURRENT_SID.value}"
            )
            active_exception = sys.exc_info()[1]
            if active_exception is not None:
                active_exception.add_note(cleanup_message)
            else:
                pytest.fail(cleanup_message)
