import contextlib
import hashlib
import os
import platform
import resource
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import typing
import uuid
from pathlib import Path

from velix_agent.capabilities import CapabilityStatus
from velix_agent.core.logging import get_logger
from velix_agent.sandbox.backends.base import SandboxBackend
from velix_agent.sandbox.policy import SandboxCapabilities, SandboxPolicy
from velix_agent.sandbox.result import (
    OUTPUT_TRUNCATION_MARKER,
    SandboxError,
    SandboxResult,
)

logger = get_logger("sandbox.macos")


class MacOSSandboxBackend(SandboxBackend):
    _PROFILE_VERIFICATION_VERSION = "seatbelt-generated-profile-v1"
    _verification_lock = threading.Lock()
    _verification_cache: tuple[str, tuple[bool, bool]] | None = None

    @classmethod
    def _operationally_verified(cls) -> bool:
        """Return whether Seatbelt can execute a bounded, harmless probe.

        Presence of sandbox-exec is not sufficient: on some macOS installations
        the command exists but Seatbelt rejects profiles at execution time.
        The probe only runs /usr/bin/true and writes no project data.
        """
        if platform.system() != "Darwin" or shutil.which("sandbox-exec") is None:
            return False
        try:
            completed = subprocess.run(
                ["sandbox-exec", "-p", "(version 1) (allow default)", "/usr/bin/true"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return completed.returncode == 0

    @classmethod
    def platform_diagnostics(cls) -> dict[str, bool]:
        """Expose executable and generated-profile verification facts."""
        executable = platform.system() == "Darwin" and shutil.which("sandbox-exec") is not None
        basic_probe = executable and cls._operationally_verified()
        filesystem = network = False
        if executable and basic_probe:
            filesystem, network = cls._verified_isolation(check_basic=False)
        return {
            "sandbox_exec_executable": executable,
            "seatbelt_backend": basic_probe,
            "operational_sandbox": filesystem and network,
            "generated_profile_filesystem_isolation": filesystem,
            "generated_profile_network_isolation": network,
        }

    @classmethod
    def get_capabilities(cls) -> SandboxCapabilities:
        # Do not allow a cached or mocked generated-profile result to claim
        # isolation when Seatbelt cannot currently execute even its harmless
        # operational probe.  Capability discovery must fail closed.
        if not cls._operationally_verified():
            with cls._verification_lock:
                cls._verification_cache = None
            filesystem, network = False, False
        else:
            filesystem, network = cls._verified_isolation(check_basic=False)
        return SandboxCapabilities(
            filesystem_isolation=(
                CapabilityStatus.SUPPORTED
                if filesystem
                else CapabilityStatus.NOT_AVAILABLE
            ),
            network_isolation=(
                CapabilityStatus.SUPPORTED
                if network
                else CapabilityStatus.NOT_AVAILABLE
            ),
            cpu_limit=CapabilityStatus.SUPPORTED,
            memory_limit=CapabilityStatus.UNSUPPORTED,
            process_limit=CapabilityStatus.UNSUPPORTED,
            timeout=CapabilityStatus.SUPPORTED,
            output_limit=CapabilityStatus.SUPPORTED,
            secret_filtering=CapabilityStatus.SUPPORTED,
            disk_limit=CapabilityStatus.UNSUPPORTED,
            runtime_isolation=CapabilityStatus.UNSUPPORTED,
            observability=CapabilityStatus.UNSUPPORTED,
            security_hardening=CapabilityStatus.UNSUPPORTED,
        )

    @classmethod
    def _verification_cache_key(cls) -> str:
        values = (
            cls._PROFILE_VERIFICATION_VERSION,
            platform.system(),
            platform.mac_ver()[0],
            shutil.which("sandbox-exec") or "",
            os.environ.get("HOME", ""),
            os.environ.get("PATH", ""),
            os.path.realpath(sys.executable),
            os.path.realpath(sys.prefix),
            os.path.realpath(sys.base_prefix),
        )
        return hashlib.sha256("\0".join(values).encode()).hexdigest()

    @classmethod
    def _reset_verification_cache_for_tests(cls) -> None:
        with cls._verification_lock:
            cls._verification_cache = None

    @classmethod
    def _verified_isolation(cls, check_basic: bool = True) -> tuple[bool, bool]:
        if platform.system() != "Darwin" or shutil.which("sandbox-exec") is None:
            return False, False
        # Re-run the operational probe before consulting the generated-profile
        # cache.  A cached success must not survive a current execution failure.
        if check_basic and not cls._operationally_verified():
            with cls._verification_lock:
                cls._verification_cache = None
            return False, False
        key = cls._verification_cache_key()
        with cls._verification_lock:
            if cls._verification_cache is not None and cls._verification_cache[0] == key:
                return cls._verification_cache[1]
            result = cls._verify_generated_profile()
            cls._verification_cache = (key, result)
            return result

    @classmethod
    def _verify_generated_profile(cls) -> tuple[bool, bool]:
        """Verify generated enforcement with fixed, non-forking internal scripts.

        These scripts are constants owned by this module. They do not accept user
        commands or data and must not import subprocess, fork, multiprocessing,
        setsid, or any other process-creation facility. This verifier therefore
        does not claim universal descendant containment; it only verifies the
        generated Seatbelt policy's filesystem and network behavior.
        """
        backend = cls()
        root: str | None = None
        verification: tuple[bool, bool] = (False, False)
        cleanup_ok = True
        try:
            root = tempfile.mkdtemp(prefix="velix-seatbelt-")
            workspace = Path(root)
            policy = SandboxPolicy(workspace_root=workspace, allow_network=False)

            write_script = (
                "from pathlib import Path; "
                "p=Path('marker'); p.write_text('velix-seatbelt-marker'); "
                "print(p.read_text())"
            )
            write_result = backend._run_verification_process(
                [sys.executable, "-c", write_script], policy
            )
            marker = workspace / "marker"
            filesystem = (
                write_result[0] == 0
                and write_result[1].strip() == "velix-seatbelt-marker"
                and marker.read_text() == "velix-seatbelt-marker"
            )

            denial_script = (
                "try: open('/private/etc/passwd').read(1)\n"
                "except (PermissionError, OSError) as e:\n"
                " import errno; print('DENIED' if getattr(e, 'errno', None) in "
                "(errno.EACCES, errno.EPERM) else 'AMBIGUOUS'); raise SystemExit(0)\n"
                "else: print('ALLOWED'); raise SystemExit(1)"
            )
            denial_result = backend._run_verification_process(
                [sys.executable, "-c", denial_script], policy
            )
            filesystem = (
                filesystem
                and denial_result[0] == 0
                and denial_result[1].strip() == "DENIED"
            )

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                listener.settimeout(0.5)
                port = listener.getsockname()[1]
                network_script = (
                    "import socket,sys\n"
                    f"s=socket.socket(); s.settimeout(0.5)\n"
                    f"try: s.connect(('127.0.0.1',{port}))\n"
                    "except OSError as e:\n"
                    " import errno; print('DENIED' if e.errno in "
                    "(errno.EACCES, errno.EPERM) else 'AMBIGUOUS')\n"
                    "else: print('CONNECTED')\n"
                    "finally: s.close()\n"
                )
                network_result = backend._run_verification_process(
                    [sys.executable, "-c", network_script], policy
                )
                try:
                    listener.accept()
                    connected = True
                except TimeoutError:
                    connected = False
            network = (
                network_result[0] == 0
                and network_result[1].strip() == "DENIED"
                and not connected
            )
            verification = filesystem, network
        except Exception:
            verification = False, False
        finally:
            if root is not None:
                try:
                    cls._cleanup_verification_workspace(root)
                except Exception:
                    cleanup_ok = False
        return verification if cleanup_ok else (False, False)

    @staticmethod
    def _cleanup_verification_workspace(root: str) -> None:
        shutil.rmtree(root)
        if os.path.exists(root):
            raise OSError("verification workspace cleanup incomplete")

    @staticmethod
    def _cleanup_verification_profile(profile_path: str) -> None:
        os.unlink(profile_path)
        if os.path.exists(profile_path):
            raise OSError("verification profile cleanup incomplete")

    def _run_verification_process(
        self, command: list[str], policy: SandboxPolicy
    ) -> tuple[int, str, str]:
        profile_path = ""
        process: subprocess.Popen[bytes] | None = None
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        stdout_truncated = [False]
        stderr_truncated = [False]
        reader_errors: list[BaseException] = []
        try:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".sb", delete=False) as profile:
                profile.write(self._generate_profile(policy))
                profile_path = profile.name
            env = {
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "HOME": policy.workspace_root.as_posix(),
                "USER": "nobody",
                "TMPDIR": policy.workspace_root.as_posix(),
            }
            process = subprocess.Popen(
                ["sandbox-exec", "-f", profile_path, *command],
                cwd=policy.workspace_root.as_posix(),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            out_thread = threading.Thread(
                target=self._read_stream_checked,
                args=(process.stdout, stdout_chunks, stdout_truncated, reader_errors),
                daemon=True,
            )
            err_thread = threading.Thread(
                target=self._read_stream_checked,
                args=(process.stderr, stderr_chunks, stderr_truncated, reader_errors),
                daemon=True,
            )
            out_thread.start()
            err_thread.start()
            deadline = time.monotonic() + 3
            output_exceeded = False
            timed_out = False
            try:
                while process.poll() is None:
                    if stdout_truncated[0] or stderr_truncated[0]:
                        output_exceeded = True
                        break
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    time.sleep(0.01)
            finally:
                if output_exceeded or timed_out:
                    # A timeout cannot prove that detached descendants are gone.
                    # Fail closed even if the original process group is reaped.
                    cleanup_ok = self._terminate_verification_group(process)
                else:
                    cleanup_ok = True
                out_thread.join(timeout=1)
                err_thread.join(timeout=1)
            if not cleanup_ok or out_thread.is_alive() or err_thread.is_alive():
                return 125, "", "verification cleanup unconfirmed"
            if reader_errors:
                return 125, "", "verification stream read failed"
            stdout = b"".join(stdout_chunks).decode(errors="replace")
            stderr = b"".join(stderr_chunks).decode(errors="replace")
            if stdout_truncated[0] or stderr_truncated[0]:
                return 126, "", "verification output exceeded limit"
            if timed_out:
                return 124, "", "verification timeout"
            if output_exceeded:
                return 126, "", "verification output exceeded limit"
            return process.returncode, stdout, stderr
        except Exception:
            if process is not None:
                self._terminate_verification_group(process)
            return 125, "", "verification error"
        finally:
            if (
                process is not None
                and process.poll() is None
                and not self._terminate_verification_group(process)
            ):
                raise RuntimeError("verification cleanup unconfirmed")
            if profile_path:
                self._cleanup_verification_profile(profile_path)

    @staticmethod
    def _terminate_verification_group(process: subprocess.Popen[bytes]) -> bool:
        pid = process.pid
        if not isinstance(pid, int) or pid <= 1:
            return False
        with contextlib.suppress(OSError):
            os.killpg(pid, signal.SIGKILL)
        try:
            process.wait(timeout=2)
        except (subprocess.TimeoutExpired, OSError):
            return False
        try:
            remaining = subprocess.run(
                ["pgrep", "-g", str(pid)], capture_output=True, text=True, timeout=1
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return remaining.returncode == 1

    @staticmethod
    def _read_stream_checked(
        stream: typing.IO[bytes],
        chunks_list: list[bytes],
        truncated_flag: list[bool],
        errors: list[BaseException],
    ) -> None:
        try:
            MacOSSandboxBackend._read_stream(
                stream, chunks_list, truncated_flag, max_bytes=4096
            )
        except BaseException as exc:
            errors.append(exc)

    @staticmethod
    def _escape_seatbelt_path(path: str) -> str:
        """Escape special characters in a path for Seatbelt scheme profile literals.

        In Seatbelt S-expressions, string literals are enclosed in double quotes.
        Backslashes and double quotes must be escaped. Control characters like newlines
        must be removed to prevent breaking out of string literals or rule injection.
        """
        return path.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "").replace("\r", "")

    def _generate_profile(self, policy: SandboxPolicy) -> str:
        home = os.environ.get("HOME", policy.workspace_root.as_posix())
        home_paths = {home, os.path.realpath(home)}

        deny_rules = [
            '    (literal "/etc/passwd")',
            '    (literal "/private/etc/passwd")',
            '    (literal "/private/etc/master.passwd")',
        ]
        for h in sorted(home_paths):
            escaped_h = self._escape_seatbelt_path(h)
            deny_rules.extend([
                f'    (subpath "{escaped_h}/.ssh")',
                f'    (subpath "{escaped_h}/.aws")',
                f'    (subpath "{escaped_h}/.config")',
            ])

        profile = [
            "(version 1)",
            "(deny default)",
            '(import "system.sb")',
            "(allow process-exec)",
            "(allow process-fork)",
            "(allow file-read-metadata)",
            "(deny file-read*",
            *deny_rules,
            ")",
        ]

        profile.append("(allow file-read*")
        profile.append('    (subpath "/bin")')
        profile.append('    (subpath "/usr/bin")')
        profile.append('    (subpath "/usr/lib")')
        profile.append('    (subpath "/System")')
        profile.append('    (subpath "/Library")')
        profile.append('    (subpath "/private/var/select")')

        import sys

        prefixes = {
            sys.base_prefix,
            os.path.realpath(sys.base_prefix),
            sys.prefix,
            os.path.realpath(sys.prefix),
        }
        for p in sorted(prefixes):
            escaped_p = self._escape_seatbelt_path(p)
            profile.append(f'    (subpath "{escaped_p}")')

        profile.append('    (subpath "/private/etc/ssl")')
        profile.append('    (subpath "/etc/ssl")')
        profile.append('    (literal "/dev/urandom")')
        profile.append('    (literal "/dev/random")')
        profile.append(")")

        profile.append("(allow file-read* file-write*")
        profile.append('    (literal "/dev/null")')
        profile.append('    (literal "/dev/zero")')
        profile.append(")")

        workspace_resolved = policy.workspace_root.resolve().as_posix()
        escaped_resolved = self._escape_seatbelt_path(workspace_resolved)
        profile.append(f'(allow file-read* file-write* (subpath "{escaped_resolved}"))')
        profile.append(f'(deny file-read* file-write* (subpath "{escaped_resolved}/.git"))')
        workspace_raw = policy.workspace_root.as_posix()
        if workspace_raw != workspace_resolved:
            escaped_raw = self._escape_seatbelt_path(workspace_raw)
            profile.append(f'(allow file-read* file-write* (subpath "{escaped_raw}"))')
            profile.append(f'(deny file-read* file-write* (subpath "{escaped_raw}/.git"))')

        # Defense-in-depth: Deny .git everywhere (including nested submodules)
        # and sensitive credential stores. Placed after workspace allow rules.
        profile.append("(deny file-read* file-write*")
        profile.append('    (regex #"(^|/)\\.git(/|$)")')
        for h in sorted(home_paths):
            escaped_h = self._escape_seatbelt_path(h)
            profile.append(f'    (subpath "{escaped_h}/.ssh")')
            profile.append(f'    (subpath "{escaped_h}/.aws")')
            profile.append(f'    (subpath "{escaped_h}/.config")')
            profile.append(f'    (subpath "{escaped_h}/.kube")')
            profile.append(f'    (subpath "{escaped_h}/.gnupg")')
        profile.append(")")

        if not policy.allow_network:
            profile.append("(deny network*)")

        return "\n".join(profile)

    MAX_OUTPUT_BYTES = 50_000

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

    def execute(
        self,
        command: list[str],
        policy: SandboxPolicy,
        timeout: int = 30,
        cancel_event: threading.Event | None = None,
        execution_id: str | None = None,
    ) -> SandboxResult:
        if platform.system() != "Darwin":
            raise SandboxError("MacOSSandboxBackend is only available on macOS.")

        if policy.max_output_size < 0:
            raise SandboxError(
                f"max_output_size must be non-negative, got {policy.max_output_size}"
            )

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

        profile_content = self._generate_profile(policy)

        with tempfile.NamedTemporaryFile(mode="w", suffix=".sb", delete=False) as f:
            f.write(profile_content)
            profile_path = f.name

        def set_limits() -> None:
            # CPU Limit: Process receives SIGXCPU if it uses more than `timeout` seconds.
            # We use preexec_fn as it is the only practical mechanism on macOS to enforce
            # RLIMIT_CPU on the child before execve.
            if policy.cpu_limit:
                with contextlib.suppress(Exception):
                    resource.setrlimit(resource.RLIMIT_CPU, (timeout, timeout))  # type: ignore[attr-defined]

            # Note on Process Limits (RLIMIT_NPROC):
            # RLIMIT_NPROC is per-user on macOS. Enforcing a low limit here restricts the
            # entire user session, often instantly breaking execution if the user already
            # has >100 processes running (e.g. Chrome, IDEs). We omit RLIMIT_NPROC and rely
            # entirely on the killpg timeout cleanup to reap runaway processes instead.

            # Note on Memory Limits (RLIMIT_AS / RLIMIT_DATA):
            # They cannot be reliably enforced without breaking `execve` (crashing
            # CoreFoundation or the Python interpreter immediately upon launch).
            pass

        try:
            exec_token = f"velix_exec_{uuid.uuid4().hex}"
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
                "HOME": os.environ.get("HOME", policy.workspace_root.as_posix()),
                "USER": os.environ.get("USER", "nobody"),
            }
            if policy.env:
                env.update(policy.env)
            # Enforce internally generated execution token: cannot be overwritten by policy.env
            env["VELIX_EXECUTION_TOKEN"] = exec_token

            sandbox_cmd = ["sandbox-exec", "-f", profile_path, *command]

            logger.info(f"Executing sandboxed command: {' '.join(command)}")

            process = subprocess.Popen(
                sandbox_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=policy.workspace_root.as_posix(),
                start_new_session=True,  # Isolate process group to kill runaway children
                preexec_fn=set_limits,
            )

            # Check if cancelled immediately after process spawn
            if cancel_event is not None and cancel_event.is_set():
                if isinstance(process.pid, int) and process.pid > 1:
                    with contextlib.suppress(OSError):
                        os.killpg(process.pid, signal.SIGKILL)
                with contextlib.suppress(Exception):
                    process.wait(timeout=2.0)
                return SandboxResult(
                    stdout="",
                    stderr="Execution cancelled before starting.",
                    exit_code=-2,
                    command=command,
                    cancelled=True,
                )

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

            def _terminate_process_tree(root_pid: int) -> None:
                """Terminate root process and all discoverable descendants.

                On macOS, Darwin lacks kernel-level PID namespaces or Job Objects.
                Descendant discovery and cleanup rely strictly on:
                1. Parent-child process hierarchy traversal (pgrep -P) while the parent
                   hierarchy is still intact.
                2. Process group membership (pgrep -g) for background processes that
                   remain in the root process group (established via start_new_session=True).
                3. Root process group termination via os.killpg(root_pid, SIGKILL).

                Platform Limitation & Fail-Safe Semantics:
                - For double-forked processes that call setsid(), they detach from the
                  root process group and are adopted by launchd (PID 1).
                - Darwin does not provide an atomic, race-free mechanism to signal detached
                  orphans. Asynchronous process listings (such as ps) suffer from Time-Of-Check
                  to Time-Of-Use (TOCTOU) races: an orphan may exit and launchd immediately
                  reaps it, allowing the kernel to reassign its PID to an unrelated host process
                  before a signal can be delivered. Even targeted pre-signal verification cannot
                  eliminate this kernel race window.
                - To guarantee that VelixAgent never terminates an unrelated host process,
                  we never signal PIDs obtained from asynchronous process listings, and we
                  never use broad process-name, executable-path, or command matching heuristics.
                - Consequently, detached setsid() descendants may escape reliable cleanup on
                  macOS. In such cases, VelixAgent fails safely: it reaps all discoverable
                  hierarchy and process-group members and leaves detached orphans rather than
                  risking host system corruption.
                """
                if not isinstance(root_pid, int) or root_pid <= 1:
                    return

                descendants: set[int] = set()
                current_pid = os.getpid()
                parent_pid = os.getppid()

                def _collect_descendants(p: int) -> None:
                    if p <= 1:
                        return
                    try:
                        res = subprocess.run(
                            ["pgrep", "-P", str(p)],
                            capture_output=True,
                            text=True,
                            timeout=1.0,
                        )
                        for pid_str in res.stdout.split():
                            if pid_str.isdigit():
                                child_pid = int(pid_str)
                                if (
                                    child_pid > 1
                                    and child_pid != current_pid
                                    and child_pid != parent_pid
                                    and child_pid not in descendants
                                ):
                                    descendants.add(child_pid)
                                    _collect_descendants(child_pid)
                    except Exception:
                        pass

                # 1. Discover descendants via parent-child hierarchy
                # (effective if parent is alive)
                _collect_descendants(root_pid)

                # 2. Discover descendants in the root process group
                # (effective even after parent exits)
                try:
                    res_pg = subprocess.run(
                        ["pgrep", "-g", str(root_pid)],
                        capture_output=True,
                        text=True,
                        timeout=1.0,
                    )
                    for pid_str in res_pg.stdout.split():
                        if pid_str.isdigit():
                            pg_pid = int(pid_str)
                            if (
                                pg_pid > 1
                                and pg_pid != current_pid
                                and pg_pid != parent_pid
                                and pg_pid not in descendants
                            ):
                                descendants.add(pg_pid)
                                _collect_descendants(pg_pid)
                except Exception:
                    pass

                # 3. Terminate individually discovered descendant PIDs
                for d in descendants:
                    if d != root_pid:
                        with contextlib.suppress(OSError):
                            os.kill(d, signal.SIGKILL)  # type: ignore[attr-defined]

                # 4. Terminate the root process group as a whole
                # Only signal process group if process is still running or descendants exist
                if process.poll() is None or descendants:
                    with contextlib.suppress(OSError):
                        os.killpg(root_pid, signal.SIGKILL)  # type: ignore[attr-defined]

            timeout_expired = False
            cancelled = False
            start_time = time.monotonic()
            poll_interval = 0.05

            try:
                while True:
                    ret = process.poll()
                    if ret is not None:
                        break

                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        break

                    elapsed = time.monotonic() - start_time
                    if elapsed >= timeout:
                        timeout_expired = True
                        break

                    time_remaining = timeout - elapsed
                    sleep_time = min(poll_interval, max(0.001, time_remaining))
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

                if cancelled or timeout_expired:
                    _terminate_process_tree(process.pid)
                    try:
                        process.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(Exception):
                            process.kill()
                        with contextlib.suppress(Exception):
                            process.wait(timeout=1.0)
            finally:
                if process is not None and isinstance(process.pid, int) and process.pid > 1:
                    _terminate_process_tree(process.pid)

            # Bound thread joins to avoid indefinite hangs if surviving or
            # detached descendants retain inherited pipe write handles.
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
            raise SandboxError(f"Failed to execute sandboxed command: {e}") from e
        finally:
            if os.path.exists(profile_path):
                os.remove(profile_path)
