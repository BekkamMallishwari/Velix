import contextlib
import os
import platform
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from velix_agent.capabilities import CapabilityStatus

if TYPE_CHECKING:
    from velix_agent.sandbox.policy import SandboxCapabilities

from velix_agent.core.logging import get_logger
from velix_agent.sandbox.backends.base import SandboxBackend
from velix_agent.sandbox.policy import SandboxPolicy
from velix_agent.sandbox.result import (
    SandboxError,
    SandboxExecutionError,
    SandboxResult,
    UnsupportedPlatformError,
)

logger = get_logger("sandbox.manager")


class SandboxManager:
    """Manages platform-specific sandbox execution.

    Supported platforms:
      - macOS (Darwin): Apple Seatbelt (sandbox-exec) backend
      - Windows: Win32 Job Object backend

    Other platforms (including Linux) are unsupported and fail closed with UnsupportedPlatformError.
    """

    backend: SandboxBackend | None

    def __init__(self, backend: SandboxBackend | None = None, _force_none: bool = False):
        if _force_none:
            self.backend = None
        elif backend is None:
            sys_name = platform.system()
            if sys_name == "Darwin":
                from velix_agent.sandbox.backends.macos import MacOSSandboxBackend

                self.backend = MacOSSandboxBackend()
            elif sys_name == "Windows":
                from velix_agent.sandbox.backends.windows import WindowsSandboxBackend

                self.backend = WindowsSandboxBackend()
            else:
                self.backend = None
        else:
            self.backend = backend

        from velix_agent.sandbox.registry import ExecutionRegistry

        self.registry = ExecutionRegistry()

    def cancel(self, execution_id: str) -> bool:
        """Cancel an in-flight sandboxed execution by its execution ID."""
        return self.registry.cancel(execution_id)

    def get_capabilities(self) -> "SandboxCapabilities":
        from velix_agent.sandbox.policy import SandboxCapabilities

        if self.backend is None:
            return SandboxCapabilities(
                filesystem_isolation=CapabilityStatus.NOT_AVAILABLE,
                network_isolation=CapabilityStatus.NOT_AVAILABLE,
                cpu_limit=CapabilityStatus.NOT_AVAILABLE,
                memory_limit=CapabilityStatus.NOT_AVAILABLE,
                process_limit=CapabilityStatus.NOT_AVAILABLE,
                timeout=CapabilityStatus.NOT_AVAILABLE,
                output_limit=CapabilityStatus.NOT_AVAILABLE,
                secret_filtering=CapabilityStatus.NOT_AVAILABLE,
                disk_limit=CapabilityStatus.NOT_AVAILABLE,
                runtime_isolation=CapabilityStatus.NOT_AVAILABLE,
                observability=CapabilityStatus.NOT_AVAILABLE,
                security_hardening=CapabilityStatus.NOT_AVAILABLE,
            )
        return self.backend.get_capabilities()

    def _validate_capabilities(self, policy: SandboxPolicy) -> None:
        caps = self.get_capabilities()

        # Determine what is required to be supported
        # In STRICT: core isolation is unconditionally required. Requested limits are required.
        # In BALANCED/DEVELOPMENT: only timeout and output_limit are unconditionally required.
        # However, ANY policy flag requested by the caller (like cpu_limit=True) MUST be supported
        # if the policy requires it to be strictly enforced.

        required_caps: list[str] = ["timeout", "output_limit"]

        if policy.mode.name == "STRICT":
            required_caps.extend(["filesystem_isolation", "secret_filtering"])
            if not policy.allow_network:
                required_caps.append("network_isolation")
            if policy.cpu_limit:
                required_caps.append("cpu_limit")
            if policy.memory_limit is not None:
                required_caps.append("memory_limit")
            if policy.process_limit is not None:
                required_caps.append("process_limit")
        elif (
            policy.mode.name == "BALANCED" or policy.mode.name == "DEVELOPMENT"
        ) and not policy.allow_network:
            required_caps.append("network_isolation")

        for cap_name in required_caps:
            status = getattr(caps, cap_name)
            if status in ("UNSUPPORTED", "NOT_AVAILABLE"):
                raise SandboxError(
                    f"Capability '{cap_name}' is required in {policy.mode.name} "
                    f"mode but is {status}."
                )
            if status == "PARTIALLY_SUPPORTED" and policy.mode.name == "STRICT":
                raise SandboxError(
                    f"Capability '{cap_name}' is required in STRICT "
                    f"mode but is only PARTIALLY_SUPPORTED."
                )

        if policy.mode.name != "STRICT":
            if caps.filesystem_isolation == "UNSUPPORTED":
                sys_name = platform.system()
                logger.warning(
                    f"Filesystem isolation is UNSUPPORTED on {sys_name} "
                    f"in {policy.mode.name} mode. "
                    "Filesystem access is not confined to workspace_root "
                    f"'{policy.workspace_root}'. "
                    "Commands may access any files permitted to the host user."
                )

            # Warn on any requested capability that is only partially supported
            requested_caps = ["timeout", "output_limit"]
            if not policy.allow_network:
                requested_caps.append("network_isolation")
            if policy.cpu_limit:
                requested_caps.append("cpu_limit")
            if policy.memory_limit is not None:
                requested_caps.append("memory_limit")
            if policy.process_limit is not None:
                requested_caps.append("process_limit")
            if policy.secret_filtering:
                requested_caps.append("secret_filtering")

            for cap_name in requested_caps:
                if getattr(caps, cap_name) == "PARTIALLY_SUPPORTED":
                    from velix_agent.core.logging import get_logger

                    get_logger("sandbox.manager").warning(
                        f"Capability '{cap_name}' is only PARTIALLY_SUPPORTED."
                    )

    @staticmethod
    def _is_filesystem_root(path: Path | str) -> bool:
        """Check if path is a filesystem root (POSIX root, Windows drive root, or UNC root)."""
        raw_str = str(path).strip()
        if re.match(r"^[a-zA-Z]:[\\/]*$", raw_str):
            return True
        if re.match(r"^\\\\[^\\]+\\[^\\]+[\\/]*$", raw_str):
            return True
        if raw_str in ("/", "\\"):
            return True

        p = Path(path)
        if p.is_absolute() and p.parent == p:
            return True
        if p.anchor and p == Path(p.anchor):
            return True

        try:
            resolved = p.resolve()
            if resolved.parent == resolved:
                return True
            if resolved.anchor and resolved == Path(resolved.anchor):
                return True
            res_str = str(resolved).rstrip("\\/")
            anc_str = resolved.anchor.rstrip("\\/")
            return bool(anc_str and res_str.lower() == anc_str.lower())
        except (OSError, RuntimeError):
            return False

    @staticmethod
    def _is_home_directory(path: Path | str) -> bool:
        """Check if path refers to the current user's home directory."""
        try:
            p = Path(path).resolve()
        except (OSError, RuntimeError):
            p = Path(path)

        home_candidates: list[Path] = []
        with contextlib.suppress(Exception):
            home_candidates.append(Path.home().resolve())
        if os.environ.get("HOME"):
            with contextlib.suppress(Exception):
                home_candidates.append(Path(os.environ["HOME"]).resolve())
        if os.environ.get("USERPROFILE"):
            with contextlib.suppress(Exception):
                home_candidates.append(Path(os.environ["USERPROFILE"]).resolve())

        for home in home_candidates:
            if p == home:
                return True
            # Case-insensitive comparison for Windows and case-insensitive/preserving filesystems
            norm_p = str(p).replace("/", "\\").lower()
            norm_home = str(home).replace("/", "\\").lower()
            if norm_p == norm_home:
                return True
            with contextlib.suppress(OSError, ValueError):
                if p.exists() and home.exists() and os.path.samefile(p, home):
                    return True

        return False

    @staticmethod
    def _clean_macos_data_volume(p_str: str) -> str:
        lower = p_str.lower()
        if lower == "/system/volumes/data":
            return "/"
        if lower.startswith("/system/volumes/data/"):
            return p_str[len("/system/volumes/data") :]
        return p_str

    @classmethod
    def _is_dangerous_system_path(cls, path: Path | str) -> bool:
        """Check if path refers to a critical system directory or its descendant."""
        raw_str = str(path).strip()
        if not raw_str:
            return False

        norm_posix = raw_str.replace("\\", "/")
        norm_posix = re.sub(r"/+", "/", norm_posix).rstrip("/")
        if not norm_posix:
            return False
        lower_posix = cls._clean_macos_data_volume(norm_posix).lower()

        for exact in ("/var", "/private/var"):
            if lower_posix == exact.lower():
                return True

        dangerous_posix = (
            "/etc",
            "/bin",
            "/sbin",
            "/usr",
            "/lib",
            "/lib64",
            "/lib32",
            "/libx32",
            "/dev",
            "/proc",
            "/sys",
            "/boot",
            "/root",
            "/system",
            "/library",
            "/private/etc",
            "/private/bin",
            "/private/sbin",
            "/private/var/db",
            "/private/var/root",
            "/var/db",
            "/var/root",
            "/var/log",
            "/var/lib",
            "/var/run",
        )
        for pfx in dangerous_posix:
            if lower_posix == pfx or lower_posix.startswith(pfx + "/"):
                return True

        win_cleaned = raw_str.replace("\\", "/")
        if win_cleaned.startswith(("//?/", "//./")):
            win_cleaned = win_cleaned[4:]
        win_cleaned = re.sub(r"^[a-zA-Z]:", "", win_cleaned)
        if win_cleaned.startswith("/"):
            win_norm = re.sub(r"/+", "/", win_cleaned).rstrip("/")
            lower_win = win_norm.lower()
            dangerous_win = (
                "/windows",
                "/program files",
                "/program files (x86)",
                "/programdata",
            )
            for w_pfx in dangerous_win:
                if lower_win == w_pfx or lower_win.startswith(w_pfx + "/"):
                    return True

        try:
            p = Path(path).resolve()
            resolved_str = str(p).replace("\\", "/").rstrip("/")
            lower_resolved = cls._clean_macos_data_volume(resolved_str).lower()
            if lower_resolved != lower_posix:
                for exact in ("/var", "/private/var"):
                    if lower_resolved == exact.lower():
                        return True
                for pfx in dangerous_posix:
                    if lower_resolved == pfx or lower_resolved.startswith(pfx + "/"):
                        return True
                resolved_no_drive = re.sub(r"^[a-zA-Z]:", "", lower_resolved)
                if resolved_no_drive.startswith("/"):
                    for w_pfx in (
                        "/windows",
                        "/program files",
                        "/program files (x86)",
                        "/programdata",
                    ):
                        if resolved_no_drive == w_pfx or resolved_no_drive.startswith(w_pfx + "/"):
                            return True
        except Exception:
            pass

        return False

    @staticmethod
    def _is_git_path(path: Path | str) -> bool:
        """Check if path is a .git directory or resides within one."""
        p = Path(path)
        for part in p.parts:
            if part.lower() == ".git":
                return True
        try:
            resolved = p.resolve()
            for part in resolved.parts:
                if part.lower() == ".git":
                    return True
        except (OSError, RuntimeError):
            # Fail closed: path resolution errors (symlink loop, inaccessible path)
            # prevent establishing that the path does not reside within or target .git.
            return True
        except Exception:
            return True
        return False

    @classmethod
    def _is_shared_or_temp_root(cls, path: Path | str) -> bool:
        """Check if path refers to a shared system temporary directory or user container root."""
        raw_str = str(path).strip().replace("\\", "/")
        norm = re.sub(r"/+", "/", raw_str).rstrip("/")
        lower = norm.lower()

        shared_exact = {
            "/tmp",
            "/var/tmp",
            "/private/tmp",
            "/private/var/tmp",
            "/users",
            "/home",
            "c:/users",
            "c:/temp",
            "d:/users",
            "d:/temp",
        }
        if lower in shared_exact:
            return True

        try:
            p = Path(path).resolve()
            res_str = str(p).replace("\\", "/")
            res_norm = re.sub(r"/+", "/", res_str).rstrip("/")
            res_clean = cls._clean_macos_data_volume(res_norm).lower()
            if res_clean in shared_exact or res_norm.lower() in shared_exact:
                return True
        except Exception:
            pass

        return False

    @classmethod
    def _is_sensitive_user_path(cls, path: Path | str) -> bool:
        """Check if path refers to a user credential directory or its descendant."""
        sensitive_dirs = {
            ".ssh",
            ".aws",
            ".kube",
            ".gnupg",
            ".gpg",
            ".azure",
            ".docker",
            ".password-store",
            ".config",
        }

        home_candidates: list[Path] = []
        with contextlib.suppress(Exception):
            home_candidates.append(Path.home().resolve())
        if os.environ.get("HOME"):
            with contextlib.suppress(Exception):
                home_candidates.append(Path(os.environ["HOME"]).resolve())
        if os.environ.get("USERPROFILE"):
            with contextlib.suppress(Exception):
                home_candidates.append(Path(os.environ["USERPROFILE"]).resolve())

        p = Path(path).expanduser()
        try:
            resolved = p.resolve()
        except Exception:
            resolved = p

        for home in home_candidates:
            for s in sensitive_dirs:
                target = (home / s).resolve()
                if p == target or resolved == target:
                    return True
                if (home / s) in p.parents or target in resolved.parents:
                    return True
        return False

    def _validate_workspace_root(self, workspace_root: str | Path) -> Path:
        """Validate that workspace_root is an existing directory and not a dangerous root."""
        raw_str = str(workspace_root).strip()
        if not raw_str:
            raise SandboxError("Workspace root must not be empty or whitespace-only")

        raw_path = Path(workspace_root)
        try:
            root = raw_path.expanduser().resolve()
        except (OSError, RuntimeError) as e:
            raise SandboxError(
                f"Invalid workspace root '{workspace_root}': cannot resolve path: {e}"
            ) from e

        if self._is_filesystem_root(workspace_root) or self._is_filesystem_root(raw_path):
            raise SandboxError(
                f"Invalid workspace root '{workspace_root}': filesystem root is not allowed"
            )

        if self._is_dangerous_system_path(workspace_root) or self._is_dangerous_system_path(
            raw_path
        ):
            raise SandboxError(
                f"Invalid workspace root '{workspace_root}': system directory is not allowed"
            )

        if self._is_shared_or_temp_root(workspace_root) or self._is_shared_or_temp_root(raw_path):
            raise SandboxError(
                f"Invalid workspace root '{workspace_root}': shared system directory is not allowed"
            )

        if self._is_git_path(workspace_root) or self._is_git_path(raw_path):
            raise SandboxError(
                f"Invalid workspace root '{workspace_root}': .git directory is not allowed"
            )

        if self._is_sensitive_user_path(workspace_root) or self._is_sensitive_user_path(raw_path):
            raise SandboxError(
                f"Invalid workspace root '{workspace_root}': "
                "sensitive user directory is not allowed"
            )

        if self._is_filesystem_root(root):
            raise SandboxError(
                f"Invalid workspace root '{workspace_root}': filesystem root is not allowed"
            )

        if self._is_dangerous_system_path(root):
            raise SandboxError(
                f"Invalid workspace root '{workspace_root}': system directory is not allowed"
            )

        if self._is_shared_or_temp_root(root):
            raise SandboxError(
                f"Invalid workspace root '{workspace_root}': shared system directory is not allowed"
            )

        if self._is_git_path(root):
            raise SandboxError(
                f"Invalid workspace root '{workspace_root}': .git directory is not allowed"
            )

        if self._is_sensitive_user_path(root):
            raise SandboxError(
                f"Invalid workspace root '{workspace_root}': "
                "sensitive user directory is not allowed"
            )

        try:
            if not root.is_dir():
                raise SandboxError(f"Invalid workspace root: {root}")
        except OSError as e:
            raise SandboxError(f"Invalid workspace root '{workspace_root}': {e}") from e

        if self._is_home_directory(root) or self._is_home_directory(workspace_root):
            raise SandboxError(
                f"Invalid workspace root '{workspace_root}': user home directory is not allowed"
            )

        return root

    def execute(
        self,
        command: list[str],
        workspace_root: str | Path,
        timeout: int = 30,
        allow_network: bool = False,
        mode: str = "STRICT",
        secrets: dict[str, str] | None = None,
        memory_limit: int | None = None,
        process_limit: int | None = None,
        cpu_limit: bool = False,
        max_output_size: int = 50_000,
        cancellation: Any | None = None,
    ) -> SandboxResult:
        """Execute a command in the sandbox.

        Args:
            command: The command to execute.
            workspace_root: The root directory for the sandbox workspace.
            timeout: Maximum execution time in seconds.
            allow_network: Whether to allow outbound network access.
            mode: Sandbox policy mode ('STRICT', 'BALANCED', 'DEVELOPMENT').
            secrets: Dictionary of secrets to inject and redact.
            memory_limit: Maximum memory in bytes.
            process_limit: Maximum number of processes.
            cpu_limit: Whether to enforce CPU time limits (requires SUPPORTED in STRICT mode).
            max_output_size: Maximum raw bytes captured from each of stdout and stderr.
                When a stream exceeds this limit, capture stops at this byte boundary,
                the stream's truncation_status is flagged True, and OUTPUT_TRUNCATION_MARKER
                is appended to the returned string.
        """
        if not isinstance(command, list):
            raise SandboxError(f"Command must be a list of strings, got {type(command).__name__}")
        if not command:
            raise SandboxError("Command must not be empty")
        for arg in command:
            if not isinstance(arg, str):
                raise SandboxError("All command arguments must be strings")
            if not arg.strip():
                raise SandboxError(
                    f"Command arguments must not be empty or whitespace-only: got {arg!r}"
                )

        if max_output_size < 0:
            raise SandboxError(f"max_output_size must be non-negative, got {max_output_size}")

        if self.backend is None:
            sys_name = platform.system()
            raise UnsupportedPlatformError(f"Sandbox backend unavailable for platform: {sys_name}")

        root = self._validate_workspace_root(workspace_root)

        from velix_agent.sandbox.policy import SandboxPolicyMode
        from velix_agent.sandbox.secrets import SecretStore

        policy_mode = SandboxPolicyMode[mode]
        policy = SandboxPolicy(
            workspace_root=root,
            mode=policy_mode,
            allow_network=allow_network,
            max_execution_time=timeout,
            max_output_size=max_output_size,
            secrets=list(secrets.keys()) if secrets else [],
            memory_limit=memory_limit,
            process_limit=process_limit,
            cpu_limit=cpu_limit,
        )

        self._validate_capabilities(policy)

        # Build injected environment using a strictly per-execution SecretStore
        local_store = SecretStore()
        if secrets:
            for k, v in secrets.items():
                local_store.register(k, v)
            policy.env = local_store.create_environment(policy.secrets)

        # Generate execution ID and register handle for active execution tracking
        import inspect
        import time
        import uuid

        execution_id = str(uuid.uuid4())
        from velix_agent.sandbox.handle import ExecutionHandle, ExecutionState

        handle = ExecutionHandle(execution_id=execution_id, command=command)
        # We need to capture backend name for observability
        backend_name = self.backend.__class__.__name__

        start_time = time.monotonic()
        registered = False
        registration_failed = False
        registration_cleanup_failed = False
        backend_returned = False
        backend_exception: BaseException | None = None
        cleanup_diagnostics: dict[str, str] = {}
        try:
            self.registry.register(handle)
            registered = True
            if cancellation is not None:
                try:
                    cancellation.register_execution(execution_id, self.cancel, self.registry.cancel)
                except Exception:
                    registration_failed = True
                    # Registration callbacks may have recorded this ID before
                    # raising.  Reconcile only this exact attempt; never clear
                    # a newer execution owned by the context.
                    try:
                        cancellation.clear_execution(execution_id)
                    except Exception as cleanup_error:
                        registration_cleanup_failed = True
                        cleanup_diagnostics["registration_context_cleanup"] = type(
                            cleanup_error
                        ).__name__
                        cancellation.record_cleanup_error(
                            "registration_context_cleanup", cleanup_error
                        )
                        if not cancellation.owns_execution(execution_id):
                            restored = cancellation.restore_execution(
                                execution_id, self.cancel, self.registry.cancel
                            )
                            if not restored:
                                cancellation.mark_ownership_unresolved(
                                    execution_id, cleanup_error
                                )
                        logger.exception("Failed to roll back cancellation registration.")
                    if handle.state == ExecutionState.PENDING:
                        handle.cancel()
                    raise

            # Registration and this state transition are the startup gate.  A
            # cancellation winning here must never be followed by backend.execute.
            if not handle.transition_to_running():
                from velix_agent.sandbox.result import SandboxResult

                result = SandboxResult(
                    stdout="",
                    stderr="Execution cancelled before starting.",
                    exit_code=-2,
                    command=command,
                    execution_id=execution_id,
                    cancelled=True,
                )
                handle.transition_to_terminal(ExecutionState.CANCELLED, result=result)
                return result

            sig = inspect.signature(self.backend.execute)
            kwargs: dict[str, Any] = {"timeout": timeout}
            if "cancel_event" in sig.parameters:
                kwargs["cancel_event"] = handle.cancel_event
            if "execution_id" in sig.parameters:
                kwargs["execution_id"] = execution_id

            result = self.backend.execute(command, policy, **kwargs)
            backend_returned = True
            duration = time.monotonic() - start_time

            result.execution_id = execution_id
            result.backend = backend_name
            result.duration = duration

            if result.cancelled:
                handle.transition_to_terminal(ExecutionState.CANCELLED, result=result)
            elif result.exit_code == -1 and "timed out" in result.stderr.lower():
                handle.transition_to_terminal(ExecutionState.TIMED_OUT, result=result)
            else:
                handle.transition_to_terminal(ExecutionState.COMPLETED, result=result)

            caps = self.get_capabilities()
            if policy.mode.name != "STRICT" and caps.filesystem_isolation == "UNSUPPORTED":
                result.security_events.append(
                    "UNISOLATED_FILESYSTEM: "
                    f"Filesystem isolation is UNSUPPORTED on {platform.system()} "
                    f"in {policy.mode.name} mode. "
                    "Filesystem access is not confined to workspace_root "
                    f"'{policy.workspace_root}'. "
                    "Commands may access any files permitted to the host user."
                )

            if policy.secret_filtering:
                stdout_truncated = result.truncation_status.get("stdout", False)
                stderr_truncated = result.truncation_status.get("stderr", False)
                result.stdout = local_store.redact(result.stdout, truncated=stdout_truncated)
                result.stderr = local_store.redact(result.stderr, truncated=stderr_truncated)
                result.command = [local_store.redact(c) for c in result.command]

            return result
        except Exception as e:
            if handle.started_at is not None:
                backend_exception = e
            if registered:
                handle.transition_to_terminal(ExecutionState.FAILED, error=e)
            raise
        finally:
            if registered and registration_failed and not registration_cleanup_failed:
                # The backend was never started. Remove the terminal synthetic
                # handle without touching a possibly newer context owner.
                try:
                    self.registry.deregister(execution_id)
                except Exception:
                    logger.exception("Failed to remove execution after registration failure.")
                registered = False
            if registered:
                never_started_cancelled = (
                    not backend_returned
                    and handle.started_at is None
                    and handle.state == ExecutionState.CANCELLED
                )
                termination_confirmable = (
                    (never_started_cancelled or (backend_returned and handle.is_terminal))
                    and not (
                        cancellation is not None
                        and (
                            cancellation.diagnostics
                            or (
                                cancellation.is_cancelled()
                                and not cancellation.signal_delivered
                            )
                        )
                    )
                )
                cleanup_ready = termination_confirmable
                ownership_cleared = cancellation is None
                if cancellation is not None and cleanup_ready:
                    try:
                        cancellation.clear_execution(execution_id)
                        ownership_cleared = not cancellation.owns_execution(execution_id)
                    except Exception as cleanup_error:
                        cleanup_ready = False
                        cleanup_diagnostics["cancellation_context_cleanup"] = type(
                            cleanup_error
                        ).__name__
                        cancellation.record_cleanup_error(
                            "cancellation_context_cleanup", cleanup_error
                        )
                        if not cancellation.owns_execution(execution_id):
                            restored = cancellation.restore_execution(
                                execution_id, self.cancel, self.registry.cancel
                            )
                            if not restored:
                                cancellation.mark_ownership_unresolved(
                                    execution_id, cleanup_error
                                )
                        logger.exception("Failed to clear cancellation execution ownership.")
                if cleanup_ready and ownership_cleared:
                    try:
                        self.registry.deregister(execution_id)
                    except Exception as cleanup_error:
                        cleanup_ready = False
                        cleanup_diagnostics["execution_registry_cleanup"] = type(
                            cleanup_error
                        ).__name__
                        if cancellation is not None:
                            restored = cancellation.restore_execution(
                                execution_id, self.cancel, self.registry.cancel
                            )
                            if not restored:
                                cleanup_diagnostics["ownership_restore"] = "newer_execution_owned"
                                cancellation.mark_ownership_unresolved(
                                    execution_id, cleanup_error
                                )
                        logger.exception("Failed to deregister sandbox execution.")
                if cleanup_ready and ownership_cleared:
                    try:
                        if cancellation is not None:
                            lifecycle_snapshot = cancellation.termination_snapshot()
                            self._before_termination_confirmation(execution_id)
                            if not cancellation.confirm_termination_if_unchanged(
                                execution_id, lifecycle_snapshot
                            ):
                                raise RuntimeError(
                                    "Lifecycle changed before termination confirmation."
                                )
                    except Exception as cleanup_error:
                        cleanup_ready = False
                        cleanup_diagnostics["termination_confirmation"] = type(
                            cleanup_error
                        ).__name__
                        if cancellation is not None:
                            cancellation.record_cleanup_error(
                                "termination_confirmation", cleanup_error
                            )
                            restored = cancellation.restore_execution(
                                execution_id, self.cancel, self.registry.cancel
                            )
                            if not restored:
                                cleanup_diagnostics["ownership_restore"] = "newer_execution_owned"
                                cancellation.mark_ownership_unresolved(
                                    execution_id, cleanup_error
                                )
                        try:
                            self.registry.register(handle)
                        except Exception as registry_error:
                            cleanup_diagnostics["execution_registry_restore"] = type(
                                registry_error
                            ).__name__
                        logger.exception("Failed to confirm sandbox termination.")
                if not cleanup_ready:
                    cleanup_diagnostics.setdefault(
                        "execution_registry_cleanup", "termination_unconfirmed"
                    )
                    logger.error("Preserving sandbox execution because termination is unresolved.")
            try:
                local_store.cleanup()
            except Exception as cleanup_error:
                cleanup_diagnostics["secret_cleanup"] = type(cleanup_error).__name__
                logger.exception("Failed to clean up per-execution secret store.")
            if 'result' in locals() and result is not None and cleanup_diagnostics:
                result.diagnostics.update(cleanup_diagnostics)
                result.lifecycle_cleanup_failed = True
            if backend_exception is not None and cleanup_diagnostics:
                raise SandboxExecutionError(
                    backend_exception, cleanup_diagnostics, execution_id
                ) from backend_exception

    def _before_termination_confirmation(self, _execution_id: str) -> None:
        """Synchronization seam immediately before lifecycle confirmation."""
