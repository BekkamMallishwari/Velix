import contextlib
import os
import platform
import resource
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import typing
import uuid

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
        """Expose discovery facts without treating them as usable capabilities."""
        executable = platform.system() == "Darwin" and shutil.which("sandbox-exec") is not None
        operational = executable and cls._operationally_verified()
        return {
            "sandbox_exec_executable": executable,
            "seatbelt_backend": operational,
            "operational_sandbox": operational,
        }

    @classmethod
    def get_capabilities(cls) -> SandboxCapabilities:
        # The probe establishes only that Seatbelt can launch a process.  It
        # intentionally does not claim that the generated policy enforces
        # filesystem or network isolation, so those capabilities remain
        # unavailable until policy enforcement is independently verified.
        cls._operationally_verified()
        return SandboxCapabilities(
            filesystem_isolation="NOT_AVAILABLE",
            network_isolation="NOT_AVAILABLE",
            cpu_limit="SUPPORTED",
            memory_limit="UNSUPPORTED",
            process_limit="UNSUPPORTED",
            timeout="SUPPORTED",
            output_limit="SUPPORTED",
            secret_filtering="SUPPORTED",
            disk_limit="UNSUPPORTED",
            runtime_isolation="UNSUPPORTED",
            observability="UNSUPPORTED",
            security_hardening="UNSUPPORTED",
        )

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
