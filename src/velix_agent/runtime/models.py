from dataclasses import dataclass

from velix_agent.capabilities import CapabilityStatus

# Backward-compatible name; ``UNAVAILABLE`` remains an enum alias.
RuntimeStatus = CapabilityStatus


@dataclass
class RuntimeInfo:
    name: str
    status: RuntimeStatus
    executable: str | None = None
    version: str | None = None
    package_manager: str | None = None
    package_manager_executable: str | None = None
    platform: str = ""
    is_virtual_env: bool = False


@dataclass
class RuntimeCapability:
    detection: CapabilityStatus = CapabilityStatus.SUPPORTED
