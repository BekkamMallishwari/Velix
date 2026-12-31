import contextlib
import ctypes
import os
import platform
import subprocess
import threading
import time
import typing
import uuid
from ctypes import wintypes
from dataclasses import dataclass

from velix_agent.capabilities import CapabilityStatus
from velix_agent.core.logging import get_logger
from velix_agent.sandbox.backends.base import SandboxBackend
from velix_agent.sandbox.policy import SandboxCapabilities, SandboxPolicy
from velix_agent.sandbox.result import (
    OUTPUT_TRUNCATION_MARKER,
    SandboxError,
    SandboxResult,
)

logger = get_logger("sandbox.windows")


class _WinDLLFactory(typing.Protocol):
    def __call__(self, name: str, *, use_last_error: bool = False) -> ctypes.CDLL: ...

# Define Win32 API structs and constants
class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
        ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.POINTER(wintypes.ULONG)),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", wintypes.LARGE_INTEGER),
        ("TotalKernelTime", wintypes.LARGE_INTEGER),
        ("ThisPeriodTotalUserTime", wintypes.LARGE_INTEGER),
        ("ThisPeriodTotalKernelTime", wintypes.LARGE_INTEGER),
        ("TotalPageFaultCount", wintypes.DWORD),
        ("TotalProcesses", wintypes.DWORD),
        ("ActiveProcesses", wintypes.DWORD),
        ("TotalTerminatedProcesses", wintypes.DWORD),
    ]


# Constants
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x0008
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x0100
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x0200

JobObjectExtendedLimitInformation = 9
JobObjectBasicAccountingInformation = 1
CREATE_SUSPENDED = 0x00000004
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
ERROR_INSUFFICIENT_BUFFER = 122
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
WAIT_FAILED = 0xFFFFFFFF
TOKEN_QUERY = 0x0008
TokenIsAppContainer = 29
TokenAppContainerSid = 31


class SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.c_void_p),
        ("CapabilityCount", wintypes.DWORD),
        ("Reserved", wintypes.DWORD),
    ]


class TOKEN_APPCONTAINER_INFORMATION(ctypes.Structure):
    """TOKEN_APPCONTAINER_INFORMATION (TokenAppContainerSid)."""

    _fields_ = [("TokenAppContainer", ctypes.c_void_p)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]

if platform.system() == "Windows":
    _windll = typing.cast(_WinDLLFactory, ctypes.WinDLL)  # type: ignore[attr-defined]
    kernel32 = _windll("kernel32", use_last_error=True)
    ntdll = _windll("ntdll", use_last_error=True)

    CreateJobObjectW = kernel32.CreateJobObjectW
    CreateJobObjectW.restype = wintypes.HANDLE
    CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]

    SetInformationJobObject = kernel32.SetInformationJobObject
    SetInformationJobObject.restype = wintypes.BOOL
    SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    QueryInformationJobObject = kernel32.QueryInformationJobObject
    QueryInformationJobObject.restype = wintypes.BOOL
    QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]

    AssignProcessToJobObject = kernel32.AssignProcessToJobObject
    AssignProcessToJobObject.restype = wintypes.BOOL
    AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

    TerminateJobObject = kernel32.TerminateJobObject
    TerminateJobObject.restype = wintypes.BOOL
    TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]

    CloseHandle = kernel32.CloseHandle
    CloseHandle.restype = wintypes.BOOL
    CloseHandle.argtypes = [wintypes.HANDLE]
    TerminateProcess = kernel32.TerminateProcess
    TerminateProcess.restype = wintypes.BOOL
    TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    WaitForSingleObject = kernel32.WaitForSingleObject
    WaitForSingleObject.restype = wintypes.DWORD
    WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]

    NtResumeProcess = ntdll.NtResumeProcess
    NtResumeProcess.restype = ctypes.c_long
    NtResumeProcess.argtypes = [wintypes.HANDLE]

    userenv = _windll("userenv", use_last_error=True)
    CreateAppContainerProfile = userenv.CreateAppContainerProfile
    CreateAppContainerProfile.restype = wintypes.LONG
    CreateAppContainerProfile.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
    ]
    DeleteAppContainerProfile = userenv.DeleteAppContainerProfile
    DeleteAppContainerProfile.restype = wintypes.LONG
    DeleteAppContainerProfile.argtypes = [wintypes.LPCWSTR]

    advapi32 = _windll("advapi32", use_last_error=True)
    OpenProcessToken = advapi32.OpenProcessToken
    OpenProcessToken.restype = wintypes.BOOL
    OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    GetTokenInformation = advapi32.GetTokenInformation
    GetTokenInformation.restype = wintypes.BOOL
    GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    CloseHandle = kernel32.CloseHandle
    CloseHandle.restype = wintypes.BOOL
    CloseHandle.argtypes = [wintypes.HANDLE]
    InitializeProcThreadAttributeList = kernel32.InitializeProcThreadAttributeList
    UpdateProcThreadAttribute = kernel32.UpdateProcThreadAttribute
    DeleteProcThreadAttributeList = kernel32.DeleteProcThreadAttributeList
    CreateProcessW = kernel32.CreateProcessW
    CreateProcessW.restype = wintypes.BOOL
    CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(STARTUPINFOW),
        ctypes.POINTER(PROCESS_INFORMATION),
    ]
    FreeSid = advapi32.FreeSid
    FreeSid.argtypes = [ctypes.c_void_p]
    FreeSid.restype = ctypes.c_void_p
    EqualSid = advapi32.EqualSid
    EqualSid.restype = wintypes.BOOL
    EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    InitializeProcThreadAttributeList.restype = wintypes.BOOL
    InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)
    ]
    UpdateProcThreadAttribute.restype = wintypes.BOOL
    UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    DeleteProcThreadAttributeList.restype = None
    DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
else:
    CreateJobObjectW = None  # type: ignore[assignment]
    SetInformationJobObject = None  # type: ignore[assignment]
    QueryInformationJobObject = None  # type: ignore[assignment]
    AssignProcessToJobObject = None  # type: ignore[assignment]
    TerminateJobObject = None  # type: ignore[assignment]
    CloseHandle = None  # type: ignore[assignment]
    TerminateProcess = None  # type: ignore[assignment]
    WaitForSingleObject = None  # type: ignore[assignment]
    NtResumeProcess = None  # type: ignore[assignment]
    CreateAppContainerProfile = None  # type: ignore[assignment]
    DeleteAppContainerProfile = None  # type: ignore[assignment]
    OpenProcessToken = None  # type: ignore[assignment]
    GetTokenInformation = None  # type: ignore[assignment]
    InitializeProcThreadAttributeList = None  # type: ignore[assignment]
    UpdateProcThreadAttribute = None  # type: ignore[assignment]
    DeleteProcThreadAttributeList = None  # type: ignore[assignment]
    CreateProcessW = None  # type: ignore[assignment]
    FreeSid = None  # type: ignore[assignment]
    EqualSid = None  # type: ignore[assignment]


@dataclass
class AppContainerLaunch:
    profile_name: str
    appcontainer_sid: ctypes.c_void_p
    process: PROCESS_INFORMATION
    attribute_buffer: ctypes.Array[ctypes.c_byte]
    startup_info: STARTUPINFOEXW
    attribute_list_owned: bool = True
    sid_owned: bool = True
    process_handle_owned: bool = True
    thread_handle_owned: bool = True
    profile_owned: bool = True

    def cleanup(self, terminate: bool = False) -> None:
        """Idempotently clean native resources and report all cleanup failures."""
        if platform.system() != "Windows":
            return
        errors: list[str] = []
        process_terminated = not terminate
        if self.process_handle_owned and self.process.hProcess and not terminate:
            wait_result = WaitForSingleObject(self.process.hProcess, 0)
            if wait_result != WAIT_OBJECT_0:
                raise SandboxError(
                    "AppContainer process is still alive; use cleanup(terminate=True) "
                    "and wait for termination before closing the launch"
                )
            process_terminated = True
        if terminate and self.process_handle_owned and self.process.hProcess:
            if not TerminateProcess(self.process.hProcess, 1):
                errors.append(str(_win32_error("TerminateProcess")))
            wait_result = WaitForSingleObject(self.process.hProcess, 5000)
            if wait_result != WAIT_OBJECT_0:
                wait_error = _last_error()
                errors.append(
                    f"WaitForSingleObject failed or timed out ({wait_result}, "
                    f"Win32 error {wait_error})"
                )
            else:
                process_terminated = True
        if self.attribute_list_owned and self.startup_info.lpAttributeList:
            DeleteProcThreadAttributeList(self.startup_info.lpAttributeList)
            self.attribute_list_owned = False
        if self.thread_handle_owned and self.process.hThread:
            if CloseHandle(self.process.hThread):
                self.thread_handle_owned = False
            else:
                errors.append(str(_win32_error("CloseHandle(thread)")))
        if process_terminated and self.process_handle_owned and self.process.hProcess:
            if CloseHandle(self.process.hProcess):
                self.process_handle_owned = False
            else:
                errors.append(str(_win32_error("CloseHandle(process)")))
        if self.sid_owned and self.appcontainer_sid:
            if FreeSid(self.appcontainer_sid):
                error = _last_error()
                errors.append(f"FreeSid failed (Win32 error {error})")
            else:
                self.sid_owned = False
                self.appcontainer_sid = ctypes.c_void_p()
        if self.profile_owned and process_terminated:
            if DeleteAppContainerProfile(self.profile_name) != 0:
                errors.append(str(_win32_error("DeleteAppContainerProfile")))
            else:
                self.profile_owned = False
        if errors:
            raise SandboxError("AppContainer cleanup failed: " + "; ".join(errors))

    def close(self) -> None:
        """Clean up a launch that is already known to be terminated."""
        self.cleanup(terminate=False)


def _win32_error(operation: str) -> SandboxError:
    return SandboxError(f"{operation} failed (Win32 error {_last_error()})")


def _last_error() -> int:
    return int(getattr(ctypes, "get_last_error", lambda: 0)())


def _sid_release(sid: ctypes.c_void_p) -> None:
    """Release a SID returned by CreateAppContainerProfile (the API requires FreeSid)."""
    if FreeSid(sid):
        raise SandboxError(f"FreeSid failed (Win32 error {_last_error()})")
    # FreeSid returns NULL on success.  Clear the owner immediately so callers
    # cannot accidentally pass the released address to FreeSid a second time.
    sid.value = None


class WindowsSandboxBackend(SandboxBackend):
    """
    Tier 1 Native Windows Job Object Backend.
    Uses Win32 Job Objects to enforce resource limits and cleanup process trees.
    Does NOT provide filesystem or network isolation.
    Requires NO Administrator privileges.
    """

    MAX_OUTPUT_BYTES = 50_000

    @staticmethod
    def launch_appcontainer_suspended(command: list[str], cwd: str) -> AppContainerLaunch:
        """Launch a suspended process with an AppContainer token.

        This is a prototype-only primitive. It deliberately does not alter ACLs,
        join a Job Object, or advertise filesystem isolation. Callers must close
        the returned native handles and delete the profile.
        """
        if platform.system() != "Windows":
            raise SandboxError("AppContainer prototype requires Windows.")
        if not command or not cwd:
            raise SandboxError("AppContainer prototype requires a command and cwd.")

        profile_name = f"VelixAgent.Prototype.{uuid.uuid4()}"
        sid = ctypes.c_void_p()
        hr = CreateAppContainerProfile(
            profile_name, profile_name, "VelixAgent prototype", None, 0, ctypes.byref(sid)
        )
        if hr != 0 or not sid.value:
            if sid.value:
                with contextlib.suppress(Exception):
                    _sid_release(sid)
            raise SandboxError(f"CreateAppContainerProfile failed (HRESULT {hr})")

        attribute_buffer: ctypes.Array[ctypes.c_byte] | None = None
        startup = STARTUPINFOEXW()
        process_info = PROCESS_INFORMATION()
        launch: AppContainerLaunch | None = None
        attribute_list_initialized = False
        try:
            startup.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
            required = ctypes.c_size_t(0)
            InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(required))
            size_error = _last_error()
            if required.value == 0 or size_error != ERROR_INSUFFICIENT_BUFFER:
                raise SandboxError(
                    "InitializeProcThreadAttributeList(size) failed "
                    f"(Win32 error {size_error})"
                )
            attribute_buffer = (ctypes.c_byte * required.value)()
            startup.lpAttributeList = ctypes.cast(attribute_buffer, ctypes.c_void_p)
            if not InitializeProcThreadAttributeList(
                startup.lpAttributeList, 1, 0, ctypes.byref(required)
            ):
                raise _win32_error("InitializeProcThreadAttributeList")
            attribute_list_initialized = True

            security = SECURITY_CAPABILITIES(AppContainerSid=sid.value)
            if not UpdateProcThreadAttribute(
                startup.lpAttributeList,
                0,
                PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                ctypes.byref(security),
                ctypes.sizeof(security),
                None,
                None,
            ):
                raise _win32_error("UpdateProcThreadAttribute")

            command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
            if not CreateProcessW(
                None,
                command_line,
                None,
                None,
                False,
                CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT,
                None,
                cwd,
                ctypes.byref(startup.StartupInfo),
                ctypes.byref(process_info),
            ):
                raise _win32_error("CreateProcessW(AppContainer)")

            launch = AppContainerLaunch(
                profile_name, sid, process_info, attribute_buffer, startup
            )
            sid = ctypes.c_void_p()
            if not WindowsSandboxBackend.verify_appcontainer_identity(
                launch.process.hProcess, launch.appcontainer_sid
            ):
                raise SandboxError(
                    "Created process did not match the expected AppContainer identity"
                )
            return launch
        except Exception:
            if launch is not None:
                try:
                    launch.cleanup(terminate=True)
                except SandboxError as cleanup_error:
                    raise SandboxError(
                        f"AppContainer initialization failed; {cleanup_error}"
                    ) from cleanup_error
                raise
            if attribute_list_initialized and startup.lpAttributeList:
                with contextlib.suppress(Exception):
                    DeleteProcThreadAttributeList(startup.lpAttributeList)
            for handle in (process_info.hThread, process_info.hProcess):
                if handle:
                    with contextlib.suppress(Exception):
                        CloseHandle(handle)
            if sid.value:
                with contextlib.suppress(Exception):
                    _sid_release(sid)
            with contextlib.suppress(Exception):
                DeleteAppContainerProfile(profile_name)
            raise

    @staticmethod
    def verify_appcontainer_identity(
        process_handle: wintypes.HANDLE, expected_sid: ctypes.c_void_p
    ) -> bool:
        """Verify the process token is an AppContainer with a non-null package SID."""
        if platform.system() != "Windows":
            raise SandboxError("AppContainer identity verification requires Windows.")
        token = wintypes.HANDLE()
        if not OpenProcessToken(process_handle, TOKEN_QUERY, ctypes.byref(token)):
            raise _win32_error("OpenProcessToken")
        try:
            is_appcontainer = wintypes.DWORD()
            returned = wintypes.DWORD()
            if not GetTokenInformation(
                token, TokenIsAppContainer, ctypes.byref(is_appcontainer),
                ctypes.sizeof(is_appcontainer), ctypes.byref(returned)
            ):
                raise _win32_error("GetTokenInformation(TokenIsAppContainer)")
            # TokenAppContainerSid uses the normal GetTokenInformation two-call
            # contract.  The returned structure contains a pointer to a SID;
            # the buffer itself must still be kept alive through EqualSid.
            required_size = wintypes.DWORD()
            if GetTokenInformation(
                token, TokenAppContainerSid, None, 0, ctypes.byref(required_size)
            ):
                raise SandboxError(
                    "GetTokenInformation(TokenAppContainerSid) unexpectedly succeeded "
                    "without an output buffer"
                )
            if _last_error() != ERROR_INSUFFICIENT_BUFFER or not required_size.value:
                raise _win32_error("GetTokenInformation(TokenAppContainerSid) size query")

            # ctypes allocates this storage with native allocator alignment;
            # casting it to the documented structure keeps the pointer field
            # correctly typed while retaining the buffer's lifetime locally.
            appcontainer_buffer = ctypes.create_string_buffer(required_size.value)
            appcontainer_info = ctypes.cast(
                appcontainer_buffer, ctypes.POINTER(TOKEN_APPCONTAINER_INFORMATION)
            )
            if not GetTokenInformation(
                token, TokenAppContainerSid, appcontainer_buffer,
                required_size.value, ctypes.byref(returned)
            ):
                raise _win32_error("GetTokenInformation(TokenAppContainerSid)")
            if returned.value < ctypes.sizeof(TOKEN_APPCONTAINER_INFORMATION):
                raise SandboxError(
                    "GetTokenInformation(TokenAppContainerSid) returned a short buffer"
                )
            return bool(is_appcontainer.value) and bool(
                appcontainer_info.contents.TokenAppContainer
            ) and bool(
                EqualSid(
                    appcontainer_info.contents.TokenAppContainer,
                    expected_sid,
                )
            )
        finally:
            CloseHandle(token)

    @classmethod
    def get_capabilities(cls) -> SandboxCapabilities:
        return SandboxCapabilities(
            filesystem_isolation=CapabilityStatus.UNSUPPORTED,  # Requires AppContainer
            network_isolation=CapabilityStatus.UNSUPPORTED,  # Requires AppContainer
            # CPU rate control is complex, relying on timeout.
            cpu_limit=CapabilityStatus.UNSUPPORTED,
            memory_limit=CapabilityStatus.SUPPORTED,
            process_limit=CapabilityStatus.SUPPORTED,
            timeout=CapabilityStatus.SUPPORTED,
            output_limit=CapabilityStatus.SUPPORTED,
            secret_filtering=CapabilityStatus.SUPPORTED,
            disk_limit=CapabilityStatus.UNSUPPORTED,
            runtime_isolation=CapabilityStatus.UNSUPPORTED,
            observability=CapabilityStatus.UNSUPPORTED,
            security_hardening=CapabilityStatus.UNSUPPORTED,
        )

    def _setup_appcontainer(self) -> None:
        """
        Phase 3: Windows AppContainer Isolation (Limitation Documented)

        Implementing AppContainer isolation requires complex interaction with Win32 APIs
        that cannot be safely implemented or verified via raw ctypes without a native
        Windows host.

        Required APIs for SETUP -> RECORD -> GRANT -> TEARDOWN:
        - userenv.dll: CreateAppContainerProfile, DeleteAppContainerProfile,
          DeriveAppContainerSidFromAppContainerName
        - advapi32.dll: GetNamedSecurityInfoW, SetNamedSecurityInfoW, SetEntriesInAclW
        - Complex structs: EXPLICIT_ACCESS_W, PACL, PSECURITY_DESCRIPTOR, SID

        Faking success here with untested ctypes structs for ACL manipulation would risk
        corrupting file permissions (recording/restoring ACLs incorrectly) on actual
        Windows machines. Therefore, this limitation is documented instead of faked.
        """
        raise NotImplementedError(
            "AppContainer filesystem/network isolation cannot be safely implemented "
            "and verified via ctypes without a native Windows environment."
        )

    @staticmethod
    def _read_stream(
        stream: typing.IO[bytes],
        chunks_list: list[bytes],
        truncated_flag: list[bool],
        max_bytes: int = 50_000,
    ) -> None:
        total_bytes = 0
        read_fn = getattr(stream, "read1", stream.read)
        while True:
            chunk = read_fn(4096)
            if not chunk:
                break

            if total_bytes < max_bytes:
                remaining = max_bytes - total_bytes
                chunks_list.append(chunk[:remaining])
                total_bytes += len(chunk)
                if len(chunk) > remaining:
                    truncated_flag[0] = True
            else:
                truncated_flag[0] = True

    @staticmethod
    def _wait_for_job_termination(job: int, timeout: float = 5.0) -> None:
        # The backend rejects non-Windows hosts; this guard only supports tests
        # that monkeypatch platform.system without loading Win32 APIs.
        if QueryInformationJobObject is None:
            return
        deadline = time.monotonic() + timeout
        while True:
            accounting = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
            returned = wintypes.DWORD()
            if not QueryInformationJobObject(
                job,
                JobObjectBasicAccountingInformation,
                ctypes.byref(accounting),
                ctypes.sizeof(accounting),
                ctypes.byref(returned),
            ):
                err = ctypes.GetLastError()  # type: ignore[attr-defined]
                raise SandboxError(
                    f"Failed to query Job Object process count. Error: {err}"
                )
            if accounting.ActiveProcesses == 0:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SandboxError(
                    "Timed out confirming termination of all Job Object processes"
                )
            time.sleep(min(0.05, remaining))

    def execute(
        self,
        command: list[str],
        policy: SandboxPolicy,
        timeout: int = 30,
        cancel_event: threading.Event | None = None,
        execution_id: str | None = None,
    ) -> SandboxResult:
        if platform.system() != "Windows":
            raise SandboxError("WindowsSandboxBackend is only available on Windows.")

        if policy.max_output_size < 0:
            raise SandboxError(
                f"max_output_size must be non-negative, got {policy.max_output_size}"
            )

        if not policy.allow_network:
            raise SandboxError("Network isolation is unavailable on Windows Tier 1.")

        if cancel_event is not None and cancel_event.is_set():
            return SandboxResult(
                stdout="",
                stderr="Execution cancelled before starting.",
                exit_code=-2,
                command=command,
                cancelled=True,
            )

        if timeout <= 0:
            return SandboxResult(
                stdout="",
                stderr="Command timed out",
                exit_code=-1,
                command=command,
                cancelled=False,
            )

        workspace_path = policy.workspace_root.resolve().as_posix()

        job = CreateJobObjectW(None, None)
        if not job:
            raise SandboxError(
                f"Failed to create Job Object. Error: {ctypes.GetLastError()}"  # type: ignore[attr-defined]
            )

        execution_exception: Exception | None = None
        try:
            limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE

            if policy.process_limit:
                limits.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_ACTIVE_PROCESS
                limits.BasicLimitInformation.ActiveProcessLimit = policy.process_limit

            if policy.memory_limit:
                limits.BasicLimitInformation.LimitFlags |= (
                    JOB_OBJECT_LIMIT_PROCESS_MEMORY | JOB_OBJECT_LIMIT_JOB_MEMORY
                )
                limits.ProcessMemoryLimit = policy.memory_limit
                limits.JobMemoryLimit = policy.memory_limit

            result = SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                ctypes.byref(limits),
                ctypes.sizeof(limits),
            )
            if not result:
                raise SandboxError(
                    f"Failed to set Job Object limits. Error: {ctypes.GetLastError()}"  # type: ignore[attr-defined]
                )

            allowed_env = [
                "PATH",
                "SystemRoot",
                "USERPROFILE",
                "ALLUSERSPROFILE",
                "SystemDrive",
                "ProgramData",
                "ProgramFiles",
                "ProgramFiles(x86)",
            ]
            env = {k: os.environ.get(k, "") for k in allowed_env if k in os.environ}
            env["TEMP"] = os.environ.get("TEMP", "")
            env["TMP"] = os.environ.get("TMP", "")
            env.update(policy.env)

            logger.info(f"Executing sandboxed command: {' '.join(command)}")

            # Start process suspended to prevent escape races
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=workspace_path,
                creationflags=CREATE_SUSPENDED,
            )

            # Check if cancelled before resuming
            if cancel_event is not None and cancel_event.is_set():
                process.kill()
                try:
                    process.wait(timeout=2.0)
                except subprocess.TimeoutExpired as exc:
                    raise SandboxError(
                        "Failed to confirm termination of suspended process after cancellation"
                    ) from exc
                if process.poll() is None:
                    raise SandboxError(
                        "Failed to confirm termination of suspended process after cancellation"
                    )
                # The finally block owns the Job Object handle and performs its
                # termination/close cleanup exactly once.
                return SandboxResult(
                    stdout="",
                    stderr="Execution cancelled before starting.",
                    exit_code=-2,
                    command=command,
                    cancelled=True,
                )

            process_handle = int(getattr(process, "_handle", 0))

            # Assign immediately to the job.
            if not AssignProcessToJobObject(job, process_handle):
                # Critical cleanup if assignment fails
                process.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=2.0)
                raise SandboxError(
                    f"Failed to assign process to Job Object. Error: {ctypes.GetLastError()}"  # type: ignore[attr-defined]
                )

            # Cancellation may arrive while the process is being assigned. Keep
            # the process suspended until this final pre-resume check succeeds.
            if cancel_event is not None and cancel_event.is_set():
                process.kill()
                try:
                    process.wait(timeout=2.0)
                except subprocess.TimeoutExpired as exc:
                    raise SandboxError(
                        "Failed to confirm termination of suspended process after cancellation"
                    ) from exc
                if process.poll() is None:
                    raise SandboxError(
                        "Failed to confirm termination of suspended process after cancellation"
                    )
                return SandboxResult(
                    stdout="",
                    stderr="Execution cancelled before starting.",
                    exit_code=-2,
                    command=command,
                    cancelled=True,
                )

            # Job assignment succeeded, resume process
            status = NtResumeProcess(process_handle)
            if status != 0:
                process.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=2.0)
                raise SandboxError(f"Failed to resume suspended process. NTSTATUS: {status}")

            stdout_chunks: list[bytes] = []
            stderr_chunks: list[bytes] = []
            stdout_truncated = [False]
            stderr_truncated = [False]

            out_thread = threading.Thread(
                target=self._read_stream,
                args=(process.stdout, stdout_chunks, stdout_truncated, policy.max_output_size),
            )
            err_thread = threading.Thread(
                target=self._read_stream,
                args=(process.stderr, stderr_chunks, stderr_truncated, policy.max_output_size),
            )
            out_thread.daemon = True
            err_thread.daemon = True
            out_thread.start()
            err_thread.start()

            start_time = time.monotonic()
            timeout_expired = False
            cancelled = False

            while True:
                # 1. Check process.poll() first: if already exited, preserve actual result
                if process.poll() is not None:
                    break

                # 2. Only then check cancellation
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break

                # 3. Only then check timeout
                elapsed = time.monotonic() - start_time
                if elapsed >= timeout:
                    timeout_expired = True
                    break

                time_remaining = timeout - elapsed
                sleep_time = min(0.05, max(0.001, time_remaining))
                try:
                    process.wait(timeout=sleep_time)
                    break
                except subprocess.TimeoutExpired as exc:
                    if process.poll() is not None:
                        break
                    if exc.timeout is not None and exc.timeout >= timeout:
                        timeout_expired = True
                        break
                    if (time.monotonic() - start_time) >= timeout:
                        timeout_expired = True
                        break

            # Terminate leftover processes in Job Object.
            # If timeout, exit code 1; if normal exit, exit code 0 to reap
            # background descendants spawned by the root process.
            if cancelled:
                if not TerminateJobObject(job, 1):
                    err = (
                        ctypes.GetLastError()
                        if hasattr(ctypes, "GetLastError")
                        else 0
                    )  # type: ignore[attr-defined]
                    with contextlib.suppress(Exception):
                        logger.warning("TerminateJobObject failed on cancel: %s", err)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=2.0)
            elif timeout_expired:
                if not TerminateJobObject(job, 1):
                    err = (
                        ctypes.GetLastError()
                        if hasattr(ctypes, "GetLastError")
                        else 0
                    )  # type: ignore[attr-defined]
                    with contextlib.suppress(Exception):
                        logger.warning("TerminateJobObject failed with error: %s", err)
                    raise SandboxError(
                        f"Failed to terminate Job Object after timeout. Error: {err}"
                    )
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=2.0)
            else:
                if not TerminateJobObject(job, 0):
                    err = (
                        ctypes.GetLastError()
                        if hasattr(ctypes, "GetLastError")
                        else 0
                    )  # type: ignore[attr-defined]
                    with contextlib.suppress(Exception):
                        logger.warning("TerminateJobObject failed with error: %s", err)
                    raise SandboxError(f"Failed to terminate Job Object. Error: {err}")

            # Bound thread joins to avoid indefinite hangs if surviving
            # descendants retain inherited pipe write handles.
            out_thread.join(timeout=1.0)
            err_thread.join(timeout=1.0)

            with contextlib.suppress(Exception):
                if not out_thread.is_alive() and process.stdout:
                    process.stdout.close()
            with contextlib.suppress(Exception):
                if not err_thread.is_alive() and process.stderr:
                    process.stderr.close()

            stdout_bytes = b"".join(stdout_chunks)
            stderr_bytes = b"".join(stderr_chunks)

            stdout_str = stdout_bytes.decode("utf-8", errors="replace")
            stderr_str = stderr_bytes.decode("utf-8", errors="replace")

            if stdout_truncated[0]:
                stdout_str += OUTPUT_TRUNCATION_MARKER
            if stderr_truncated[0]:
                stderr_str += OUTPUT_TRUNCATION_MARKER

            if cancelled:
                return SandboxResult(
                    stdout=stdout_str,
                    stderr=stderr_str or "Execution cancelled by user.",
                    exit_code=-2,
                    command=command,
                    cancelled=True,
                    truncation_status={
                        "stdout": stdout_truncated[0],
                        "stderr": stderr_truncated[0],
                    },
                )

            if timeout_expired:
                return SandboxResult(
                    stdout="",
                    stderr="Command timed out",
                    exit_code=-1,
                    command=command,
                    cancelled=False,
                    truncation_status={
                        "stdout": stdout_truncated[0],
                        "stderr": stderr_truncated[0],
                    },
                )

            return SandboxResult(
                stdout=stdout_str,
                stderr=stderr_str,
                exit_code=process.returncode,
                command=command,
                cancelled=False,
                truncation_status={"stdout": stdout_truncated[0], "stderr": stderr_truncated[0]},
            )
        except Exception as e:
            execution_exception = e
            raise SandboxError(f"Failed to execute sandboxed command: {e}") from e
        finally:
            cleanup_error: Exception | None = None
            try:
                if not TerminateJobObject(job, 1):
                    err = (
                        ctypes.GetLastError()
                        if hasattr(ctypes, "GetLastError")
                        else 0
                    )  # type: ignore[attr-defined]
                    with contextlib.suppress(Exception):
                        logger.warning(
                            "TerminateJobObject cleanup failed with error: %s", err
                        )
                    if cleanup_error is None:
                        cleanup_error = SandboxError(
                            f"Failed to terminate Job Object during cleanup. Error: {err}"
                        )
            except Exception as exc:
                if cleanup_error is None:
                    cleanup_error = exc

            if cleanup_error is None:
                try:
                    self._wait_for_job_termination(job)
                except Exception as exc:
                    cleanup_error = exc

            try:
                if not CloseHandle(job):
                    err = (
                        ctypes.GetLastError()
                        if hasattr(ctypes, "GetLastError")
                        else 0
                    )  # type: ignore[attr-defined]
                    with contextlib.suppress(Exception):
                        logger.warning("CloseHandle failed with error: %s", err)
                    if cleanup_error is None:
                        cleanup_error = SandboxError(
                            f"Failed to close Job Object handle. Error: {err}"
                        )
            except Exception as exc:
                if cleanup_error is None:
                    cleanup_error = exc

            if cleanup_error is not None and execution_exception is None:
                raise cleanup_error
