
# VelixAgent

**A powerful, extensible AI coding assistant and command-line agent.**

VelixAgent is an AI-powered development assistant designed to run directly from your terminal. By deeply integrating large language models (LLMs) with secure, constrained system access, VelixAgent operates as an intelligent pair programmer right in your local environment.

---

## Installation

**Requirements:** Python 3.12+, [uv](https://docs.astral.sh/uv/) (recommended) or pip.

```bash
# Clone the repository
git clone <repository-url>
cd velix-agent

# Set up the virtual environment and install dependencies
uv sync --all-extras

# Activate the virtual environment
source .venv/bin/activate

# Verify the installation
velix --version
```

Alternatively, install in editable mode with pip:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

---

## Quick Start

```bash
# One-shot mode — execute a single task
velix "add error handling to the parser module"

# Interactive REPL — persistent conversational session
velix

# Show resolved configuration
velix config

# Enable debug tracebacks
velix --debug "explain the auth flow"
```

A convenience script (`run.sh`) is also provided. It locates the virtual environment automatically:

```bash
./run.sh "fix the failing tests"
```

---

## CLI Reference

```
velix [OPTIONS] [TASK]
```

| Option          | Description                                      |
|-----------------|--------------------------------------------------|
| `TASK`          | A coding task to execute (one-shot mode), or `config` to show configuration. |
| `--version, -V` | Show the application version and exit.           |
| `--debug, -d`   | Enable debug mode (full tracebacks on error).    |
| `--one-shot`     | Explicit one-shot flag (optional when providing a TASK). |

If `TASK` is omitted, VelixAgent starts the interactive REPL with persistent history.

### Interactive REPL Slash Commands

Within the interactive REPL (`velix`), the following commands are available:

| Command | Description |
|---|---|
| `/help` | Show available REPL commands and usage. |
| `/diff` | Compare host workspace with active shadow workspace; display unified diffs. |
| `/apply [flags]` | Apply verified shadow changes to the host repository with conflict detection and rollback. |
| `/discard` | Safely remove the active shadow workspace and abandon all pending changes. |
| `/auto <task>` | Run the autonomous coding and self-correction pipeline inside the shadow workspace. |
| `/test [args]` | Run test suite in active shadow workspace (or host repository) with failure diagnosis. |
| `/workspace` | Display workspace summary (root, file/directory counts, total size). |
| `/status` | Show session ID, active provider chain, and provider cooldown status. |
| `/config` | Display currently resolved configuration settings. |
| `/clear` | Clear the terminal screen and reset short-term conversation context. |
| `/version` | Show application version. |
| `/exit`, `/quit` | Exit the REPL session cleanly. |

#### Reconciliation Safeguards: `/apply`, `/diff`, and `/discard`

- **`/diff`:** Computes high-fidelity unified diffs between the original host repository and the shadow workspace. Binary files, large files exceeding size limits, and symlink targets are handled safely without loading excess data into memory.
- **`/apply`:** Transactionally applies changes from the shadow workspace to the host repository.
  - **Explicit Confirmation Safeguard:** By default, `/apply` displays a list of affected files and prompts for interactive user confirmation (`Apply these changes to the original repository? [y/N]: `). The host workspace is modified **only after explicit affirmative user confirmation**.
  - **Non-Interactive Flags (`--yes`, `-y`, `--force`):** When `/apply --yes`, `/apply -y`, or `/apply --force` is passed, the interactive confirmation prompt is bypassed.
    > [!WARNING]
    > **Consequences of Non-Interactive Confirmation Flags:** Passing `--yes`, `-y`, or `--force` skips the manual human-in-the-loop review prompt and applies modifications immediately. Use non-interactive flags only in trusted, automated environments. Note that even with `--yes`, all underlying security safeguards (path traversal prevention, `.git` protection, symlink escape checks, baseline snapshot conflict detection, and transactional rollback) remain strictly enforced.
  - **Conflict Detection:** Before making changes, `/apply` compares the host repository against the baseline snapshot recorded at shadow creation. If any host files were modified or deleted externally (TOCTOU conflict), the apply operation aborts immediately with a `ConflictError`.
  - **Atomic Writes & Rollback:** Changes are staged to a temporary backup directory. Individual files are updated atomically. If any error occurs during application, an automatic full rollback restores all modified, deleted, and newly added files to their baseline state.
- **`/discard`:** Safely destroys the temporary shadow workspace using recursive permission-aware removal (`shutil.rmtree`), leaving the original host repository 100% sacrosanct and untouched.

---

## Configuration

VelixAgent uses [pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/) with a `VELIX_` environment-variable prefix. Values are resolved in this order (highest precedence first):

1. CLI options (e.g. `--debug`)
2. `.env` file in the project root
3. OS environment variables
4. Application defaults

Copy the provided template to create your environment file:

```bash
cp .env.example .env
```

### General Settings

| Variable                  | Default      | Description                                  |
|---------------------------|-------------|----------------------------------------------|
| `VELIX_DEBUG`             | `false`     | Enable debug mode.                           |
| `VELIX_LOG_LEVEL`         | `WARNING`   | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`). |
| `VELIX_MAX_INPUT_FILE_SIZE` | `15728640` (15 MB) | Maximum file size for multimodal inputs. |
| `VELIX_MAX_TOOL_OUTPUT_SIZE` | `8000`   | Maximum tool-output string length sent to the provider. |
| `VELIX_ENABLE_MEMORY`    | `true`      | Enable SQLite-based memory system.           |
| `VELIX_HISTORY_ENABLED`  | `true`      | Enable persistent REPL command history.      |

---

## Shadow Workspace Mode

Shadow mode runs all agent file operations and shell commands inside a temporary, isolated copy of your project. The host workspace is never modified.

> **Status:** Experimental. Shadow mode provides directory-level isolation via a full file copy. It is not a security sandbox — it does not restrict network access, process spawning, or system calls beyond confining file paths to the shadow directory.

### Enabling Shadow Mode

```bash
# Via environment variable
export VELIX_USE_SHADOW_WORKSPACE=true
velix "refactor the database module"

# Or in .env
VELIX_USE_SHADOW_WORKSPACE=true
```

### Workflow & Lifecycle

1. **Seeding:** The host workspace is copied into a temporary shadow directory using secure directory-FD traversal (`O_NOFOLLOW | O_DIRECTORY`) on supported platforms. Credentials (`.env`, `.env.*`, `.netrc`, `.ssh`, `.aws`, `.kube`, private keys) and `.git` repositories are strictly excluded.
2. **Execution:** Agent filesystem tools (read, write, edit, list, search) and shell execution are rebound strictly to the shadow root.
3. **Inspection & Testing:** Use `/diff` to inspect unified diffs and `/test` to run test suites directly inside the shadow copy.
4. **Autonomous Self-Correction (`/auto`):** Under `/auto <task>`, VelixAgent executes an iterative coding loop within the shadow workspace: making edits, detecting test suites (`DynamicTestRunner`), diagnosing failures (`parse_test_failures`), and attempting self-correction up to a bounded retry limit while compacting long conversation contexts.
5. **Reconciliation or Discard:** Host repository synchronization is never automatic. Changes remain in the shadow workspace until the user explicitly runs `/apply` (which requires interactive confirmation) or `/discard` (which safely deletes the shadow directory).

### Shadow Workspace Environment Variables

| Variable                     | Default       | Description                                   |
|------------------------------|---------------|-----------------------------------------------|
| `VELIX_USE_SHADOW_WORKSPACE` | `false`       | Enable shadow workspace isolation.            |
| `VELIX_SHADOW_MAX_FILES`     | `100000`      | Maximum file/directory entries allowed during seeding. |
| `VELIX_SHADOW_MAX_BYTES`     | `2147483648` (2 GB) | Maximum total bytes allowed during seeding. |

### Operational Properties & Limitations

- **No automatic write-back:** Changes made inside the shadow workspace are never written back to the host repository automatically. Modifications are applied only upon explicit invocation of `/apply` with affirmative confirmation.
- **Not an OS-level sandbox:** Shadow workspace provides directory-level filesystem copy isolation. It confines agent tool file operations to the shadow directory, but does not isolate network, IPC, or kernel system calls. For process-level sandboxing, see Sandbox Architecture below.
- **Large projects:** Seeding copies project files (excluding git metadata, virtualenvs, dependencies, and credential stores). Projects exceeding `VELIX_SHADOW_MAX_FILES` or `VELIX_SHADOW_MAX_BYTES` fail closed with `SeedingFailedError`.
- **Platform behavior:** File-descriptor-based directory traversal (`O_DIRECTORY | O_NOFOLLOW`) is enforced on POSIX platforms. Cleanup uses permission-repair fallbacks (`reliable_rmtree`).

---

## Sandbox Architecture

VelixAgent uses a platform-specific sandbox architecture to isolate tool execution, with **macOS and Windows as the only supported platforms**:

*   **macOS (Supported):** Uses Apple Seatbelt (`sandbox-exec`) profile generation.
    *   *Enforced:* Workspace filesystem isolation, network denial (outbound & localhost), `RLIMIT_CPU` limits, execution timeouts, output truncation, secret redaction, and token-based process-tree reaping.
    *   *Process-Tree Containment:* Process-group termination (`os.killpg`) combined with per-execution token tracking (`VELIX_EXECUTION_TOKEN`) sweeps and reaps orphaned, double-forked, and `setsid()` descendants adopted by PID 1 (`launchd`).
*   **Windows (Supported):** Uses native Win32 Job Objects via ctypes (`SetInformationJobObject`).
    *   *Enforced:* Process tree containment (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`), execution timeouts, active process limits, memory limits, output truncation, and secret redaction. **Does not require Administrator privileges.**
    *   *Filesystem & Network Isolation Status:* Native filesystem and network isolation are **unsupported** on Windows Tier 1 (no AppContainer or Windows Filtering Platform rules). Unsupported isolation capabilities are never claimed or mocked.
    *   *Policy Mode Handling on Windows:*
        *   **STRICT Mode:** Fails closed immediately (`SandboxError: Capability 'filesystem_isolation' is required in STRICT mode but is UNSUPPORTED`). Unconfined execution is strictly prevented.
        *   **BALANCED & DEVELOPMENT Modes:** Execution proceeds with Job Object process containment, timeouts, process limits, and memory limits. A structured warning is emitted and a `UNISOLATED_FILESYSTEM` security event is recorded in `SandboxResult.security_events`.
        *   **Network Isolation:** Demanding network isolation (`allow_network=False`) fails closed immediately with `SandboxError: Network isolation is unavailable on Windows Tier 1`.
*   **Linux (Unsupported):** Linux is explicitly unsupported for sandbox execution. The sandbox fails closed immediately with an `UnsupportedPlatformError` (`"Sandbox backend unavailable for platform: Linux"`). It **never** falls back to unrestricted subprocess execution.

---

## What It Does

VelixAgent solves the friction of context-switching between your code editor and a web-based AI chat. It dynamically interacts with your repository, interpreting development requests and autonomously invoking system tools to gather context or execute changes.

Instead of manually copy-pasting code snippets, you simply ask VelixAgent to investigate or modify the codebase. It formulates a plan, leverages its tools to read, search, or edit files, and iteratively works through the task until it reaches a resolution.

## Key Capabilities

- **Autonomous Tool Execution:** Natively uses system tools to read, write, and safely edit files, explore directories, search file contents, and execute shell commands inside your workspace.
- **Iterative Reasoning Loop:** Dynamically adjusts its plan based on command output or file contents, looping through multiple tool calls in a single turn to fully resolve complex tasks.
- **Interactive REPL & One-Shot Mode:** Work conversationally with persistent history using the interactive REPL, or pass a specific task directly via the CLI for instant one-shot execution.
- **Multi-Provider Fallback:** Connects to major LLM providers (including Google Gemini, OpenAI, Anthropic, OpenRouter, and local models like Ollama) with an automatic fallback chain if the primary model encounters errors.
- **Robust Security Constraints:** File operations are strictly sandboxed to prevent arbitrary path traversal, and large outputs are intelligently truncated to optimize the LLM's context window.
- **Shadow Workspace Isolation:** Optionally execute tasks in a disposable copy of your project, keeping the original workspace untouched.

---

## Development

```bash
# Run the full test suite
.venv/bin/pytest -v --tb=short

# Run with coverage
.venv/bin/pytest --cov=velix_agent --cov-report=term-missing

# Lint and format
.venv/bin/ruff check src tests
.venv/bin/ruff format src tests

# Type checking
.venv/bin/mypy
```

---

## License

MIT — see [LICENSE](LICENSE) for details.
