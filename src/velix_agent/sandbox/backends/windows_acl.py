"""Read-only Windows security-descriptor ownership primitives.

This module deliberately does not modify ACLs.  The descriptor returned by
GetNamedSecurityInfoW is copied before its API-owned allocation is released.
"""

from __future__ import annotations

import ctypes
import os
import platform
import stat
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol, TypeVar, cast

_ApiResult = TypeVar("_ApiResult", int, ctypes.c_void_p, covariant=True)


class _WindowsApiFunction(Protocol[_ApiResult]):
    """Typing marker for a configured ctypes Windows API function."""

    restype: object
    argtypes: object

    def __call__(self, *args: object) -> _ApiResult: ...


class WindowsAclError(RuntimeError):
    """A Windows security-descriptor operation failed."""

    def __init__(self, message: str, *, mutation_uncertain: bool = False) -> None:
        super().__init__(message)
        self.mutation_uncertain = mutation_uncertain


class DescriptorComparison(StrEnum):
    EQUAL = "equal"
    DIFFERENT = "different"
    UNABLE_TO_COMPARE = "unable_to_compare"


SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x00000004
ERROR_SUCCESS = 0
GRANT_ACCESS = 1
TRUSTEE_IS_SID = 0
TRUSTEE_IS_UNKNOWN = 1
NO_MULTIPLE_TRUSTEE = 0
OBJECT_INHERIT_ACE = 0x1
CONTAINER_INHERIT_ACE = 0x2
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
ERROR_FILE_NOT_FOUND = 2
# SE_DACL_PRESENT, SE_DACL_DEFAULTED, SE_DACL_AUTO_INHERIT_REQ,
# SE_DACL_AUTO_INHERITED, and SE_DACL_PROTECTED.  SE_SELF_RELATIVE and
# unrelated SACL/owner/group control flags are intentionally excluded.
DACL_CONTROL_MASK = 0x0004 | 0x0008 | 0x0100 | 0x0400 | 0x1000

# Deliberately explicit workspace rights.  These omit WRITE_DAC, WRITE_OWNER,
# ACCESS_SYSTEM_SECURITY, and all privilege-related rights.
WORKSPACE_ACCESS_MASK = (
    0x00000001  # FILE_READ_DATA / FILE_LIST_DIRECTORY
    | 0x00000002  # FILE_WRITE_DATA / FILE_ADD_FILE
    | 0x00000004  # FILE_APPEND_DATA / FILE_ADD_SUBDIRECTORY
    | 0x00000008  # FILE_READ_EA
    | 0x00000010  # FILE_WRITE_EA
    | 0x00000020  # FILE_EXECUTE / FILE_TRAVERSE
    | 0x00000080  # FILE_READ_ATTRIBUTES
    | 0x00000100  # FILE_WRITE_ATTRIBUTES
    | 0x00010000  # DELETE
    | 0x00100000  # SYNCHRONIZE
)


@dataclass(frozen=True)
class DaclState:
    """DACL presence metadata copied from a native security descriptor."""

    present: bool
    defaulted: bool
    empty: bool


@dataclass(frozen=True)
class SecurityDescriptorSnapshot:
    """Immutable, Python-owned copy of a native security descriptor."""

    descriptor: bytes
    dacl: DaclState

    @property
    def descriptor_length(self) -> int:
        return len(self.descriptor)


class TRUSTEE_W(ctypes.Structure):
    _fields_ = [
        ("pMultipleTrustee", ctypes.c_void_p),
        ("MultipleTrusteeOperation", wintypes.DWORD),
        ("TrusteeForm", wintypes.DWORD),
        ("TrusteeType", wintypes.DWORD),
        ("ptstrName", ctypes.c_void_p),
    ]


class EXPLICIT_ACCESS_W(ctypes.Structure):
    _fields_ = [
        ("grfAccessPermissions", wintypes.DWORD),
        ("grfAccessMode", wintypes.DWORD),
        ("grfInheritance", wintypes.DWORD),
        ("Trustee", TRUSTEE_W),
    ]


class ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("AceCount", wintypes.DWORD),
        ("AclBytesInUse", wintypes.DWORD),
        ("AclBytesFree", wintypes.DWORD),
    ]


@dataclass
class OwnedAcl:
    """Ownership of an ACL allocated by SetEntriesInAclW."""

    pointer: ctypes.c_void_p
    _released: bool = False

    def release(self) -> None:
        if self._released:
            return
        if LocalFree is None:
            raise WindowsAclError("LocalFree is unavailable while releasing ACL")
        result = LocalFree(self.pointer)
        if result:
            raise _api_error("LocalFree")
        self._released = True

    def __enter__(self) -> OwnedAcl:
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


@dataclass
class WorkspaceAclGrant:
    """Recorded state after a workspace DACL was applied and verified."""

    workspace: Path
    appcontainer_sid: ctypes.c_void_p
    original: SecurityDescriptorSnapshot
    applied: SecurityDescriptorSnapshot
    access_mask: int
    inheritance: int
    state: str = "applied"
    unresolved_current: SecurityDescriptorSnapshot | None = None
    failure: str | None = None

    def acknowledge_external_restoration(
        self, current: SecurityDescriptorSnapshot
    ) -> None:
        """Resolve a stale grant only after an independently verified restore."""
        if self.state != "conflict":
            raise WindowsAclError("Only a conflicted grant can be externally resolved")
        if compare_security_descriptors(current, self.original) != DescriptorComparison.EQUAL:
            raise WindowsAclError("External restoration does not match the original DACL")
        self.unresolved_current = current
        self.state = "restored"
        self.failure = None


GetNamedSecurityInfoW: _WindowsApiFunction[int] | None = None
GetSecurityDescriptorDacl: _WindowsApiFunction[int] | None = None
IsValidSecurityDescriptor: _WindowsApiFunction[int] | None = None
GetSecurityDescriptorLength: _WindowsApiFunction[int] | None = None
GetSecurityDescriptorControl: _WindowsApiFunction[int] | None = None
IsValidAcl: _WindowsApiFunction[int] | None = None
GetAclInformation: _WindowsApiFunction[int] | None = None
GetAce: _WindowsApiFunction[int] | None = None
EqualSid: _WindowsApiFunction[int] | None = None
IsValidSid: _WindowsApiFunction[int] | None = None
SetEntriesInAclW: _WindowsApiFunction[int] | None = None
SetNamedSecurityInfoW: _WindowsApiFunction[int] | None = None
SetFileSecurityW: _WindowsApiFunction[int] | None = None
LocalFree: _WindowsApiFunction[ctypes.c_void_p] | None = None
GetFileAttributesW: _WindowsApiFunction[int] | None = None


if platform.system() == "Windows":
    _win_dll = cast(Callable[..., ctypes.CDLL], ctypes.__dict__["WinDLL"])
    _advapi32 = _win_dll("advapi32", use_last_error=True)
    _kernel32 = _win_dll("kernel32", use_last_error=True)

    GetNamedSecurityInfoW = cast(_WindowsApiFunction[int], _advapi32.GetNamedSecurityInfoW)
    assert GetNamedSecurityInfoW is not None
    GetNamedSecurityInfoW.restype = wintypes.DWORD
    GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]

    GetSecurityDescriptorDacl = cast(_WindowsApiFunction[int], _advapi32.GetSecurityDescriptorDacl)
    assert GetSecurityDescriptorDacl is not None
    GetSecurityDescriptorDacl.restype = wintypes.BOOL
    GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]

    IsValidSecurityDescriptor = cast(_WindowsApiFunction[int], _advapi32.IsValidSecurityDescriptor)
    assert IsValidSecurityDescriptor is not None
    IsValidSecurityDescriptor.restype = wintypes.BOOL
    IsValidSecurityDescriptor.argtypes = [ctypes.c_void_p]

    GetSecurityDescriptorLength = cast(
        _WindowsApiFunction[int], _advapi32.GetSecurityDescriptorLength
    )
    assert GetSecurityDescriptorLength is not None
    GetSecurityDescriptorLength.restype = wintypes.DWORD
    GetSecurityDescriptorLength.argtypes = [ctypes.c_void_p]
    GetSecurityDescriptorControl = cast(
        _WindowsApiFunction[int], _advapi32.GetSecurityDescriptorControl
    )
    assert GetSecurityDescriptorControl is not None
    GetSecurityDescriptorControl.restype = wintypes.BOOL
    GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD)
    ]

    IsValidAcl = cast(_WindowsApiFunction[int], _advapi32.IsValidAcl)
    assert IsValidAcl is not None
    IsValidAcl.restype = wintypes.BOOL
    IsValidAcl.argtypes = [ctypes.c_void_p]

    GetAclInformation = cast(_WindowsApiFunction[int], _advapi32.GetAclInformation)
    assert GetAclInformation is not None
    GetAclInformation.restype = wintypes.BOOL
    GetAclInformation.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    GetAce = cast(_WindowsApiFunction[int], _advapi32.GetAce)
    assert GetAce is not None
    GetAce.restype = wintypes.BOOL
    GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    EqualSid = cast(_WindowsApiFunction[int], _advapi32.EqualSid)
    assert EqualSid is not None
    EqualSid.restype = wintypes.BOOL
    EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

    IsValidSid = cast(_WindowsApiFunction[int], _advapi32.IsValidSid)
    assert IsValidSid is not None
    IsValidSid.restype = wintypes.BOOL
    IsValidSid.argtypes = [ctypes.c_void_p]

    SetEntriesInAclW = cast(_WindowsApiFunction[int], _advapi32.SetEntriesInAclW)
    assert SetEntriesInAclW is not None
    SetEntriesInAclW.restype = wintypes.DWORD
    SetEntriesInAclW.argtypes = [
        wintypes.DWORD, ctypes.POINTER(EXPLICIT_ACCESS_W), ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]

    SetNamedSecurityInfoW = cast(_WindowsApiFunction[int], _advapi32.SetNamedSecurityInfoW)
    assert SetNamedSecurityInfoW is not None
    SetNamedSecurityInfoW.restype = wintypes.DWORD
    SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]

    SetFileSecurityW = cast(_WindowsApiFunction[int], _advapi32.SetFileSecurityW)
    assert SetFileSecurityW is not None
    SetFileSecurityW.restype = wintypes.BOOL
    SetFileSecurityW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p,
    ]

    LocalFree = cast(_WindowsApiFunction[ctypes.c_void_p], _kernel32.LocalFree)
    assert LocalFree is not None
    LocalFree.restype = ctypes.c_void_p
    LocalFree.argtypes = [ctypes.c_void_p]
    GetFileAttributesW = cast(_WindowsApiFunction[int], _kernel32.GetFileAttributesW)
    assert GetFileAttributesW is not None
    GetFileAttributesW.restype = wintypes.DWORD
    GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
else:
    pass


def _last_error() -> int:
    return int(getattr(ctypes, "get_last_error", lambda: 0)())


def _require_windows() -> None:
    if platform.system() != "Windows":
        raise WindowsAclError("Windows ACL operations require Windows")


def _api_error(operation: str, code: int | None = None) -> WindowsAclError:
    error = _last_error() if code is None else code
    return WindowsAclError(f"{operation} failed (Win32 error {error})")


def _dacl_control_flags(control: int) -> int:
    return control & DACL_CONTROL_MASK


def get_security_descriptor_dacl(descriptor: ctypes.c_void_p) -> DaclState:
    """Read DACL presence from a valid native descriptor without retaining pointers."""
    _require_windows()
    if GetSecurityDescriptorDacl is None:
        raise WindowsAclError("Windows security APIs are unavailable")
    present = wintypes.BOOL()
    dacl = ctypes.c_void_p()
    defaulted = wintypes.BOOL()
    if not GetSecurityDescriptorDacl(
        descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
    ):
        raise _api_error("GetSecurityDescriptorDacl")
    if not present.value:
        return DaclState(present=False, defaulted=bool(defaulted.value), empty=False)
    if not dacl.value:
        return DaclState(present=True, defaulted=bool(defaulted.value), empty=True)
    if IsValidAcl is None or not IsValidAcl(dacl):
        raise _api_error("IsValidAcl")
    # An ACL header's AclSize is the first WORD.  Reading this field is safe
    # only after IsValidAcl accepted the pointer.
    acl_bytes = ctypes.cast(dacl, ctypes.POINTER(ctypes.c_ubyte * 4)).contents
    acl_size = int.from_bytes(bytes(acl_bytes[2:4]), "little")
    return DaclState(
        present=True,
        defaulted=bool(defaulted.value),
        empty=acl_size == 8,  # ACL header size with zero ACEs.
    )


def read_security_descriptor(path: str | Path) -> SecurityDescriptorSnapshot:
    """Read and copy a file/directory security descriptor, then free its allocation."""
    _require_windows()
    if GetNamedSecurityInfoW is None or LocalFree is None:
        raise WindowsAclError("Windows security APIs are unavailable")

    descriptor = ctypes.c_void_p()
    owner = ctypes.c_void_p()
    group = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    sacl = ctypes.c_void_p()
    error = GetNamedSecurityInfoW(
        str(path), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
        ctypes.byref(owner), ctypes.byref(group), ctypes.byref(dacl),
        ctypes.byref(sacl), ctypes.byref(descriptor),
    )
    if error != ERROR_SUCCESS:
        raise _api_error("GetNamedSecurityInfoW", int(error))
    if not descriptor.value:
        raise WindowsAclError("GetNamedSecurityInfoW returned a null security descriptor")

    try:
        if IsValidSecurityDescriptor is None or not IsValidSecurityDescriptor(descriptor):
            raise WindowsAclError("GetNamedSecurityInfoW returned an invalid security descriptor")
        if GetSecurityDescriptorLength is None:
            raise WindowsAclError("GetSecurityDescriptorLength is unavailable")
        length = int(GetSecurityDescriptorLength(descriptor))
        if length <= 0:
            raise WindowsAclError("GetSecurityDescriptorLength returned an invalid length")
        copied = ctypes.string_at(descriptor, length)
        dacl_state = get_security_descriptor_dacl(descriptor)
        return SecurityDescriptorSnapshot(descriptor=copied, dacl=dacl_state)
    finally:
        if LocalFree(descriptor):
            raise _api_error("LocalFree")


def construct_derived_acl(
    snapshot: SecurityDescriptorSnapshot, appcontainer_sid: ctypes.c_void_p | int
) -> OwnedAcl:
    """Construct an owned DACL preserving the snapshot and granting workspace rights.

    The returned ACL is allocated by Windows and must be released with
    ``OwnedAcl.release()``.  This function never applies the ACL to a file.
    """
    _require_windows()
    if SetEntriesInAclW is None or IsValidSid is None or IsValidAcl is None:
        raise WindowsAclError("Windows ACL construction APIs are unavailable")
    if not snapshot.dacl.present:
        raise WindowsAclError("Cannot derive an ACL from an absent DACL")
    if WORKSPACE_ACCESS_MASK & 0x00040000 or WORKSPACE_ACCESS_MASK & 0x00080000:
        raise WindowsAclError("Workspace access mask contains forbidden security rights")

    sid_pointer = (
        appcontainer_sid
        if isinstance(appcontainer_sid, ctypes.c_void_p)
        else ctypes.c_void_p(appcontainer_sid)
    )
    if not sid_pointer.value or not IsValidSid(sid_pointer):
        raise WindowsAclError("Invalid AppContainer SID")

    descriptor_buffer = ctypes.create_string_buffer(snapshot.descriptor)
    present = wintypes.BOOL()
    original_dacl = ctypes.c_void_p()
    defaulted = wintypes.BOOL()
    if GetSecurityDescriptorDacl is None or not GetSecurityDescriptorDacl(
        ctypes.cast(descriptor_buffer, ctypes.c_void_p),
        ctypes.byref(present), ctypes.byref(original_dacl), ctypes.byref(defaulted),
    ):
        raise _api_error("GetSecurityDescriptorDacl")
    if not present.value:
        raise WindowsAclError("Snapshot DACL became absent")
    if original_dacl.value and not IsValidAcl(original_dacl):
        raise WindowsAclError("Snapshot DACL is invalid")

    entry = EXPLICIT_ACCESS_W(
        grfAccessPermissions=WORKSPACE_ACCESS_MASK,
        grfAccessMode=GRANT_ACCESS,
        grfInheritance=OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE,
        Trustee=TRUSTEE_W(
            pMultipleTrustee=None,
            MultipleTrusteeOperation=NO_MULTIPLE_TRUSTEE,
            TrusteeForm=TRUSTEE_IS_SID,
            TrusteeType=TRUSTEE_IS_UNKNOWN,
            ptstrName=sid_pointer,
        ),
    )
    result = ctypes.c_void_p()
    error = SetEntriesInAclW(1, ctypes.byref(entry), original_dacl, ctypes.byref(result))
    if error != ERROR_SUCCESS:
        raise _api_error("SetEntriesInAclW", int(error))
    if not result.value:
        raise WindowsAclError("SetEntriesInAclW returned a null ACL")
    owned = OwnedAcl(result)
    if not IsValidAcl(result):
        try:
            owned.release()
        except Exception as cleanup_error:
            raise WindowsAclError(
                f"SetEntriesInAclW returned an invalid ACL; cleanup failed: {cleanup_error}"
            ) from cleanup_error
        raise WindowsAclError("SetEntriesInAclW returned an invalid ACL")
    return owned


def _validated_workspace(path: str | Path) -> Path:
    candidate = Path(path)
    try:
        raw_stat = os.lstat(candidate)
    except OSError as exc:
        raise WindowsAclError(f"Workspace cannot be inspected: {path}") from exc
    attributes = None
    if GetFileAttributesW is not None:
        attributes = int(GetFileAttributesW(str(candidate)))
        if attributes == INVALID_FILE_ATTRIBUTES:
            raise WindowsAclError(
                f"Workspace attributes could not be read for {path} "
                f"(attributes=0x{attributes:08X})"
            )
    if stat.S_ISLNK(raw_stat.st_mode) or (
        attributes is not None and attributes & FILE_ATTRIBUTE_REPARSE_POINT
    ):
        rendered_attributes = (
            f"0x{attributes:08X}" if attributes is not None else "unavailable"
        )
        raise WindowsAclError(
            f"Reparse-point workspace is unsupported: {path} "
            f"(attributes={rendered_attributes})"
        )
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise WindowsAclError(f"Workspace cannot be resolved: {path}") from exc
    if not resolved.is_dir() or resolved == Path(resolved.anchor):
        raise WindowsAclError("Workspace must be a non-root directory")
    return resolved


def _semantic_descriptor(snapshot: SecurityDescriptorSnapshot) -> object | None:
    """Return DACL semantics, not complete security-descriptor equivalence.

    The result preserves DACL presence/defaulting, DACL protection/inheritance
    control flags, and complete ACE bytes in their original order. Serialization
    details such as SE_SELF_RELATIVE and owner/group/SACL data are excluded.
    ``None`` means the native semantic inspection could not be completed.
    """
    if GetSecurityDescriptorDacl is None or GetAclInformation is None or GetAce is None:
        return None
    buffer = ctypes.create_string_buffer(snapshot.descriptor)
    present = wintypes.BOOL()
    dacl = ctypes.c_void_p()
    defaulted = wintypes.BOOL()
    if not GetSecurityDescriptorDacl(
        buffer, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
    ):
        return None
    control = wintypes.WORD()
    revision = wintypes.DWORD()
    if GetSecurityDescriptorControl is None or not GetSecurityDescriptorControl(
        buffer, ctypes.byref(control), ctypes.byref(revision)
    ):
        return None
    dacl_control = _dacl_control_flags(int(control.value))
    if not present.value:
        return (False, bool(defaulted.value), dacl_control, ())
    if not dacl.value:
        return (True, bool(defaulted.value), dacl_control, ())
    info = ACL_SIZE_INFORMATION()
    if not GetAclInformation(dacl, ctypes.byref(info), ctypes.sizeof(info), 2):
        return None
    aces: list[bytes] = []
    for index in range(info.AceCount):
        ace = ctypes.c_void_p()
        if not GetAce(dacl, index, ctypes.byref(ace)) or not ace.value:
            return None
        ace_header = ctypes.string_at(ace, 4)
        ace_size = int.from_bytes(ace_header[2:4], "little")
        aces.append(ctypes.string_at(ace, ace_size))
    return (
        True,
        bool(defaulted.value),
        dacl_control,
        tuple(aces),
    )


def compare_security_descriptors(
    left: SecurityDescriptorSnapshot, right: SecurityDescriptorSnapshot
) -> DescriptorComparison:
    """Compare DACL security semantics while ignoring serialization details."""
    left_semantic = _semantic_descriptor(left)
    right_semantic = _semantic_descriptor(right)
    if left_semantic is None or right_semantic is None:
        return DescriptorComparison.UNABLE_TO_COMPARE
    return (
        DescriptorComparison.EQUAL
        if left_semantic == right_semantic
        else DescriptorComparison.DIFFERENT
    )


def _describe_semantic_difference(
    left: SecurityDescriptorSnapshot, right: SecurityDescriptorSnapshot
) -> str:
    """Describe strict DACL semantic differences for native failure diagnostics."""
    left_semantic = _semantic_descriptor(left)
    right_semantic = _semantic_descriptor(right)
    if left_semantic is None or right_semantic is None:
        return "semantic inspection unavailable"
    differences: list[str] = []
    semantic_type = tuple[bool, bool, int, tuple[bytes, ...]]
    left_present, left_defaulted, left_control, left_aces = cast(semantic_type, left_semantic)
    right_present, right_defaulted, right_control, right_aces = cast(
        semantic_type, right_semantic
    )
    if left_present != right_present:
        differences.append(f"DACL presence {left_present!r} != {right_present!r}")
    if left_defaulted != right_defaulted:
        differences.append(f"DACL defaulted {left_defaulted!r} != {right_defaulted!r}")
    if left_control != right_control:
        differences.append(
            f"DACL control flags 0x{left_control:04X} != 0x{right_control:04X}"
        )
    if len(left_aces) != len(right_aces):
        differences.append(f"ACE count {len(left_aces)} != {len(right_aces)}")
    for index, (left_ace, right_ace) in enumerate(zip(left_aces, right_aces)):  # noqa: B905
        if left_ace != right_ace:
            differences.append(
                f"ACE {index} differs: {left_ace.hex()} != {right_ace.hex()}"
            )
    if not differences:
        differences.append("unknown semantic difference")
    return "; ".join(differences)


def _verify_expected_ace(
    snapshot: SecurityDescriptorSnapshot,
    appcontainer_sid: ctypes.c_void_p,
    access_mask: int,
    inheritance: int,
) -> bool:
    """Verify the grant marker through the ACL representation.

    The full ACE walk is intentionally isolated here so it can be replaced by
    native integration tests without changing mutation or ownership code.
    """
    if not snapshot.dacl.present or GetSecurityDescriptorDacl is None:
        return False
    buffer = ctypes.create_string_buffer(snapshot.descriptor)
    present = wintypes.BOOL()
    dacl = ctypes.c_void_p()
    defaulted = wintypes.BOOL()
    if not GetSecurityDescriptorDacl(
        buffer, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
    ):
        return False
    if not dacl.value or GetAclInformation is None or GetAce is None or EqualSid is None:
        return False
    info = ACL_SIZE_INFORMATION()
    if not GetAclInformation(dacl, ctypes.byref(info), ctypes.sizeof(info), 2):
        return False
    for index in range(info.AceCount):
        ace = ctypes.c_void_p()
        if not GetAce(dacl, index, ctypes.byref(ace)) or not ace.value:
            return False
        raw = ctypes.string_at(ace, 8)
        if raw[0] != 0:  # ACCESS_ALLOWED_ACE_TYPE
            continue
        flags = raw[1]
        mask = int.from_bytes(raw[4:8], "little")
        sid = ctypes.c_void_p(ace.value + 8)
        if mask == access_mask and flags == inheritance and EqualSid(sid, appcontainer_sid):
            return True
    return False


def grant_workspace_access(
    workspace: str | Path, appcontainer_sid: ctypes.c_void_p | int
) -> WorkspaceAclGrant:
    """Apply and verify one AppContainer DACL grant on one canonical directory."""
    _require_windows()
    if SetNamedSecurityInfoW is None or IsValidSid is None:
        raise WindowsAclError("Windows ACL application APIs are unavailable")
    target = _validated_workspace(workspace)
    sid = (
        appcontainer_sid
        if isinstance(appcontainer_sid, ctypes.c_void_p)
        else ctypes.c_void_p(appcontainer_sid)
    )
    if not sid.value or not IsValidSid(sid):
        raise WindowsAclError("Invalid AppContainer SID")

    original = read_security_descriptor(target)
    derived: OwnedAcl | None = None
    try:
        derived = construct_derived_acl(original, sid)
        error = SetNamedSecurityInfoW(
            str(target), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
            None, None, derived.pointer, None,
        )
        if error != ERROR_SUCCESS:
            raise WindowsAclError(
                f"SetNamedSecurityInfoW failed (Win32 error {error})",
                mutation_uncertain=True,
            )
    finally:
        if derived is not None:
            derived.release()

    try:
        applied = read_security_descriptor(target)
        if not _verify_expected_ace(
            applied, sid, WORKSPACE_ACCESS_MASK, OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
        ):
            raise WindowsAclError(
                "Applied workspace ACL failed post-application verification",
                mutation_uncertain=True,
            )
    except WindowsAclError:
        raise
    except Exception as exc:
        raise WindowsAclError(
            f"Unable to verify applied workspace ACL: {exc}", mutation_uncertain=True
        ) from exc
    return WorkspaceAclGrant(
        workspace=target,
        appcontainer_sid=sid,
        original=original,
        applied=applied,
        access_mask=WORKSPACE_ACCESS_MASK,
        inheritance=OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE,
    )


def _snapshot_dacl(
    snapshot: SecurityDescriptorSnapshot,
) -> tuple[ctypes.Array[ctypes.c_char], ctypes.c_void_p]:
    """Return a pointer into a temporary Python-owned descriptor buffer."""
    buffer = ctypes.create_string_buffer(snapshot.descriptor)
    present = wintypes.BOOL()
    dacl = ctypes.c_void_p()
    defaulted = wintypes.BOOL()
    if GetSecurityDescriptorDacl is None or not GetSecurityDescriptorDacl(
        buffer, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
    ):
        raise WindowsAclError("GetSecurityDescriptorDacl failed while restoring ACL")
    if not present.value:
        raise WindowsAclError("Original workspace descriptor has no DACL")
    return buffer, dacl


def restore_workspace_access(grant: WorkspaceAclGrant) -> None:
    """Restore a grant's original DACL only if its applied state is unchanged."""
    _require_windows()
    if not isinstance(grant, WorkspaceAclGrant):
        raise WindowsAclError("Invalid workspace ACL grant")
    if grant.state == "restored":
        return
    if grant.state != "applied":
        raise WindowsAclError(f"Workspace ACL grant is not restorable (state={grant.state})")
    if SetFileSecurityW is None:
        raise WindowsAclError("SetFileSecurityW is unavailable")

    try:
        current = read_security_descriptor(grant.workspace)
    except Exception as exc:
        grant.state = "failed"
        grant.failure = f"Unable to read current workspace ACL: {exc}"
        raise WindowsAclError(grant.failure) from exc
    grant.unresolved_current = current
    comparison = compare_security_descriptors(current, grant.applied)
    if comparison == DescriptorComparison.UNABLE_TO_COMPARE:
        grant.state = "failed"
        grant.failure = "Unable to semantically compare current and applied workspace ACLs"
        raise WindowsAclError(grant.failure, mutation_uncertain=True)
    if comparison == DescriptorComparison.DIFFERENT:
        grant.state = "conflict"
        grant.failure = "Workspace ACL changed concurrently; restoration refused"
        raise WindowsAclError(grant.failure)

    grant.state = "restoring"
    try:
        # SetFileSecurityW consumes the complete self-relative descriptor. Keep
        # the Python-owned buffer alive through the native call.
        original_buffer = ctypes.create_string_buffer(grant.original.descriptor)
        if not SetFileSecurityW(
            str(grant.workspace), DACL_SECURITY_INFORMATION, original_buffer
        ):
            error = _last_error()
            raise WindowsAclError(
                f"SetFileSecurityW restoration failed (Win32 error {error})",
                mutation_uncertain=True,
            )
        restored = read_security_descriptor(grant.workspace)
        grant.unresolved_current = restored
        comparison = compare_security_descriptors(restored, grant.original)
        if comparison != DescriptorComparison.EQUAL:
            raise WindowsAclError(
                "Workspace ACL restoration failed post-application verification "
                f"({comparison.value}): "
                f"{_describe_semantic_difference(restored, grant.original)}",
                mutation_uncertain=True,
            )
        grant.state = "restored"
        grant.failure = None
    except Exception as exc:
        grant.state = "failed"
        grant.failure = str(exc)
        if isinstance(exc, WindowsAclError):
            raise
        raise WindowsAclError(grant.failure, mutation_uncertain=True) from exc
