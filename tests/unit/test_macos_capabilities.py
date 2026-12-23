import ast
import inspect
import sys
import textwrap
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

if sys.platform != "darwin":
    pytest.skip("macOS capability tests require Darwin", allow_module_level=True)

from velix_agent.sandbox.backends import macos
from velix_agent.sandbox.backends.macos import MacOSSandboxBackend
from velix_agent.sandbox.manager import SandboxManager
from velix_agent.sandbox.result import SandboxError


@pytest.mark.parametrize(
    ("which_result", "run_result", "expected"),
    [
        (None, None, False),
        ("/usr/bin/sandbox-exec", Mock(returncode=0), True),
        ("/usr/bin/sandbox-exec", Mock(returncode=1), False),
    ],
)
def test_operational_probe_controls_seatbelt_capabilities(
    monkeypatch: pytest.MonkeyPatch,
    which_result: str | None,
    run_result: Mock | None,
    expected: bool,
) -> None:
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(macos.shutil, "which", lambda _: which_result)
    if run_result is not None:
        monkeypatch.setattr(macos.subprocess, "run", lambda *args, **kwargs: run_result)
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_verified_isolation",
        classmethod(lambda cls, check_basic=True: (expected, expected)),
    )

    capabilities = MacOSSandboxBackend.get_capabilities()
    expected_status = "SUPPORTED" if expected else "NOT_AVAILABLE"
    assert capabilities.filesystem_isolation == expected_status
    assert capabilities.network_isolation == expected_status
    assert capabilities.timeout == "SUPPORTED"


def test_operational_probe_failure_from_execution_error_is_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(macos.shutil, "which", lambda _: "/usr/bin/sandbox-exec")
    run = Mock(side_effect=OSError("operation unavailable"))
    monkeypatch.setattr(
        macos.subprocess,
        "run",
        run,
    )
    # Model a successful cached/generated verification result. The current
    # operational probe must still veto it when Seatbelt execution fails.
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_verified_isolation",
        classmethod(lambda cls: (True, True)),
    )

    capabilities = MacOSSandboxBackend.get_capabilities()
    assert capabilities.filesystem_isolation == "NOT_AVAILABLE"
    assert capabilities.network_isolation == "NOT_AVAILABLE"
    run.assert_called_once()


def test_successful_operational_probe_is_not_repeated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(macos.shutil, "which", lambda _: "/usr/bin/sandbox-exec")
    run = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(macos.subprocess, "run", run)
    verified_calls: list[bool] = []

    def verify(cls, *, check_basic: bool = True) -> tuple[bool, bool]:
        verified_calls.append(check_basic)
        return True, False

    monkeypatch.setattr(MacOSSandboxBackend, "_verified_isolation", classmethod(verify))

    capabilities = MacOSSandboxBackend.get_capabilities()

    assert capabilities.filesystem_isolation == "SUPPORTED"
    assert capabilities.network_isolation == "NOT_AVAILABLE"
    assert run.call_count == 1
    assert verified_calls == [False]


def test_operational_failure_invalidates_stale_verification_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe_calls = 0

    def failed_probe(cls) -> bool:
        nonlocal probe_calls
        probe_calls += 1
        return False

    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_operationally_verified",
        classmethod(failed_probe),
    )
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_verification_cache",
        ("stale-success", (True, True)),
    )

    capabilities = MacOSSandboxBackend.get_capabilities()

    assert capabilities.filesystem_isolation == "NOT_AVAILABLE"
    assert capabilities.network_isolation == "NOT_AVAILABLE"
    assert MacOSSandboxBackend._verification_cache is None
    assert probe_calls == 1


def test_strict_mode_rejects_unavailable_seatbelt_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_operationally_verified",
        classmethod(lambda cls: False),
    )
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_verified_isolation",
        classmethod(lambda cls: (False, False)),
    )
    manager = SandboxManager(backend=MacOSSandboxBackend())

    with pytest.raises(SandboxError, match=r"filesystem_isolation.*NOT_AVAILABLE"):
        manager.execute(["true"], tmp_path, mode="STRICT")


def test_generated_profile_verification_reports_independent_results(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(macos.shutil, "which", lambda _: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_operationally_verified",
        classmethod(lambda cls: True),
    )
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_verification_cache_key",
        classmethod(lambda cls: "generated-profile-test"),
    )
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_verify_generated_profile",
        classmethod(lambda cls: (True, False)),
    )
    MacOSSandboxBackend._reset_verification_cache_for_tests()

    capabilities = MacOSSandboxBackend.get_capabilities()

    assert capabilities.filesystem_isolation == "SUPPORTED"
    assert capabilities.network_isolation == "NOT_AVAILABLE"


def test_generated_profile_verification_caches_failures_and_serializes_queries(monkeypatch) -> None:
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(macos.shutil, "which", lambda _: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_operationally_verified",
        classmethod(lambda cls: True),
    )
    calls = 0
    calls_lock = threading.Lock()

    def verify(cls):
        nonlocal calls
        with calls_lock:
            calls += 1
        return False, False

    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_verification_cache_key",
        classmethod(lambda cls: "concurrency-test"),
    )
    monkeypatch.setattr(MacOSSandboxBackend, "_verify_generated_profile", classmethod(verify))
    MacOSSandboxBackend._reset_verification_cache_for_tests()

    threads = [threading.Thread(target=MacOSSandboxBackend.get_capabilities) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert calls == 1


def test_operational_failure_invalidates_cached_generated_profile_success(monkeypatch) -> None:
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(macos.shutil, "which", lambda _: "/usr/bin/sandbox-exec")
    operational = True
    generated_profile_calls = 0

    def verify(cls):
        nonlocal generated_profile_calls
        generated_profile_calls += 1
        return True, True

    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_operationally_verified",
        classmethod(lambda cls: operational),
    )
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_verification_cache_key",
        classmethod(lambda cls: "operational-invalidation-test"),
    )
    monkeypatch.setattr(MacOSSandboxBackend, "_verify_generated_profile", classmethod(verify))
    MacOSSandboxBackend._reset_verification_cache_for_tests()

    assert MacOSSandboxBackend._verified_isolation() == (True, True)
    assert generated_profile_calls == 1

    operational = False
    assert MacOSSandboxBackend._verified_isolation() == (False, False)
    assert MacOSSandboxBackend._verification_cache is None

    operational = True
    assert MacOSSandboxBackend._verified_isolation() == (True, True)
    assert generated_profile_calls == 2


def test_generated_probe_contract_is_fixed_and_non_forking() -> None:
    source = inspect.getsource(MacOSSandboxBackend._verify_generated_profile)
    tree = ast.parse(textwrap.dedent(source))
    forbidden = {"subprocess", "fork", "multiprocessing", "setsid", "Popen"}
    referenced = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name)
    }
    assert not referenced.intersection(forbidden)
    assert "SandboxManager.execute" not in source


def test_verification_version_invalidates_cache(monkeypatch) -> None:
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(macos.shutil, "which", lambda _: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_operationally_verified",
        classmethod(lambda cls: True),
    )
    calls = 0

    def verify(cls):
        nonlocal calls
        calls += 1
        return False, False

    monkeypatch.setattr(MacOSSandboxBackend, "_verify_generated_profile", classmethod(verify))
    MacOSSandboxBackend._reset_verification_cache_for_tests()
    MacOSSandboxBackend.get_capabilities()
    original = MacOSSandboxBackend._PROFILE_VERIFICATION_VERSION
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_PROFILE_VERIFICATION_VERSION",
        original + "-changed",
    )
    MacOSSandboxBackend.get_capabilities()
    assert calls == 2


class _ProbeListener:
    def __init__(self, failure: str | None) -> None:
        self.failure = failure

    def __enter__(self):
        return self

    def __exit__(self, _type, _value, _traceback):
        if self.failure == "close":
            raise OSError("listener close failed")
        return False

    def bind(self, _address):
        if self.failure == "bind":
            raise OSError("listener bind failed")

    def listen(self, _backlog):
        return None

    def settimeout(self, _timeout):
        return None

    def getsockname(self):
        return ("127.0.0.1", 43123)

    def accept(self):
        if self.failure == "accept":
            raise OSError("listener accept failed")
        raise TimeoutError


@pytest.mark.parametrize("failure", ["bind", "accept", "close"])
def test_listener_failures_are_not_capability_success(monkeypatch, failure: str) -> None:
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(macos.shutil, "which", lambda _: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_run_verification_process",
        lambda self, command, policy: (0, "DENIED", ""),
    )
    monkeypatch.setattr(macos.socket, "socket", lambda *args, **kwargs: _ProbeListener(failure))

    assert MacOSSandboxBackend._verify_generated_profile() == (False, False)


def test_workspace_cleanup_failure_is_fail_closed(monkeypatch) -> None:
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_cleanup_verification_workspace",
        staticmethod(lambda root: (_ for _ in ()).throw(OSError("workspace cleanup failed"))),
    )
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_run_verification_process",
        lambda self, command, policy: (125, "", "probe failed"),
    )

    assert MacOSSandboxBackend._verify_generated_profile() == (False, False)


def test_temporary_workspace_creation_failure_is_fail_closed(monkeypatch) -> None:
    monkeypatch.setattr(macos.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(macos.shutil, "which", lambda _: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_operationally_verified",
        classmethod(lambda cls: True),
    )
    monkeypatch.setattr(
        macos.tempfile,
        "mkdtemp",
        Mock(side_effect=OSError("temporary storage unavailable")),
    )
    MacOSSandboxBackend._reset_verification_cache_for_tests()

    assert MacOSSandboxBackend._verify_generated_profile() == (False, False)

    capabilities = MacOSSandboxBackend.get_capabilities()

    assert capabilities.filesystem_isolation == "NOT_AVAILABLE"
    assert capabilities.network_isolation == "NOT_AVAILABLE"
    assert MacOSSandboxBackend._verification_cache is not None
    assert MacOSSandboxBackend._verification_cache[1] == (False, False)


def test_profile_cleanup_requires_nonexistence(monkeypatch, tmp_path) -> None:
    profile = tmp_path / "probe.sb"
    profile.write_text("profile")
    monkeypatch.setattr(macos.os, "unlink", lambda path: None)

    with pytest.raises(OSError, match="cleanup incomplete"):
        MacOSSandboxBackend._cleanup_verification_profile(str(profile))


def test_reader_failure_is_reported() -> None:
    errors: list[BaseException] = []

    class BrokenStream:
        def read(self, _size):
            raise OSError("reader failed")

    MacOSSandboxBackend._read_stream_checked(BrokenStream(), [], [False], errors)

    assert len(errors) == 1
    assert "reader failed" in str(errors[0])


def test_process_cleanup_failures_are_not_success(monkeypatch) -> None:
    backend = MacOSSandboxBackend()
    process = SimpleNamespace(
        pid=1234,
        returncode=None,
        wait=lambda timeout: (_ for _ in ()).throw(TimeoutError),
    )
    monkeypatch.setattr(macos.os, "killpg", lambda *_args: None)

    assert backend._terminate_verification_group(process) is False
