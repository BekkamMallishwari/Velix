import sys

import pytest

from velix_agent.capabilities import CapabilityStatus, normalize_status
from velix_agent.runtime.models import RuntimeStatus
from velix_agent.sandbox.policy import SandboxCapabilities


def _caps(**overrides: CapabilityStatus) -> SandboxCapabilities:
    values = {
        name: CapabilityStatus.NOT_AVAILABLE
        for name in SandboxCapabilities.__dataclass_fields__
    }
    values.update(overrides)
    return SandboxCapabilities(**values)


def test_shared_statuses_and_legacy_runtime_alias() -> None:
    assert normalize_status("SUPPORTED") is CapabilityStatus.SUPPORTED
    assert normalize_status("UNAVAILABLE") is CapabilityStatus.NOT_AVAILABLE
    assert RuntimeStatus.UNAVAILABLE.value == "NOT_AVAILABLE"
    assert set(CapabilityStatus) == {
        CapabilityStatus.SUPPORTED,
        CapabilityStatus.PARTIALLY_SUPPORTED,
        CapabilityStatus.UNSUPPORTED,
        CapabilityStatus.NOT_AVAILABLE,
    }


def test_partial_support_is_not_usable() -> None:
    caps = _caps(filesystem_isolation=CapabilityStatus.PARTIALLY_SUPPORTED)
    assert caps.status("filesystem_isolation") is CapabilityStatus.PARTIALLY_SUPPORTED
    assert not caps.supported("filesystem_isolation")


def test_capability_contract_exposes_all_backend_fields() -> None:
    caps = _caps(timeout=CapabilityStatus.SUPPORTED)
    assert caps.as_dict()["timeout"] is CapabilityStatus.SUPPORTED
    assert caps.supported("timeout")


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS capability test requires Darwin")
def test_macos_executable_presence_is_not_operational_support(monkeypatch) -> None:
    from velix_agent.sandbox.backends.macos import MacOSSandboxBackend

    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("shutil.which", lambda _: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(
        MacOSSandboxBackend, "_operationally_verified", classmethod(lambda cls: False)
    )
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_verified_isolation",
        classmethod(lambda cls, check_basic=True: (False, False)),
    )

    diagnostics = MacOSSandboxBackend.platform_diagnostics()
    caps = MacOSSandboxBackend.get_capabilities()

    assert diagnostics == {
        "sandbox_exec_executable": True,
        "seatbelt_backend": False,
        "operational_sandbox": False,
        "generated_profile_filesystem_isolation": False,
        "generated_profile_network_isolation": False,
    }
    assert not caps.supported("filesystem_isolation")
    assert not caps.supported("network_isolation")


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS capability test requires Darwin")
def test_macos_operational_probe_reports_usable_isolation(monkeypatch) -> None:
    from velix_agent.sandbox.backends.macos import MacOSSandboxBackend

    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("shutil.which", lambda _: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(
        MacOSSandboxBackend, "_operationally_verified", classmethod(lambda cls: True)
    )
    monkeypatch.setattr(
        MacOSSandboxBackend,
        "_verified_isolation",
        classmethod(lambda cls, check_basic=True: (True, True)),
    )

    caps = MacOSSandboxBackend.get_capabilities()

    # A successful Seatbelt probe is the backend's operational contract.  The
    # policy-specific protections are covered by the sandbox security suite.
    assert caps.supported("filesystem_isolation")
    assert caps.supported("network_isolation")
