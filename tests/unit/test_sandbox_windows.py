import ctypes
import io
import logging
import platform
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import velix_agent.sandbox.backends.windows as windows_backend
from velix_agent.sandbox.backends.windows import WindowsSandboxBackend
from velix_agent.sandbox.manager import SandboxManager
from velix_agent.sandbox.policy import SandboxPolicy
from velix_agent.sandbox.result import SandboxError, SandboxResult


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows-specific tests")
def test_windows_backend_capabilities() -> None:
    caps = WindowsSandboxBackend.get_capabilities()
    assert caps.filesystem_isolation == "UNSUPPORTED"
    assert caps.network_isolation == "UNSUPPORTED"
    assert caps.cpu_limit == "UNSUPPORTED"
    assert caps.memory_limit == "SUPPORTED"
    assert caps.process_limit == "SUPPORTED"
    assert caps.timeout == "SUPPORTED"
    assert caps.output_limit == "SUPPORTED"
    assert caps.secret_filtering == "SUPPORTED"


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows-specific tests")
def test_windows_backend_execution(tmp_path: Path) -> None:
    backend = WindowsSandboxBackend()
    # We must allow network because default deny is not supported on Windows Tier 1
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)

    result = backend.execute(["cmd.exe", "/c", "echo windows"], policy)

    assert result.exit_code == 0
    assert "windows" in result.stdout.lower()


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows-specific tests")
def test_windows_backend_unsupported_network_isolation(tmp_path: Path) -> None:
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=False)

    with pytest.raises(SandboxError, match="Network isolation is unavailable"):
        backend.execute(["cmd.exe", "/c", "echo windows"], policy)


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows-specific tests")
def test_windows_backend_timeout_and_job_cleanup(tmp_path: Path) -> None:
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)

    # Run a script that sleeps and spawns a child that sleeps
    code = (
        "import subprocess, time, sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])\n"
        "time.sleep(10)\n"
    )
    result = backend.execute([sys.executable, "-c", code], policy, timeout=1)

    assert result.exit_code == -1
    assert "timed out" in result.stderr
    # We assume job termination kills the child process cleanly


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows-specific tests")
def test_windows_backend_memory_limit(tmp_path: Path) -> None:
    backend = WindowsSandboxBackend()
    # 5MB limit
    policy = SandboxPolicy(
        workspace_root=tmp_path, allow_network=True, memory_limit=5 * 1024 * 1024
    )

    # Try to allocate 20MB
    code = "a = b'1' * (20 * 1024 * 1024)\nprint('Allocated')\n"
    # The process should crash/exit before printing 'Allocated'
    result = backend.execute([sys.executable, "-c", code], policy)

    assert "Allocated" not in result.stdout
    assert result.exit_code != 0


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows-specific tests")
def test_windows_backend_process_limit(tmp_path: Path) -> None:
    backend = WindowsSandboxBackend()
    # Limit to 2 processes (1 for Python, 1 for child)
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True, process_limit=2)

    # Try to spawn 3 children
    code = (
        "import subprocess, sys, time\n"
        "procs = []\n"
        "try:\n"
        "    for _ in range(3):\n"
        "        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(2)'])\n"
        "        procs.append(p)\n"
        "    print('Spawned all')\n"
        "except Exception as e:\n"
        "    print('Failed to spawn:', e)\n"
    )
    result = backend.execute([sys.executable, "-c", code], policy)

    # Since process limit is 2 (the main python script is 1, so only 1 child is allowed),
    # it should fail to spawn all 3
    assert "Spawned all" not in result.stdout


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows-specific tests")
def test_windows_secret_filtering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)

    # Insert dummy secrets into host environment
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "DUMMY_AWS_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "DUMMY_OPENAI_KEY")
    monkeypatch.setenv("GITHUB_TOKEN", "DUMMY_GH_TOKEN")

    code = (
        "import os\n"
        "print('AWS:', os.environ.get('AWS_ACCESS_KEY_ID'))\n"
        "print('OPENAI:', os.environ.get('OPENAI_API_KEY'))\n"
        "print('GITHUB:', os.environ.get('GITHUB_TOKEN'))\n"
    )

    result = backend.execute([sys.executable, "-c", code], policy)

    assert "AWS: None" in result.stdout
    assert "OPENAI: None" in result.stdout
    assert "GITHUB: None" in result.stdout
    assert "DUMMY_AWS_KEY" not in result.stdout


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows-specific tests")
@patch("velix_agent.sandbox.backends.windows.CloseHandle")
@patch("subprocess.Popen")
def test_windows_close_handle_on_popen_failure(
    mock_popen: MagicMock, mock_close_handle: MagicMock, tmp_path: Path
) -> None:
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)

    mock_popen.side_effect = FileNotFoundError("Executable not found")

    with pytest.raises(
        SandboxError, match="Failed to execute sandboxed command: Executable not found"
    ):
        backend.execute(["invalid_command.exe"], policy)

    assert mock_close_handle.called
    assert mock_close_handle.call_count == 1


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows-specific tests")
@patch("velix_agent.sandbox.backends.windows.CloseHandle")
@patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject")
@patch("subprocess.Popen")
def test_windows_failed_job_assignment_cleanup(
    mock_popen: MagicMock, mock_assign: MagicMock, mock_close_handle: MagicMock, tmp_path: Path
) -> None:
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)

    # Mock subprocess.Popen to return a mock process
    mock_process = MagicMock()
    mock_process._handle = 1234
    mock_popen.return_value = mock_process

    # Force assignment to fail
    mock_assign.return_value = False

    # Also mock NtResumeProcess to ensure it's NEVER called
    with patch("velix_agent.sandbox.backends.windows.NtResumeProcess") as mock_resume:
        with pytest.raises(SandboxError, match="Failed to assign process to Job Object"):
            backend.execute(["cmd.exe", "/c", "echo hello"], policy)

        # Process must be killed
        assert mock_process.kill.called
        assert mock_process.wait.called

        # Resume thread MUST NOT be called
        assert not mock_resume.called

    # Handle must be closed
    assert mock_close_handle.called
    assert mock_close_handle.call_count == 1


def test_windows_cancelled_before_resume_uses_common_job_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _force_windows(monkeypatch)
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    cancel_event = threading.Event()

    process = MagicMock()
    process._handle = 1234
    process.poll.return_value = -9

    monkeypatch.setattr(windows_backend, "CreateJobObjectW", lambda *args: 5678)
    monkeypatch.setattr(windows_backend, "SetInformationJobObject", lambda *args: True)
    def query_job(*args: object) -> bool:
        info = ctypes.cast(args[2], ctypes.POINTER(
            windows_backend.JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
        )).contents
        info.ActiveProcesses = 0
        return True

    monkeypatch.setattr(windows_backend, "QueryInformationJobObject", query_job)
    def assign_process(*args: object) -> bool:
        cancel_event.set()
        return True

    monkeypatch.setattr(windows_backend, "AssignProcessToJobObject", assign_process)
    monkeypatch.setattr(windows_backend, "TerminateJobObject", MagicMock(return_value=True))
    close_handle = MagicMock(return_value=True)
    monkeypatch.setattr(windows_backend, "CloseHandle", close_handle)
    monkeypatch.setattr(windows_backend, "NtResumeProcess", MagicMock())
    monkeypatch.setattr(windows_backend.subprocess, "Popen", MagicMock(return_value=process))

    result = backend.execute(["cmd.exe"], policy, cancel_event=cancel_event)

    assert result.cancelled is True
    assert result.exit_code == -2
    process.kill.assert_called_once()
    process.wait.assert_called_once_with(timeout=2.0)
    windows_backend.NtResumeProcess.assert_not_called()
    windows_backend.TerminateJobObject.assert_called_once_with(5678, 1)
    close_handle.assert_called_once_with(5678)


def test_cross_platform_import() -> None:
    # Importing windows.py should not crash on macOS/Linux
    try:
        from velix_agent.sandbox.backends.windows import WindowsSandboxBackend

        WindowsSandboxBackend()
        # This is enough to verify it doesn't crash on import/instantiation
    except Exception as e:
        pytest.fail(f"Importing Windows backend failed: {e}")


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows-specific prototype")
def test_appcontainer_prototype_identity_and_cleanup(tmp_path: Path) -> None:
    launch = WindowsSandboxBackend.launch_appcontainer_suspended(
        [sys.executable, "-c", "import time; time.sleep(30)"], str(tmp_path)
    )
    try:
        assert WindowsSandboxBackend.verify_appcontainer_identity(
            launch.process.hProcess, launch.appcontainer_sid
        )
    finally:
        launch.cleanup(terminate=True)


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows-specific prototype")
def test_appcontainer_prototype_does_not_fallback_on_create_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(windows_backend, "CreateProcessW", lambda *args: 0)
    with pytest.raises(SandboxError, match=r"CreateProcessW\(AppContainer\)"):
        WindowsSandboxBackend.launch_appcontainer_suspended(
            [sys.executable, "-c", "pass"], str(tmp_path)
        )


def _force_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_backend.platform, "system", lambda: "Windows")


@pytest.mark.parametrize("stage", ["profile", "sid", "size", "init", "update", "process"])
def test_appcontainer_initialization_failures_are_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    _force_windows(monkeypatch)
    # The profile mock below returns a sentinel address, not a SID allocated by
    # Windows.  Never pass that address to the real FreeSid on Windows: doing so
    # is an invalid native free and can corrupt the process heap.
    monkeypatch.setattr(windows_backend, "FreeSid", lambda *args: 0)
    if stage == "profile":
        monkeypatch.setattr(windows_backend, "CreateAppContainerProfile", lambda *args: 1)
    else:

        def profile(*args: object) -> int:
            sid_out = args[-1]
            ctypes.cast(sid_out, ctypes.POINTER(ctypes.c_void_p)).contents.value = (
                1234 if stage != "sid" else 0
            )
            return 0

        monkeypatch.setattr(windows_backend, "CreateAppContainerProfile", profile)
        if stage == "size":

            def size_fail(*args: object) -> bool:
                ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_size_t)).contents.value = 0
                return False

            monkeypatch.setattr(windows_backend, "InitializeProcThreadAttributeList", size_fail)
        elif stage == "init":
            calls = [0]

            def init_fail(*args: object) -> bool:
                calls[0] += 1
                ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_size_t)).contents.value = 8
                return calls[0] == 1

            monkeypatch.setattr(windows_backend, "InitializeProcThreadAttributeList", init_fail)
        elif stage == "update":
            monkeypatch.setattr(
                windows_backend,
                "InitializeProcThreadAttributeList",
                lambda *args: (
                    ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_size_t)).__setattr__(
                        "contents", ctypes.c_size_t(8)
                    )
                    or True
                ),
            )
            monkeypatch.setattr(windows_backend, "UpdateProcThreadAttribute", lambda *args: False)
        elif stage == "process":
            monkeypatch.setattr(
                windows_backend, "InitializeProcThreadAttributeList", lambda *args: True
            )
            monkeypatch.setattr(windows_backend, "UpdateProcThreadAttribute", lambda *args: True)
            monkeypatch.setattr(windows_backend, "CreateProcessW", lambda *args: False)
    with pytest.raises(SandboxError):
        WindowsSandboxBackend.launch_appcontainer_suspended(["python", "-c", "pass"], str(tmp_path))


def test_appcontainer_profile_failure_releases_returned_sid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _force_windows(monkeypatch)
    sid = ctypes.c_void_p(1234)
    def profile_failure(*args: object) -> int:
        ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_void_p)).contents.value = sid.value
        return 1

    monkeypatch.setattr(windows_backend, "CreateAppContainerProfile", profile_failure)
    free_sid = MagicMock()
    monkeypatch.setattr(windows_backend, "FreeSid", free_sid)

    with pytest.raises(SandboxError):
        WindowsSandboxBackend.launch_appcontainer_suspended(["python"], str(tmp_path))

    free_sid.assert_called_once()


def test_appcontainer_command_line_and_inheritance_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _force_windows(monkeypatch)

    def profile(*args: object) -> int:
        ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_void_p)).contents.value = 1234
        return 0

    monkeypatch.setattr(windows_backend, "CreateAppContainerProfile", profile)

    def initialize(*args: object) -> bool:
        ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_size_t)).contents.value = 8
        return True

    monkeypatch.setattr(windows_backend, "InitializeProcThreadAttributeList", initialize)
    monkeypatch.setattr(
        windows_backend.ctypes,
        "get_last_error",
        lambda: windows_backend.ERROR_INSUFFICIENT_BUFFER,
        raising=False,
    )
    monkeypatch.setattr(windows_backend, "UpdateProcThreadAttribute", lambda *args: True)
    captured: dict[str, object] = {}

    def create_process(*args: object) -> bool:
        captured["command_line"] = ctypes.wstring_at(args[1])
        captured["inherit_handles"] = args[4]
        return False

    monkeypatch.setattr(windows_backend, "CreateProcessW", create_process)
    monkeypatch.setattr(windows_backend, "DeleteProcThreadAttributeList", lambda *args: None)
    monkeypatch.setattr(windows_backend, "FreeSid", lambda *args: 1)
    monkeypatch.setattr(windows_backend, "DeleteAppContainerProfile", lambda *args: 0)

    command = ["tool.exe", "arg with spaces", 'quote"inside']
    with pytest.raises(SandboxError, match=r"CreateProcessW\(AppContainer\)"):
        WindowsSandboxBackend.launch_appcontainer_suspended(command, str(tmp_path))

    assert captured["command_line"] == subprocess.list2cmdline(command)
    assert captured["inherit_handles"] is False


def test_appcontainer_identity_verification_rejects_sid_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_windows(monkeypatch)
    monkeypatch.setattr(windows_backend, "OpenProcessToken", lambda *args: True)
    calls: list[tuple[object, ...]] = []

    def get_token_information(*args: object) -> bool:
        calls.append(args)
        if args[1] == windows_backend.TokenIsAppContainer:
            ctypes.cast(args[2], ctypes.POINTER(ctypes.c_uint32)).contents.value = 1
            ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_uint32)).contents.value = 4
            return True
        if args[2] is None:
            ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_uint32)).contents.value = 8
            monkeypatch.setattr(
                windows_backend.ctypes, "get_last_error", lambda: 122, raising=False
            )
            return False
        ctypes.cast(
            args[2], ctypes.POINTER(windows_backend.TOKEN_APPCONTAINER_INFORMATION)
        ).contents.TokenAppContainer = 3
        ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_uint32)).contents.value = 8
        return True

    monkeypatch.setattr(windows_backend, "GetTokenInformation", get_token_information)
    monkeypatch.setattr(windows_backend, "EqualSid", lambda *args: False)
    monkeypatch.setattr(windows_backend, "CloseHandle", lambda *args: True)
    assert not WindowsSandboxBackend.verify_appcontainer_identity(1, ctypes.c_void_p(2))
    assert [call[1] for call in calls] == [
        windows_backend.TokenIsAppContainer,
        windows_backend.TokenAppContainerSid,
        windows_backend.TokenAppContainerSid,
    ]
    assert calls[2][3] == 8


@pytest.mark.parametrize("failure_call", [2, 3])
def test_appcontainer_identity_verification_fails_on_token_api_error(
    monkeypatch: pytest.MonkeyPatch, failure_call: int
) -> None:
    _force_windows(monkeypatch)
    monkeypatch.setattr(windows_backend, "OpenProcessToken", lambda *args: True)
    monkeypatch.setattr(windows_backend, "CloseHandle", lambda *args: True)
    monkeypatch.setattr(
        windows_backend.ctypes, "get_last_error", lambda: 5, raising=False
    )
    calls = 0

    def get_token_information(*args: object) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            ctypes.cast(args[2], ctypes.POINTER(ctypes.c_uint32)).contents.value = 1
            return True
        if calls == failure_call:
            monkeypatch.setattr(
                windows_backend.ctypes, "get_last_error", lambda: 5, raising=False
            )
            return False
        ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_uint32)).contents.value = 8
        monkeypatch.setattr(
            windows_backend.ctypes, "get_last_error", lambda: 122, raising=False
        )
        return False

    monkeypatch.setattr(windows_backend, "GetTokenInformation", get_token_information)
    with pytest.raises(SandboxError, match="GetTokenInformation"):
        WindowsSandboxBackend.verify_appcontainer_identity(1, ctypes.c_void_p(2))


def test_appcontainer_identity_verification_rejects_short_token_information(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_windows(monkeypatch)
    monkeypatch.setattr(windows_backend, "OpenProcessToken", lambda *args: True)
    close_handle = MagicMock(return_value=True)
    monkeypatch.setattr(windows_backend, "CloseHandle", close_handle)
    equal_sid = MagicMock()
    monkeypatch.setattr(windows_backend, "EqualSid", equal_sid)
    calls = 0

    def get_token_information(*args: object) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            ctypes.cast(args[2], ctypes.POINTER(ctypes.c_uint32)).contents.value = 1
            ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_uint32)).contents.value = 4
            return True
        if calls == 2:
            ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_uint32)).contents.value = 8
            monkeypatch.setattr(
                windows_backend.ctypes, "get_last_error", lambda: 122, raising=False
            )
            return False
        ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_uint32)).contents.value = 1
        return True

    monkeypatch.setattr(windows_backend, "GetTokenInformation", get_token_information)
    with pytest.raises(SandboxError, match="short buffer"):
        WindowsSandboxBackend.verify_appcontainer_identity(1, ctypes.c_void_p(2))
    close_handle.assert_called_once()
    equal_sid.assert_not_called()


def test_appcontainer_cleanup_preserves_process_when_wait_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_windows(monkeypatch)
    launch = windows_backend.AppContainerLaunch(
        "profile",
        ctypes.c_void_p(1),
        windows_backend.PROCESS_INFORMATION(10, 11, 0, 0),
        (ctypes.c_byte * 1)(),
            windows_backend.STARTUPINFOEXW(),
    )
    calls: list[str] = []
    monkeypatch.setattr(
        windows_backend, "TerminateProcess", lambda *args: calls.append("terminate") or True
    )
    monkeypatch.setattr(
        windows_backend, "WaitForSingleObject", lambda *args: windows_backend.WAIT_TIMEOUT
    )
    monkeypatch.setattr(
        windows_backend, "DeleteProcThreadAttributeList", lambda *args: calls.append("attrs")
    )
    monkeypatch.setattr(
        windows_backend, "CloseHandle", lambda handle: calls.append(f"close:{handle}") or True
    )
    monkeypatch.setattr(windows_backend, "FreeSid", lambda *args: calls.append("sid") or 1)
    monkeypatch.setattr(
        windows_backend, "DeleteAppContainerProfile", lambda *args: calls.append("profile") or 0
    )
    with pytest.raises(SandboxError):
        launch.cleanup(terminate=True)
    assert "close:10" not in calls
    assert "profile" not in calls


def test_appcontainer_cleanup_is_idempotent_and_reports_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_windows(monkeypatch)
    launch = windows_backend.AppContainerLaunch(
        "profile",
        ctypes.c_void_p(1),
        windows_backend.PROCESS_INFORMATION(0, 0, 0, 0),
        (ctypes.c_byte * 1)(),
            windows_backend.STARTUPINFOEXW(),
    )
    monkeypatch.setattr(windows_backend, "DeleteProcThreadAttributeList", lambda *args: None)
    monkeypatch.setattr(windows_backend, "FreeSid", lambda *args: 0)
    monkeypatch.setattr(windows_backend, "DeleteAppContainerProfile", lambda *args: 1)
    with pytest.raises(SandboxError, match="cleanup failed"):
        launch.close()


def test_appcontainer_cleanup_retries_only_failed_process_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_windows(monkeypatch)
    launch = windows_backend.AppContainerLaunch(
        "profile",
        ctypes.c_void_p(1),
        windows_backend.PROCESS_INFORMATION(10, 11, 0, 0),
        (ctypes.c_byte * 1)(),
        windows_backend.STARTUPINFOEXW(),
    )
    monkeypatch.setattr(
        windows_backend,
        "WaitForSingleObject",
        lambda *args: windows_backend.WAIT_OBJECT_0,
    )
    close_calls: list[int] = []

    def close_handle(handle: int) -> bool:
        close_calls.append(handle)
        return handle != 10 or close_calls.count(handle) > 1

    monkeypatch.setattr(windows_backend, "CloseHandle", close_handle)
    monkeypatch.setattr(windows_backend, "FreeSid", lambda *args: 0)
    monkeypatch.setattr(windows_backend, "DeleteAppContainerProfile", lambda *args: 0)

    with pytest.raises(SandboxError, match=r"CloseHandle\(process\)"):
        launch.close()

    launch.close()

    assert close_calls == [11, 10, 10]
    assert not launch.thread_handle_owned
    assert not launch.process_handle_owned


# ===========================================================================
# Focused Mocked Tests for Win32 Cleanup Calls
# Note: Mocked tests do not replace native Windows CI.
# ===========================================================================


def _mock_win_process(
    stdout_data: bytes = b"output\n",
    stderr_data: bytes = b"",
    returncode: int = 0,
    poll_value: int | None = 0,
) -> MagicMock:
    proc = MagicMock()
    proc._handle = 1234
    proc.stdout = io.BytesIO(stdout_data)
    proc.stderr = io.BytesIO(stderr_data)
    proc.returncode = returncode
    proc.poll.return_value = poll_value
    proc.wait.return_value = returncode
    return proc


def test_windows_cleanup_successful_calls(tmp_path: Path) -> None:
    """Verify successful Win32 cleanup calls and exit code preservation."""
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    mock_proc = _mock_win_process(stdout_data=b"hello windows\n", returncode=0)

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=1000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", return_value=0),
        patch(
            "velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=True
        ) as mock_term,
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=True) as mock_close,
        patch("subprocess.Popen", return_value=mock_proc),
        patch("velix_agent.sandbox.backends.windows.logger.warning") as mock_warn,
    ):
        result = backend.execute(["cmd.exe", "/c", "echo hello"], policy)

    assert result.exit_code == 0
    assert "hello windows" in result.stdout
    assert mock_term.called
    assert mock_close.called
    mock_close.assert_called_with(1000)
    mock_warn.assert_not_called()


def test_windows_cleanup_terminate_failure_in_execution_observable(tmp_path: Path) -> None:
    """Verify failed TerminateJobObject in execution path captures error and raises."""
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    mock_proc = _mock_win_process(returncode=0)

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=1000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", return_value=0),
        patch(
            "velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=False
        ),
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=True) as mock_close,
        patch(
            "velix_agent.sandbox.backends.windows.ctypes.GetLastError",
            return_value=5,
            create=True,
        ),
        patch("subprocess.Popen", return_value=mock_proc),
        patch("velix_agent.sandbox.backends.windows.logger.warning") as mock_warn,
    ):
        with pytest.raises(SandboxError) as exc_info:
            backend.execute(["cmd.exe", "/c", "echo hello"], policy)

        # Do not silently treat failed termination as successful cleanup
        assert "Failed to terminate Job Object" in str(exc_info.value)
        assert "5" in str(exc_info.value)

        # Failure is observable via warning log
        assert mock_warn.called
        assert any(
            "TerminateJobObject" in str(call) and "5" in str(call)
            for call in mock_warn.call_args_list
        )

        # CloseHandle is still executed to ensure resources are not leaked
        assert mock_close.called


def test_windows_cleanup_terminate_failure_on_timeout_observable(tmp_path: Path) -> None:
    """Verify failed TerminateJobObject after timeout captures error, emits warning, and raises."""
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    mock_proc = _mock_win_process(poll_value=None)
    mock_proc.wait.side_effect = subprocess.TimeoutExpired(cmd=["sleep"], timeout=1)

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=1000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", return_value=0),
        patch(
            "velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=False
        ),
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=True) as mock_close,
        patch(
            "velix_agent.sandbox.backends.windows.ctypes.GetLastError",
            return_value=5,
            create=True,
        ),
        patch("subprocess.Popen", return_value=mock_proc),
        patch("velix_agent.sandbox.backends.windows.logger.warning") as mock_warn,
    ):
        with pytest.raises(SandboxError) as exc_info:
            backend.execute(["sleep"], policy, timeout=1)

        assert "Failed to terminate Job Object after timeout" in str(exc_info.value)
        assert "5" in str(exc_info.value)
        assert mock_warn.called
        assert mock_close.called


def test_windows_cleanup_terminate_failure_in_cleanup_observable(tmp_path: Path) -> None:
    """Verify failed TerminateJobObject in cleanup block is observable and raises."""
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    mock_proc = _mock_win_process(returncode=0)

    # Execution path succeeds (return True), cleanup path fails (return False)
    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=1000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", return_value=0),
        patch(
            "velix_agent.sandbox.backends.windows.TerminateJobObject", side_effect=[True, False]
        ),
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=True) as mock_close,
        patch(
            "velix_agent.sandbox.backends.windows.ctypes.GetLastError",
            return_value=5,
            create=True,
        ),
        patch("subprocess.Popen", return_value=mock_proc),
        patch("velix_agent.sandbox.backends.windows.logger.warning") as mock_warn,
    ):
        with pytest.raises(SandboxError) as exc_info:
            backend.execute(["cmd.exe", "/c", "echo hello"], policy)

        assert "Failed to terminate Job Object during cleanup" in str(exc_info.value)
        assert "5" in str(exc_info.value)
        assert mock_warn.called
        assert mock_close.called


def test_windows_cleanup_close_handle_failure_observable(tmp_path: Path) -> None:
    """Verify failed CloseHandle captures error, emits warning, and raises SandboxError."""
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    mock_proc = _mock_win_process(returncode=0)

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=1000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", return_value=0),
        patch("velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=True),
        patch(
            "velix_agent.sandbox.backends.windows.CloseHandle", return_value=False
        ) as mock_close,
        patch(
            "velix_agent.sandbox.backends.windows.ctypes.GetLastError",
            return_value=6,
            create=True,
        ),
        patch("subprocess.Popen", return_value=mock_proc),
        patch("velix_agent.sandbox.backends.windows.logger.warning") as mock_warn,
    ):
        with pytest.raises(SandboxError) as exc_info:
            backend.execute(["cmd.exe", "/c", "echo hello"], policy)

        assert "Failed to close Job Object handle" in str(exc_info.value)
        assert "6" in str(exc_info.value)
        assert mock_close.called
        assert mock_warn.called
        assert any(
            "CloseHandle" in str(call) and "6" in str(call)
            for call in mock_warn.call_args_list
        )


def test_windows_cleanup_failure_does_not_mask_execution_exception(tmp_path: Path) -> None:
    """Verify cleanup failures do not mask original execution exceptions."""
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=1000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("subprocess.Popen", side_effect=RuntimeError("Subprocess launch crashed")),
        patch("velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=False),
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=False),
        patch(
            "velix_agent.sandbox.backends.windows.ctypes.GetLastError",
            return_value=6,
            create=True,
        ),
        patch("velix_agent.sandbox.backends.windows.logger.warning") as mock_warn,
    ):
        with pytest.raises(SandboxError) as exc_info:
            backend.execute(["invalid_command.exe"], policy)

        # Original execution error must NOT be masked
        assert "Subprocess launch crashed" in str(exc_info.value)
        assert exc_info.value.__cause__ is not None
        assert "Subprocess launch crashed" in str(exc_info.value.__cause__)

        # Warnings for cleanup failures must still be emitted
        assert mock_warn.called


def test_windows_timeout_preserves_exit_code_and_behavior(tmp_path: Path) -> None:
    """Verify timeout behavior is preserved with exit code -1 and Command timed out stderr."""
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    mock_proc = _mock_win_process(poll_value=None)
    mock_proc.wait.side_effect = subprocess.TimeoutExpired(cmd=["sleep"], timeout=1)

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=1000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", return_value=0),
        patch(
            "velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=True
        ) as mock_term,
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=True),
        patch("subprocess.Popen", return_value=mock_proc),
    ):
        result = backend.execute(["sleep"], policy, timeout=1)

    assert result.exit_code == -1
    assert "Command timed out" in result.stderr
    mock_term.assert_any_call(1000, 1)


def test_windows_non_zero_exit_code_preserved(tmp_path: Path) -> None:
    """Verify existing exit-code behavior is preserved for non-zero process exits."""
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    mock_proc = _mock_win_process(stdout_data=b"failed\n", returncode=42)

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=1000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", return_value=0),
        patch(
            "velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=True
        ) as mock_term,
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=True),
        patch("subprocess.Popen", return_value=mock_proc),
    ):
        result = backend.execute(["exit42.exe"], policy)

    assert result.exit_code == 42
    assert "failed" in result.stdout
    mock_term.assert_any_call(1000, 0)


def test_windows_read_stream_exact_boundary() -> None:
    """Verify _read_stream does not mark truncation when output equals limit exactly."""
    stream = io.BytesIO(b"W" * 50)
    chunks: list[bytes] = []
    truncated = [False]
    WindowsSandboxBackend._read_stream(stream, chunks, truncated, max_bytes=50)
    assert b"".join(chunks) == b"W" * 50
    assert truncated[0] is False


def test_windows_read_stream_boundary_plus_one() -> None:
    """Verify _read_stream marks truncation when output exceeds limit by one byte."""
    stream = io.BytesIO(b"W" * 51)
    chunks: list[bytes] = []
    truncated = [False]
    WindowsSandboxBackend._read_stream(stream, chunks, truncated, max_bytes=50)
    assert b"".join(chunks) == b"W" * 50
    assert truncated[0] is True


def test_windows_read_stream_zero_limit_empty() -> None:
    """Verify _read_stream with 0 limit on empty stream is not marked truncated."""
    stream = io.BytesIO(b"")
    chunks: list[bytes] = []
    truncated = [False]
    WindowsSandboxBackend._read_stream(stream, chunks, truncated, max_bytes=0)
    assert b"".join(chunks) == b""
    assert truncated[0] is False


def test_windows_read_stream_zero_limit_with_data() -> None:
    """Verify _read_stream with 0 limit when data is emitted marks truncated."""
    stream = io.BytesIO(b"data")
    chunks: list[bytes] = []
    truncated = [False]
    WindowsSandboxBackend._read_stream(stream, chunks, truncated, max_bytes=0)
    assert b"".join(chunks) == b""
    assert truncated[0] is True


def test_windows_read_stream_utf8_multibyte_truncation() -> None:
    """Verify _read_stream isolates exact bytes and replacement decoding cleanly."""
    raw_utf8 = ("日" * 10).encode("utf-8")  # 30 bytes
    stream = io.BytesIO(raw_utf8)
    chunks: list[bytes] = []
    truncated = [False]
    WindowsSandboxBackend._read_stream(stream, chunks, truncated, max_bytes=7)
    captured = b"".join(chunks)
    assert len(captured) == 7
    assert captured == b"\xe6\x97\xa5\xe6\x97\xa5\xe6"
    assert truncated[0] is True
    assert captured.decode("utf-8", errors="replace") == "日日\ufffd"


def test_windows_execute_truncation_markers_applied(tmp_path: Path) -> None:
    """Verify WindowsSandboxBackend.execute appends OUTPUT_TRUNCATION_MARKER on truncation."""
    from velix_agent.sandbox.result import OUTPUT_TRUNCATION_MARKER

    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True, max_output_size=5)
    mock_proc = _mock_win_process(stdout_data=b"1234567890", stderr_data=b"abcdefghij")

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=1000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", return_value=0),
        patch("velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=True),
        patch("subprocess.Popen", return_value=mock_proc),
    ):
        result = backend.execute(["test.exe"], policy)

    assert result.exit_code == 0
    assert result.truncation_status == {"stdout": True, "stderr": True}
    assert result.stdout == "12345" + OUTPUT_TRUNCATION_MARKER
    assert result.stderr == "abcde" + OUTPUT_TRUNCATION_MARKER


def test_windows_workspace_root_relative_path_not_filesystem_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that relative path '.' in a valid project dir is not treated as a filesystem root."""
    project_dir = tmp_path / "my_project"
    project_dir.mkdir()
    monkeypatch.chdir(project_dir)

    assert not SandboxManager._is_filesystem_root(".")
    assert not SandboxManager._is_filesystem_root(Path("."))
    assert not SandboxManager._is_filesystem_root("rel_subdir")

    backend = WindowsSandboxBackend()
    mgr = SandboxManager(backend=backend)
    validated = mgr._validate_workspace_root(".")
    assert validated == project_dir.resolve()


def test_windows_workspace_root_rejects_drive_and_unc_roots() -> None:
    """Verify Windows drive roots and UNC share roots are rejected as filesystem roots."""
    backend = WindowsSandboxBackend()
    mgr = SandboxManager(backend=backend)

    dangerous_roots = [
        "C:",
        "C:\\",
        "c:/",
        "D:",
        "D:\\",
        "d:/",
        "\\\\server\\share",
        "\\\\server\\share\\",
        "\\",
    ]
    for root in dangerous_roots:
        assert SandboxManager._is_filesystem_root(root), f"Expected {root} to be a root"
        with pytest.raises(SandboxError, match="filesystem root is not allowed"):
            mgr._validate_workspace_root(root)


def test_windows_workspace_root_rejects_userprofile_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Windows USERPROFILE home directory is rejected case-insensitively."""
    fake_userprofile = tmp_path / "Users" / "DevUser"
    fake_userprofile.mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(fake_userprofile))
    monkeypatch.delenv("HOME", raising=False)

    backend = WindowsSandboxBackend()
    mgr = SandboxManager(backend=backend)

    with pytest.raises(SandboxError, match="user home directory is not allowed"):
        mgr._validate_workspace_root(fake_userprofile)

    with pytest.raises(SandboxError, match="user home directory is not allowed"):
        mgr._validate_workspace_root(str(fake_userprofile).lower())


def test_windows_workspace_root_rejects_system_directories() -> None:
    """Verify Windows system directories and their descendants are rejected."""
    backend = WindowsSandboxBackend()
    mgr = SandboxManager(backend=backend)

    dangerous_dirs = [
        "C:\\Windows",
        "C:\\Windows\\System32",
        "c:/windows/system32",
        "D:\\Windows",
        "\\Windows\\System32",
        "C:\\Program Files",
        "C:\\Program Files\\App",
        "C:\\Program Files (x86)\\App",
        "C:\\ProgramData",
        "C:\\ProgramData\\Microsoft",
    ]
    for d in dangerous_dirs:
        assert SandboxManager._is_dangerous_system_path(d), f"Expected {d} to be dangerous"
        with pytest.raises(SandboxError, match="system directory is not allowed"):
            mgr._validate_workspace_root(d)


def test_windows_manager_strict_mode_rejects_unsupported_capabilities(
    tmp_path: Path,
) -> None:
    """STRICT mode must fail closed on unsupported capabilities for valid workspaces."""
    backend = WindowsSandboxBackend()
    mgr = SandboxManager(backend=backend)

    # Invalid workspace fails workspace validation first
    invalid_workspace = tmp_path / "nonexistent_dir_12345"
    with pytest.raises(SandboxError, match="Invalid workspace root"):
        mgr.execute(["echo", "hi"], workspace_root=invalid_workspace, mode="STRICT")

    # With a valid workspace, capability check fails closed
    valid_workspace = tmp_path / "valid_dir"
    valid_workspace.mkdir()
    with pytest.raises(
        SandboxError,
        match="Capability 'filesystem_isolation' is required in STRICT mode but is UNSUPPORTED",
    ):
        mgr.execute(["echo", "hi"], workspace_root=valid_workspace, mode="STRICT")


def test_windows_manager_balanced_mode_emits_warning_and_event_for_unsupported_fs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """BALANCED mode on Windows emits structured warning and records security event."""
    backend = WindowsSandboxBackend()
    mgr = SandboxManager(backend=backend)

    mock_result = SandboxResult(
        stdout="success\n",
        stderr="",
        exit_code=0,
        command=["cmd.exe", "/c", "echo", "success"],
    )
    with (
        patch.object(backend, "execute", return_value=mock_result),
        caplog.at_level(logging.WARNING, logger="sandbox.manager"),
    ):
        result = mgr.execute(
            ["cmd.exe", "/c", "echo", "success"],
            workspace_root=tmp_path,
            mode="BALANCED",
            allow_network=True,
        )

    # 1. Warning emitted with platform, policy mode, workspace, and host user notice
    assert "Filesystem isolation is UNSUPPORTED" in caplog.text
    assert "BALANCED" in caplog.text
    assert "Filesystem access is not confined to workspace_root" in caplog.text
    assert "Commands may access any files permitted to the host user." in caplog.text

    # 2. Structured security event added to SandboxResult
    matching_events = [ev for ev in result.security_events if "UNISOLATED_FILESYSTEM" in ev]
    assert len(matching_events) == 1
    event_str = matching_events[0]
    assert "UNISOLATED_FILESYSTEM:" in event_str
    assert "BALANCED" in event_str
    assert str(tmp_path.resolve()) in event_str
    assert "Commands may access any files permitted to the host user." in event_str


def test_windows_manager_development_mode_emits_warning_and_event_for_unsupported_fs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """DEVELOPMENT mode on Windows also emits warning and records security event."""
    backend = WindowsSandboxBackend()
    mgr = SandboxManager(backend=backend)

    mock_result = SandboxResult(
        stdout="dev\n",
        stderr="",
        exit_code=0,
        command=["cmd.exe", "/c", "echo", "dev"],
    )
    with (
        patch.object(backend, "execute", return_value=mock_result),
        caplog.at_level(logging.WARNING, logger="sandbox.manager"),
    ):
        result = mgr.execute(
            ["cmd.exe", "/c", "echo", "dev"],
            workspace_root=tmp_path,
            mode="DEVELOPMENT",
            allow_network=True,
        )

    assert "DEVELOPMENT" in caplog.text
    assert "Commands may access any files permitted to the host user." in caplog.text

    matching_events = [ev for ev in result.security_events if "UNISOLATED_FILESYSTEM" in ev]
    assert len(matching_events) == 1
    assert "DEVELOPMENT" in matching_events[0]


def test_manager_supported_fs_isolation_no_warning_or_event(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """When filesystem isolation is SUPPORTED, no unisolated warning or event is produced."""
    from velix_agent.sandbox.backends.base import SandboxBackend
    from velix_agent.sandbox.policy import SandboxCapabilities

    class MockSupportedBackend(SandboxBackend):
        @classmethod
        def get_capabilities(cls) -> SandboxCapabilities:
            return SandboxCapabilities(
                filesystem_isolation="SUPPORTED",
                network_isolation="SUPPORTED",
                cpu_limit="SUPPORTED",
                memory_limit="SUPPORTED",
                process_limit="SUPPORTED",
                timeout="SUPPORTED",
                output_limit="SUPPORTED",
                secret_filtering="SUPPORTED",
                disk_limit="UNSUPPORTED",
                runtime_isolation="UNSUPPORTED",
                observability="UNSUPPORTED",
                security_hardening="UNSUPPORTED",
            )

        def execute(
            self, command: list[str], policy: SandboxPolicy, timeout: int = 30
        ) -> SandboxResult:
            return SandboxResult(stdout="ok\n", stderr="", exit_code=0, command=command)

    backend = MockSupportedBackend()
    mgr = SandboxManager(backend=backend)

    with caplog.at_level(logging.WARNING, logger="sandbox.manager"):
        result = mgr.execute(
            ["echo", "hello"],
            workspace_root=tmp_path,
            mode="BALANCED",
            allow_network=True,
        )

    assert "UNISOLATED_FILESYSTEM" not in caplog.text
    assert "Filesystem isolation is UNSUPPORTED" not in caplog.text
    assert not any("UNISOLATED_FILESYSTEM" in ev for ev in result.security_events)


# =====================================================================
# Phase 2.2: Windows Timeout & Cancellation Unit Tests (Mocked)
# =====================================================================


def test_windows_cancellation_sets_cancelled_true(tmp_path: Path) -> None:
    """Phase 2.2: Active cancellation on Windows sets cancelled=True and exit_code=-2."""
    import threading

    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    mock_proc = _mock_win_process(poll_value=None)

    cancel_event = threading.Event()
    cancel_event.set()

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=1000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", return_value=0),
        patch("velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=True),
        patch("subprocess.Popen", return_value=mock_proc),
    ):
        result = backend.execute(["sleep"], policy, timeout=10, cancel_event=cancel_event)

    assert result.exit_code == -2
    assert result.cancelled is True
    assert "cancelled before starting" in result.stderr.lower()


def test_windows_timeout_sets_cancelled_false(tmp_path: Path) -> None:
    """Phase 2.2: Windows timeout sets cancelled=False, exit_code=-1, stderr='Command timed out'."""
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    mock_proc = _mock_win_process(poll_value=None)
    mock_proc.wait.side_effect = subprocess.TimeoutExpired(cmd=["sleep"], timeout=1)

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=1000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", return_value=0),
        patch(
            "velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=True
        ) as mock_term,
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=True),
        patch("subprocess.Popen", return_value=mock_proc),
    ):
        result = backend.execute(["sleep"], policy, timeout=1)

    assert result.exit_code == -1
    assert result.cancelled is False
    assert "Command timed out" in result.stderr
    mock_term.assert_any_call(1000, 1)


def test_windows_pre_start_cancelled_skips_launch(tmp_path: Path) -> None:
    """Phase 2.2: Pre-set cancel_event on Windows returns immediately without launching process."""
    import threading

    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)

    cancel_event = threading.Event()
    cancel_event.set()

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW") as mock_create_job,
    ):
        result = backend.execute(["sleep"], policy, timeout=10, cancel_event=cancel_event)

    assert result.exit_code == -2
    assert result.cancelled is True
    assert "cancelled before starting" in result.stderr.lower()
    assert not mock_create_job.called


def test_windows_pre_start_zero_timeout_returns_immediately(tmp_path: Path) -> None:
    """Phase 2.2: Zero or negative timeout on Windows returns immediately without launching."""
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW") as mock_create_job,
    ):
        result = backend.execute(["sleep"], policy, timeout=0)

    assert result.exit_code == -1
    assert result.cancelled is False
    assert "Command timed out" in result.stderr
    assert not mock_create_job.called


def test_windows_cancel_mid_execution(tmp_path: Path) -> None:
    """Phase 2.2: Mid-execution cancel terminates Job Object and sets cancelled=True."""
    import threading

    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    mock_proc = _mock_win_process(poll_value=None)

    cancel_event = threading.Event()

    def _wait_side_effect(timeout: float | None = None) -> int:
        cancel_event.set()
        raise subprocess.TimeoutExpired(cmd=["sleep"], timeout=timeout or 0.05)

    mock_proc.wait.side_effect = _wait_side_effect

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=2000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", return_value=0),
        patch(
            "velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=True
        ) as mock_term,
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=True),
        patch("subprocess.Popen", return_value=mock_proc),
    ):
        result = backend.execute(["sleep"], policy, timeout=10, cancel_event=cancel_event)

    assert result.exit_code == -2
    assert result.cancelled is True
    mock_term.assert_any_call(2000, 1)


def test_windows_no_arbitrary_host_process_termination(tmp_path: Path) -> None:
    """Phase 2.2: Windows backend terminates strictly via Job Object, never arbitrary PIDs."""
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    mock_proc = _mock_win_process(poll_value=None)
    mock_proc.wait.side_effect = subprocess.TimeoutExpired(cmd=["sleep"], timeout=1)

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=3000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", return_value=0),
        patch(
            "velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=True
        ) as mock_term,
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=True),
        patch("os.kill") as mock_os_kill,
        patch("subprocess.Popen", return_value=mock_proc),
    ):
        result = backend.execute(["sleep"], policy, timeout=1)

    assert result.exit_code == -1
    # Only Job Object 3000 was terminated
    for call_args in mock_term.call_args_list:
        assert call_args[0][0] == 3000
    # os.kill was NEVER called
    assert not mock_os_kill.called


def test_windows_completion_at_timeout_boundary(tmp_path: Path) -> None:
    """Phase 2.2: Process completing at boundary preserves result instead of timing out."""
    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    # 1. First poll() returns None (still running).
    # 2. wait() raises TimeoutExpired at timeout boundary.
    # 3. Subsequent poll() returns 0 (completed at boundary).
    mock_proc = _mock_win_process(
        stdout_data=b"finished just in time\n", returncode=0, poll_value=None
    )
    mock_proc.poll.side_effect = [None, 0]
    mock_proc.wait.side_effect = subprocess.TimeoutExpired(cmd=["test"], timeout=1)

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=1000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", return_value=0),
        patch(
            "velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=True
        ) as mock_term,
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=True),
        patch("subprocess.Popen", return_value=mock_proc),
    ):
        result = backend.execute(["test.exe"], policy, timeout=1)

    # Must genuinely exercise the TimeoutExpired branch and preserve exit code 0
    mock_proc.wait.assert_called()
    assert mock_proc.poll.call_count >= 2
    assert result.exit_code == 0
    assert result.cancelled is False
    assert "finished just in time" in result.stdout
    assert "Command timed out" not in result.stderr
    mock_term.assert_any_call(1000, 0)


def test_windows_cancellation_after_process_exit(tmp_path: Path) -> None:
    """Phase 2.2: Cancellation arriving after process exit preserves actual result."""
    import threading

    backend = WindowsSandboxBackend()
    policy = SandboxPolicy(workspace_root=tmp_path, allow_network=True)
    mock_proc = _mock_win_process(stdout_data=b"already completed\n", returncode=0, poll_value=0)

    cancel_event = threading.Event()

    def _on_resume(handle: int) -> int:
        # Simulate cancel signal arriving concurrently as process resumes and exits
        cancel_event.set()
        return 0

    with (
        patch("platform.system", return_value="Windows"),
        patch("velix_agent.sandbox.backends.windows.CreateJobObjectW", return_value=1000),
        patch("velix_agent.sandbox.backends.windows.SetInformationJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.AssignProcessToJobObject", return_value=True),
        patch("velix_agent.sandbox.backends.windows.NtResumeProcess", side_effect=_on_resume),
        patch(
            "velix_agent.sandbox.backends.windows.TerminateJobObject", return_value=True
        ) as mock_term,
        patch("velix_agent.sandbox.backends.windows.CloseHandle", return_value=True),
        patch("subprocess.Popen", return_value=mock_proc),
    ):
        result = backend.execute(["test.exe"], policy, timeout=10, cancel_event=cancel_event)

    assert result.exit_code == 0
    assert result.cancelled is False
    assert "already completed" in result.stdout
    assert result.stderr != "Execution cancelled by user."
    mock_term.assert_any_call(1000, 0)
