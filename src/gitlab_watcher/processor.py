"""Issue and MR processing logic."""

import logging
import re
import shlex
import os
import queue
import signal
import subprocess
import threading
import time
import shutil
from pathlib import Path
from typing import Any, Callable, Optional

from .config import ProjectConfig
from .constants import (
    AI_TOOL_ERROR_PATTERNS,
    DEFAULT_AI_TOOL_TIMEOUT,
    FORBIDDEN_PATTERNS,
    MAX_BRANCH_LENGTH,
    MAX_AI_LOG_SIZE,
    MAX_DESCRIPTION_LENGTH,
    MAX_DOC_CONTENT_LENGTH,
    MAX_ERROR_SNIPPET_LENGTH,
    MAX_SLUG_LENGTH,
    MAX_TITLE_LENGTH,
    MAX_TOTAL_PROMPT_LENGTH,
    NO_CHANGES_ERROR_HINTS,
    SILENCE_TIMEOUT,
)
from .discord import DiscordWebhook
from .exceptions import GitLabAPIError
from .git_ops import GitOps
from .gitlab_client import GitLabClient, Issue, MergeRequest, Note
from .logging_utils import mask_output_secrets, sanitize_for_log
from .protocols import GitOperations
from .state import StateManager

_thread_cls = threading.Thread

CLAUDE_CLI_TIMEOUT_SECONDS = DEFAULT_AI_TOOL_TIMEOUT


class Processor:
    """Processes issues and MR comments."""

    def __init__(
        self,
        gitlab: GitLabClient,
        discord: DiscordWebhook,
        state: StateManager,
        gitlab_username: str,
        label_in_progress: str,
        label_review: str,
        ai_tool_mode: str = "ollama",
        ai_tool_custom_command: str | list[str] = "",
        ai_tool_timeout: int = DEFAULT_AI_TOOL_TIMEOUT,
        ai_tool_failover_model: str = "",
        default_branch: str = "master",
        git_factory: Callable[[Path], GitOperations] = GitOps,
    ) -> None:
        """Initialize processor.

        Args:
            gitlab: GitLab API client
            discord: Discord webhook client
            state: State manager
            gitlab_username: GitLab username for filtering comments
            label_in_progress: Label for in-progress issues
            label_review: Label for issues under review
            ai_tool_mode: AI tool mode ("ollama", "direct", "custom", "opencode", or "opencode-custom")
            ai_tool_custom_command: Custom command for AI tool (used when mode is "custom")
            ai_tool_timeout: Timeout for AI tool in seconds
            ai_tool_failover_model: Failover model name (empty string = no failover)
            default_branch: Default branch name (default: "master")
            git_factory: Factory function to create GitOperations instances (for dependency injection)
        """
        self.gitlab = gitlab
        self.discord = discord
        self.state = state
        self.gitlab_username = gitlab_username
        self.label_in_progress = label_in_progress
        self.label_review = label_review
        self.ai_tool_mode = ai_tool_mode
        self.ai_tool_custom_command = ai_tool_custom_command
        self.ai_tool_timeout = ai_tool_timeout
        self.ai_tool_failover_model = ai_tool_failover_model
        self.default_branch = default_branch
        self.git_factory = git_factory
        self.logger = logging.getLogger(__name__)
        self._opencode_major_version: Optional[int] = None

    def _sanitize_prompt(self, prompt: str) -> str:
        """Sanitize prompt to prevent command injection.

        Args:
            prompt: The raw prompt string

        Returns:
            Sanitized prompt string

        Raises:
            ValueError: If prompt contains forbidden patterns
        """
        for pattern in FORBIDDEN_PATTERNS:
            match = re.search(pattern, prompt, re.IGNORECASE)
            if match:
                matched_text = match.group(0)
                # Truncate matched text if it's very long
                if len(matched_text) > 100:
                    matched_text = matched_text[:97] + "..."
                raise ValueError(f"Prompt contains forbidden pattern: '{pattern}' (found matching text: '{matched_text}')")

        return prompt

    def _extract_agent_from_labels(self, labels: list[str]) -> tuple[Optional[str], list[str]]:
        """Extract agent name from labels and clean redundant agent labels.

        Args:
            labels: List of label names

        Returns:
            Tuple of (agent_name, cleaned_labels)
        """
        agent_name = None
        cleaned_labels = []
        
        for label in labels:
            match = re.match(r"^agent[:\-](.+)$", label, re.IGNORECASE)
            if match:
                if agent_name is None:
                    agent_name = match.group(1).strip()
            else:
                cleaned_labels.append(label)
                
        if agent_name:
            cleaned_labels.append(f"agent:{agent_name}")
            
        return agent_name, cleaned_labels

    def _validate_issue_title(self, title: str) -> str:
        """Validate and sanitize issue title.

        Args:
            title: The raw issue title

        Returns:
            Validated and sanitized title

        Raises:
            ValueError: If title is empty or invalid
        """
        if not title or not title.strip():
            raise ValueError("Issue title cannot be empty")

        # Truncate to max length
        title = title[:MAX_TITLE_LENGTH]

        # Remove control characters
        title = "".join(c for c in title if c.isprintable())

        return title.strip()

    def _validate_branch_name(self, branch: str) -> str:
        """Validate and sanitize branch name.

        Args:
            branch: The proposed branch name

        Returns:
            Validated branch name
        """
        branch = branch.strip()

        if not branch:
            return "auto-branch"

        # Remove problematic characters for git branch names
        branch = re.sub(r"[^\w\-/.]", "-", branch)

        # Remove consecutive hyphens
        while "--" in branch:
            branch = branch.replace("--", "-")

        # Remove leading/trailing hyphens and dots
        branch = branch.strip("-.")

        # Truncate to max length
        if len(branch) > MAX_BRANCH_LENGTH:
            branch = branch[:MAX_BRANCH_LENGTH]

        return branch or "auto-branch"

    def _validate_ai_binary(self, binary: str) -> str:
        """Validate that the AI tool binary exists and is allowed."""
        # Allow specific known binaries
        ALLOWED_BINARIES = {"ollama", "claude", "opencode", "opencode-run"}
        
        binary_path = Path(binary)
        binary_name = binary_path.name
        
        # Use os.path.realpath to fully resolve symlinks and canonicalize the path
        real_binary_path = os.path.realpath(str(binary_path))
        
        # Strictly define trusted system directories for absolute paths
        # These should generally be non-writable by non-root users
        TRUSTED_BINARY_DIRS = ["/usr/bin", "/usr/local/bin", "/bin", "/snap/bin"]
        
        # If it looks like a path (has slashes) or is absolute
        if "/" in binary or binary_path.is_absolute():
            # Ensure it resides within a trusted system directory
            # SEC-01 fix: use is_relative_to for robust path prefix checking
            is_trusted = any(Path(real_binary_path).is_relative_to(Path(td)) for td in TRUSTED_BINARY_DIRS)
            
            # Also allow binaries within the current user's home (e.g. ~/.local/bin, ~/.opencode/bin)
            # but resolve it first to ensure we compare apples to apples
            trusted_user_dirs = [
                (Path.home() / ".local" / "bin").resolve(),
                (Path.home() / ".opencode" / "bin").resolve(),
            ]
            if not is_trusted and any(Path(real_binary_path).is_relative_to(d) for d in trusted_user_dirs):
                is_trusted = True
            
            # For development/tests, we might want to allow binaries in the current directory
            # or the project root. We check if it's in a safe relative location.
            # (Note: In production, this should be avoided unless absolutely necessary)
            # Remove Path(real_binary_path).is_relative_to(cwd) to prevent path traversal via malicious project repo
            # is_trusted = True
                
            if binary_path.is_symlink():
                path_desc = f"{binary} (symlink -> {real_binary_path})"
            elif str(binary_path) != real_binary_path:
                path_desc = f"{binary} (resolved to {real_binary_path})"
            else:
                path_desc = binary

            if not is_trusted:
                trusted_user_dir_strs = [str(d) for d in trusted_user_dirs]
                raise ValueError(
                    f"AI tool binary located in untrusted directory: {path_desc}. "
                    f"Binary must be in {TRUSTED_BINARY_DIRS} or {trusted_user_dir_strs}"
                )

            if not os.access(real_binary_path, os.X_OK):
                raise ValueError(f"AI tool binary is not executable: {path_desc}")
                
            return real_binary_path

        if binary_name in ALLOWED_BINARIES:
            resolved = shutil.which(binary)
            if resolved:
                # Still check if the resolved path from PATH is trusted
                return self._validate_ai_binary(resolved)
            return binary
            
        # If not in allowed list, check if it exists in PATH
        resolved = shutil.which(binary)
        if not resolved:
            raise ValueError(f"AI tool binary not found or not executable: {binary}")
            
        return self._validate_ai_binary(resolved)

    def _get_instructions(self, continue_instruction: str, is_mr_comment: bool = False) -> str:
        """Generate mandatory instructions for the AI tool."""
        instructions = [
            "YOU ARE AN EXPERT SOFTWARE ENGINEER. FOLLOW THESE MANDATORY RULES:",
            "1. ADHERE STRICTLY TO THE PROJECT DOCUMENTATION (AGENTS.md, CLAUDE.md, CONTRIBUTING.md).",
            "2. BEFORE ANY COMMIT, YOU MUST RUN TESTS AND VERIFY THE BUILD (e.g., pytest, linting).",
            "3. IF TESTS FAIL, DO NOT COMMIT. FIX THE ISSUES FIRST.",
            "4. YOU MUST COMMIT YOUR CHANGES AND PUSH THE BRANCH BEFORE FINISHING.",
            "5. WRITE COMMIT MESSAGES IN ENGLISH, NO CONVENTIONAL PREFIXES (feat/fix/etc).",
            "6. DO NOT ADD CO-AUTHORED-BY SIGNATURES.",
            "7. IF YOU NEED TEMPORARY FILES, YOU MUST USE 'tempfile.TemporaryDirectory()' AS A CONTEXT MANAGER TO ENSURE AUTOMATIC CLEANUP AND SECURE PERMISSIONS. NEVER USE PREDICTABLE PATHS.",
            "8. IF YOU HAVE SUCCESSFULLY COMPLETED THE TASK, YOU MUST INCLUDE `/done` AT THE VERY END OF YOUR RESPONSE."
        ]
        instructions.append(continue_instruction)
        return "\n".join(instructions)

    def _get_opencode_major_version(self) -> int:
        """Detect installed OpenCode major version (cached). Defaults to 2 if unknown."""
        if self._opencode_major_version is not None:
            return self._opencode_major_version

        major_version = 2
        try:
            opencode_bin = self._validate_ai_binary("opencode")
            result = subprocess.run(
                [opencode_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            output = f"{result.stdout}\n{result.stderr}"
            match = re.search(r"\bv?(\d+)\.\d+", output)
            if match:
                major_version = int(match.group(1))
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            self.logger.debug(f"Could not detect OpenCode version, defaulting to v2: {e}")

        self._opencode_major_version = major_version
        return major_version

    def _build_ai_command(self, prompt: str, repo_path: Path, model_override: Optional[str] = None, agent: Optional[str] = None) -> list[str]:
        """Build the command list for the AI tool."""
        if agent:
            trimmed_agent = agent.strip()
            if trimmed_agent.startswith("-") or not re.match(r"^[a-zA-Z0-9 \-_.:/]+$", agent):
                raise ValueError(f"Invalid agent name: {agent}")

        if self.ai_tool_mode == "ollama":
            model_to_use = model_override if model_override else "claude"
            cmd = [self._validate_ai_binary("ollama"), "launch", model_to_use, "--", "-p", "--permission-mode", "acceptEdits", prompt]
        elif self.ai_tool_mode == "direct":
            cmd = [self._validate_ai_binary("claude"), "-p", prompt, "--permission-mode", "acceptEdits"]
            if model_override:
                cmd.extend(["--model", model_override])
        elif self.ai_tool_mode == "opencode":
            opencode_bin = self._validate_ai_binary("opencode")
            if self._get_opencode_major_version() >= 2:
                cmd = [opencode_bin, "--print-logs", "--log-level", "debug", "run"]
                if model_override:
                    cmd.extend(["--model", model_override])
                if agent:
                    cmd.extend(["--agent", agent])
                cmd.extend(["--thinking", prompt])
            else:
                cmd = [opencode_bin, "--print-logs"]
                if model_override:
                    cmd.extend(["--model", model_override])
                if agent:
                    cmd.extend(["--agent", agent])
                cmd.extend(["run", prompt, "--thinking", "--log-level", "DEBUG"])
        elif self.ai_tool_mode in ["opencode-custom", "custom"]:
            if not self.ai_tool_custom_command:
                raise ValueError(f"AI_TOOL_CUSTOM_COMMAND not set for {self.ai_tool_mode} mode")
            
            if isinstance(self.ai_tool_custom_command, list):
                cmd_parts = self.ai_tool_custom_command
            else:
                # Use shlex.split to safely parse the command string into arguments
                cmd_parts = shlex.split(self.ai_tool_custom_command)
                
            if not cmd_parts:
                raise ValueError(f"AI_TOOL_CUSTOM_COMMAND is empty")
                
            # Validate all command parts to prevent argument injection
            # Allow alphanumeric, hyphens, underscores, dots, forward slashes, colons, and placeholders
            # We explicitly exclude any shell metacharacters like &, |, ;, $, etc.
            placeholder_pattern = r"\{prompt\}|\{cwd\}|\{model\}|\{agent\}"
            
            # Whitelist of allowed flags for AI tools
            ALLOWED_AI_FLAGS = {
                "--model", "--thinking", "--log-level", "--print-logs", 
                "--permission-mode", "acceptEdits", "-p", "run", "--", "--agent"
            }
            
            for i, part in enumerate(cmd_parts):
                # Remove placeholders before validation
                cleaned_part = re.sub(placeholder_pattern, "", part)
                # Tightened regex: no spaces in general arguments. 
                # Allowed characters include alphanumeric, hyphens, underscores, dots, forward slashes, and colons.
                if cleaned_part and not re.match(r"^[a-zA-Z0-9\-_./+:]+$", cleaned_part):
                    raise ValueError(f"Invalid character in AI tool command part: {part}. Shell metacharacters and spaces are forbidden in general arguments.")
                
                # If it's a flag (starts with -), check against whitelist
                # Skip the first element (binary) as it is validated separately
                if i > 0 and part.startswith("-") and part not in ALLOWED_AI_FLAGS:
                    # Allow numeric flags like -n 100 or numeric values, and safe flag patterns
                    if not re.match(r"^-?\d+$", part) and not re.match(r"^--?[a-zA-Z0-9\-]+$", part):
                        raise ValueError(f"Unauthorized AI tool flag: {part}")

            # Validate binary
            cmd_parts[0] = self._validate_ai_binary(cmd_parts[0])
            
            model_val = model_override or ""
            agent_val = agent or ""
            
            # Substituted values for custom command.
            # MANDATORY: Placeholders must be separate arguments in the list.
            # String replacement in parts is forbidden to prevent argument injection.
            cmd = []
            placeholders = {"{prompt}", "{cwd}", "{model}", "{agent}"}
            for part in cmd_parts:
                if part == "{prompt}":
                    cmd.append(prompt)
                elif part == "{cwd}":
                    cmd.append(str(repo_path))
                elif part == "{model}":
                    cmd.append(model_val)
                elif part == "{agent}":
                    cmd.append(agent_val)
                elif any(p in part for p in placeholders):
                    # Placeholder found but not as the entire argument
                    raise ValueError(f"AI tool command part contains an embedded placeholder: {part}. Placeholders must be separate arguments.")
                else:
                    cmd.append(part)
        else:
            raise ValueError(f"Unknown AI_TOOL_MODE: {self.ai_tool_mode}")
        return cmd

    def _execute_ai_subprocess(self, cmd: list[str], repo_path: Path) -> tuple[int, str, bool, bool]:
        """Execute the AI tool subprocess and capture output."""
        # Clean environment: only pass necessary variables to the AI tool
        # Avoid leaking sensitive info like GITLAB_TOKEN
        # Use a hardcoded, minimal PATH to prevent environment manipulation
        # HOME and USER are now omitted for better isolation unless needed.
        # Explicitly define LANG and TERM to avoid inheriting manipulated values from os.environ
        env = {
            "CI": "true",
            "PYTHONUNBUFFERED": "1",
            "DEBIAN_FRONTEND": "noninteractive",
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "en_US.UTF-8",
            "TERM": "xterm-256color",
            "CLAUDECODE": "",
        }
        
        # SEC-01 fix: Pass HOME and other essential environment variables
        # so AI tools can find their configuration and cache directories.
        # Only pass HOME, as USERPROFILE, APPDATA, LOCALAPPDATA are generally not needed for Linux daemons.
        if "HOME" in os.environ:
            env["HOME"] = os.environ["HOME"]
        
        # Pass build-related environment variables safely without leaking secrets
        for var in ["JAVA_HOME", "MAVEN_HOME", "M2_HOME", "GRAALVM_HOME"]:
            if var in os.environ:
                env[var] = os.environ[var]
        
        self.logger.info(f"Running AI tool ({self.ai_tool_mode}) with timeout {self.ai_tool_timeout}s")

        process = subprocess.Popen(
            cmd,
            cwd=repo_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            env=env,
            bufsize=1,
            start_new_session=True,
        )

        # [2] Potential ProcessLookupError fix: 
        # pgid is guaranteed to be equal to process.pid on Unix with start_new_session=True.
        # Calling os.getpgid(process.pid) is redundant and can raise ProcessLookupError
        # if the process terminates extremely quickly.
        pgid = process.pid if os.name != "nt" else None
        all_output = []
        output_queue: queue.Queue = queue.Queue()

        def reader(pipe, q):
            try:
                for line in iter(pipe.readline, ""):
                    q.put(line)
            finally:
                pipe.close()

        thread = _thread_cls(
            target=reader, 
            args=(process.stdout, output_queue),
            name=f"AiToolReader-{process.pid}"
        )
        thread.daemon = True
        thread.start()

        start_time = time.time()
        last_activity_time = start_time
        timed_out = False
        silence_timed_out = False

        try:
            while True:
                try:
                    line = output_queue.get(timeout=0.1)
                    all_output.append(line)
                    last_activity_time = time.time()
                    stripped = line.strip()
                    if stripped:
                        self.logger.info(f"[{self.ai_tool_mode}] {stripped}")
                except queue.Empty:
                    if process.poll() is not None:
                        break

                current_time = time.time()
                if current_time - start_time > self.ai_tool_timeout:
                    timed_out = True
                    break
                if current_time - last_activity_time > SILENCE_TIMEOUT:
                    silence_timed_out = True
                    break
        finally:
            try:
                if pgid and hasattr(os, "killpg"):
                    os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass

            try:
                wait_start = time.time()
                while time.time() - wait_start < 2:
                    if process.poll() is not None:
                        break
                    time.sleep(0.1)
                if process.poll() is None:
                    try:
                        if pgid and hasattr(os, "killpg"):
                            os.killpg(pgid, signal.SIGKILL)
                        else:
                            process.kill()
                    except OSError:
                        pass
                    try:
                        process.wait(timeout=1)
                    except Exception:
                        pass
            except OSError as e:
                self.logger.error(f"Error cleaning up process group {pgid}: {e}")

            try:
                process.stdout.close()
            except Exception:
                pass

            # Security: Ensure reader thread is joined to prevent resource leaks
            thread.join(timeout=2)

        full_output = "".join(all_output)
        return process.returncode, full_output, timed_out, silence_timed_out

    def _get_error_snippet(self, output: str, max_chars: int = MAX_ERROR_SNIPPET_LENGTH) -> str:
        """Extract relevant error snippet from AI tool output."""
        patterns = AI_TOOL_ERROR_PATTERNS + NO_CHANGES_ERROR_HINTS + [r"error", r"fail", r"exception", r"traceback"]
        for pattern in patterns:
            match = re.search(pattern, output, re.IGNORECASE)
            if match:
                start = max(0, match.start() - 500)
                end = min(len(output), start + max_chars)
                return f"...[Relevant snippet found at index {start}]...\n" + output[start:end] + "\n..."
        
        return f"...(truncated, showing last {max_chars} chars)...\n" + output[-max_chars:]

    def _analyze_ai_output(self, returncode: int, full_output: str, timed_out: bool, silence_timed_out: bool, cmd: list[str]) -> tuple[bool, str]:
        """Analyze AI tool output for success and error patterns."""
        tool_name = "Claude" if self.ai_tool_mode == "direct" else self.ai_tool_mode
        # Use shlex.join for secure and readable command logging
        truncated_cmd = shlex.join(cmd[:5]) + "..." if len(cmd) > 5 else shlex.join(cmd)
        
        # Dedicated subdirectory for AI logs
        ai_log_dir = self.state.work_dir / "ai_logs"
        try:
            # Use os.makedirs with mode 0o700
            if not ai_log_dir.exists():
                os.makedirs(ai_log_dir, mode=0o700, exist_ok=True)
            
            # Security: Explicitly verify it's a directory and not a symlink
            if ai_log_dir.is_symlink():
                 raise RuntimeError(f"Security risk: {ai_log_dir} is a symbolic link.")
            
            # Ensure permissions are correct even if it already existed
            try:
                st = ai_log_dir.stat()
                if os.name != 'nt' and (st.st_mode & 0o077): # Check if group/other have permissions
                    self.logger.warning(f"AI log directory {ai_log_dir} has insecure permissions ({oct(st.st_mode)}). Attempting to restrict to 0700.")
                    os.chmod(ai_log_dir, 0o700)
            except OSError as e:
                self.logger.warning(f"Failed to restrict permissions for AI log directory {ai_log_dir}: {e}")
        except Exception as e:
            self.logger.error(f"Failed to secure AI log directory: {e}")
            # Fallback to system temp if needed, but we prefer the configured state dir
            pass

        # Cleanup old log files (older than 7 days), throttled to once per day
        if time.time() - getattr(self, "_last_log_cleanup", 0) > 86400:
            self._last_log_cleanup = time.time()
            try:
                from datetime import datetime, timedelta
                for pattern in ["ai_error_*.log", "ai_failure_*.log"]:
                    for f in ai_log_dir.glob(pattern):
                        try:
                            if datetime.fromtimestamp(f.stat().st_mtime) < datetime.now() - timedelta(days=7):
                                f.unlink()
                        except (OSError, FileNotFoundError):
                            continue
            except Exception as e:
                self.logger.warning(f"Failed to cleanup old AI tool log files: {e}")

        # Generate a unique, unpredictable filename for the log
        import secrets
        random_suffix = secrets.token_hex(8)
        
        if timed_out:
            error_log_path = ai_log_dir / f"ai_error_{random_suffix}.log"
            self._write_ai_log(error_log_path, full_output)
            self.logger.error(f"AI tool ({tool_name}) timed out after {self.ai_tool_timeout}s")
            return (False, f"AI tool ({tool_name}) timed out after {self.ai_tool_timeout}s.\nCommand: `{truncated_cmd}`\n\n--- Captured Output ---\n{self._get_error_snippet(full_output)}")

        if silence_timed_out:
            error_log_path = ai_log_dir / f"ai_error_{random_suffix}.log"
            self._write_ai_log(error_log_path, full_output)
            self.logger.error(f"AI tool silence timeout: no output for {SILENCE_TIMEOUT}s")
            return (False, f"AI tool ({tool_name}) silence timeout: no output for {SILENCE_TIMEOUT}s.\nCommand: `{truncated_cmd}`\n\n--- Captured Output ---\n{self._get_error_snippet(full_output)}")

        success = returncode == 0
        is_finished = "/done" in full_output
        
        if success and full_output:
            # Improved robust filtering of AI tool's internal log lines.
            # Filters lines starting with common log levels followed by ISO-like timestamps.
            # Example: "INFO 2026-06-12T10:00:00.000Z"
            log_line_pattern = r"^(INFO|DEBUG|WARN|ERROR)\s+\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2}"
            sanitized_output = "\n".join([
                line for line in full_output.splitlines() 
                if not re.match(log_line_pattern, line.strip())
            ])
            for pattern in AI_TOOL_ERROR_PATTERNS:
                if re.search(pattern, sanitized_output, re.IGNORECASE):
                    # If the AI tool reported completion with /done and exited with 0,
                    # we trust it even if some error-like patterns (e.g. "Permission denied") 
                    # appeared in the logs (often from secondary commands like mvnw).
                    if is_finished:
                        self.logger.warning(f"AI tool finished with /done but output contained suspicious pattern '{pattern}'. Ignoring as it exited with 0.")
                        continue

                    error_lines = [line.strip() for line in sanitized_output.splitlines() if re.search(pattern, line, re.IGNORECASE)]
                    error_summary = error_lines[0] if error_lines else pattern
                    error_log_path = ai_log_dir / f"ai_error_{random_suffix}.log"
                    self._write_ai_log(error_log_path, full_output)
                    self.logger.error(f"AI tool error pattern detected: exit code 0 but output contains '{pattern}'. Summary: {error_summary}. Full log: {error_log_path}")
                    return (False, f"AI tool execution failed (error pattern detected: '{pattern}')\nError summary: {error_summary}\nFull log: {error_log_path}\nExit code: {returncode}\nOutput snippet:\n{self._get_error_snippet(full_output)}")
        
        if not success:
            error_log_path = ai_log_dir / f"ai_failure_{random_suffix}.log"
            self._write_ai_log(error_log_path, full_output)
            self.logger.error(f"AI tool failed (rc {returncode}). Full log: {error_log_path}")
            return (False, f"AI tool execution failed (Exit code: {returncode})\nFull log: {error_log_path}\nOutput snippet:\n{self._get_error_snippet(full_output)}")
        
        return True, full_output

    def _write_ai_log(self, path: Path, output: str) -> None:
        """Write AI tool output to a log file, with size limiting.

        Args:
            path: Path to the log file
            output: Full output string
        """
        try:
            # Check size in bytes (approximate for UTF-8)
            encoded_output = output.encode("utf-8", errors="replace")
            if len(encoded_output) > MAX_AI_LOG_SIZE:
                # Truncate: keep first half and last half of the limit
                half_limit = MAX_AI_LOG_SIZE // 2
                truncated_encoded = (
                    encoded_output[:half_limit] 
                    + b"\n\n... (output truncated due to size limit) ...\n\n" 
                    + encoded_output[-half_limit:]
                )
                final_output = truncated_encoded.decode("utf-8", errors="replace")
            else:
                final_output = output

            # Security: Use os.open with O_NOFOLLOW and O_CREAT to prevent symlink attacks.
            # We create the file with 0600 permissions.
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            
            fd = os.open(
                str(path), 
                flags, 
                0o600
            )
            try:
                # Explicitly enforce permissions immediately after opening
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, 0o600)
            except Exception:
                os.close(fd)
                raise

            with os.fdopen(fd, 'w', encoding='utf-8', errors='replace') as f:
                f.write(mask_output_secrets(final_output))
        except Exception as e:
            self.logger.error(f"Failed to write AI log to {path}: {e}")

    def _run_ai_tool(self, prompt: str, repo_path: Path, model_override: Optional[str] = None, agent: Optional[str] = None) -> tuple[bool, str]:
        """Run AI tool CLI with a prompt based on configured mode."""
        try:
            safe_prompt = self._sanitize_prompt(prompt)
            
            # Overall prompt length safety limit
            if len(safe_prompt) > MAX_TOTAL_PROMPT_LENGTH:
                self.logger.warning(f"Combined prompt too long ({len(safe_prompt)} chars), truncating to {MAX_TOTAL_PROMPT_LENGTH}")
                truncation_message = "\n\n... (prompt truncated due to length limits)"
                # Ensure the final length including the message does not exceed the max
                safe_prompt = safe_prompt[:MAX_TOTAL_PROMPT_LENGTH - len(truncation_message)] + truncation_message

            cmd = self._build_ai_command(safe_prompt, repo_path, model_override, agent)
            returncode, full_output, timed_out, silence_timed_out = self._execute_ai_subprocess(cmd, repo_path)
            return self._analyze_ai_output(returncode, full_output, timed_out, silence_timed_out, cmd)
        except ValueError as e:
            return False, f"Prompt or command validation failed: {e}"
        except FileNotFoundError:
            return False, f"AI tool binary not found or not executable"
        except subprocess.SubprocessError as e:
            return False, f"AI tool subprocess error: {e}"
        except OSError as e:
            return False, f"AI tool system error: {e}"
        except Exception as e:
            msg = f"AI tool execution failed unexpectedly ({self.ai_tool_mode}): {str(e)}"
            self.logger.exception(msg)
            return False, msg


    def _should_failover(self, error_output: str) -> bool:
        """Check if an error output indicates a failover should be attempted.

        Args:
            error_output: The error output from AI tool

        Returns:
            True if failover should be attempted, False otherwise
        """
        for pattern in AI_TOOL_ERROR_PATTERNS:
            if re.search(pattern, error_output, re.IGNORECASE):
                self.logger.info(f"Failover triggered: error matches pattern '{pattern}'")
                return True

        if "524" in error_output and "Provider returned error" in error_output:
            self.logger.info("Failover triggered: 524 Provider returned error detected")
            return True

        return False

    def _run_ai_tool_with_failover(self, prompt: str, repo_path: Path, agent: Optional[str] = None) -> tuple[bool, str]:
        """Run AI tool with failover capability.
 
         Args:
             prompt: The prompt for AI tool
             repo_path: Path to the repository
             agent: Name of the active OpenCode agent
 
         Returns:
             Tuple of (success, output)
         """
        self.logger.info("Attempting AI tool execution with default configuration")
        success, output = self._run_ai_tool(prompt, repo_path, model_override=None, agent=agent)

        if success:
            self.logger.info("AI tool execution successful with default configuration")
            return True, output

        if not self._should_failover(output):
            self.logger.info("Error not eligible for failover, returning failure")
            # UX-01 fix: Callers (process_issue/process_comment) already notify Discord
            # on failure. Removing redundant notification here to avoid noise.
            return False, output

        if not self.ai_tool_failover_model:
            self.logger.info("No failover model configured, returning original failure")
            return False, output

        self.logger.info(f"Attempting failover to model: {self.ai_tool_failover_model}")

        success, output = self._run_ai_tool(prompt, repo_path, model_override=self.ai_tool_failover_model, agent=agent)

        if success:
            self.logger.info(f"Failover successful using model: {self.ai_tool_failover_model}")
            return True, output

        self.logger.error(f"Failover failed with model: {self.ai_tool_failover_model}")

        self.discord.notify_error(
            "AI Tool",
            f"Both default and failover models failed",
            details=f"Default model failed.\nFailover model '{self.ai_tool_failover_model}' also failed.\n\nError output:\n{self._get_error_snippet(output)}"
        )

        return False, output

    def process_issue(
        self,
        project: ProjectConfig,
        issue: Issue,
        is_retry: bool = False,
    ) -> bool:
        """Process an issue: create branch, run Claude, push, create MR.

        Args:
            project: Project configuration
            issue: The issue to process

        Returns:
            True if successful, False otherwise
        """
        try:
            git = self.git_factory(project.path)

            # Extract agent from labels and clean redundant agent labels.
            agent_name, cleaned_labels = self._extract_agent_from_labels(issue.labels)
            issue.labels = cleaned_labels
            
            # Read project documentation files
            doc_content = self._read_project_docs(project.path)

            # Validate issue title
            try:
                validated_title = self._validate_issue_title(issue.title)
            except ValueError as e:
                self.logger.error(f"Invalid issue title: {e}")
                self.discord.notify_error(
                    project.name,
                    f"Invalid issue title: {e}",
                )
                return False

            # Generate and validate branch name
            # Use static method directly
            slug = GitOps.generate_slug(validated_title, max_length=MAX_SLUG_LENGTH)
            branch = self._validate_branch_name(f"{issue.iid}-{slug}")

            self.logger.info(
                f"[{project.name}] Processing issue #{issue.iid}: {sanitize_for_log(validated_title)}"
            )
            self.logger.debug(f"[{project.name}] Creating branch: {branch}")

            self.discord.notify_issue_started(
                project.name,
                validated_title,
                issue.web_url,
                branch,
                is_retry=is_retry,
                agent=agent_name,
            )

            # Add "In progress" label
            self.gitlab.update_issue_labels(
                project.project_id,
                issue.iid,
                issue.labels + [self.label_in_progress],
            )

            # Create branch
            try:
                if not is_retry:
                    self.logger.info(f"[{project.name}] Preparing repository (fetch/checkout/pull)")
                    git.fetch()
                    git.checkout(self.default_branch)
                    git.pull()
                else:
                    self.logger.info(f"[{project.name}] Retrying issue: skipping default branch preparation")
            except Exception as e:
                self.logger.error(f"[{project.name}] Git preparation failed: {str(e)}")
                self.discord.notify_error(
                    project.name,
                    f"Git preparation failed on branch `{self.default_branch}` (fetch/checkout/pull)",
                    details=str(e),
                )
                return False

            if git.branch_exists(branch):
                self.logger.info(f"[{project.name}] Switching to existing branch: {branch}")
            else:
                self.logger.info(f"[{project.name}] Creating branch: {branch}")
            
            success, error = git.checkout(branch, create=True)
            if not success:
                self.logger.error(f"[{project.name}] Could not create branch {branch}: {error}")
                self.discord.notify_error(
                    project.name,
                    f"Could not create branch `{branch}`",
                    details=error,
                )
                return False

            # Check for previous work on this branch (e.g. from a timed-out run)
            continue_instruction = ""
            has_unpushed = git.has_unpushed_commits(branch)
            has_uncommitted = git.has_uncommitted_changes()
            if has_uncommitted:
                continue_instruction = (
                    "\n\nNote: This branch has uncommitted changes from a previous run. "
                    "Please review them with git diff and git status, commit all changes, "
                    "then push the branch and continue from where the previous work left off. "
                    "Do not start over."
                )
            elif has_unpushed:
                continue_instruction = (
                    "\n\nNote: This branch already has previous work (commits exist but not pushed). "
                    "Please review the current state with git log and git diff, "
                    "push the existing commits, then continue from where the previous work left off. "
                    "Do not start over."
                )

            # Build prompt for Claude (truncate description if too long)
            description = issue.description or ""
            if len(description) > MAX_DESCRIPTION_LENGTH:
                description = description[:MAX_DESCRIPTION_LENGTH]

            prompt = f"""{self._get_instructions(continue_instruction)}

        === PROJECT DOCUMENTATION ===
        {doc_content}

        === TASK ===
        You are working on issue #{issue.iid}: {validated_title}

        Issue description:
        {description}"""

            # Snapshot HEAD so we can detect whether the LLM made any new commits
            pre_ai_commit = git.get_current_commit()

            # Run AI tool
            try:
                self.logger.info(f"[{project.name}] Starting AI tool for issue #{issue.iid}")
                success, output = self._run_ai_tool_with_failover(prompt, project.path, agent=agent_name)
                
                if not success:
                    self.logger.error(f"[{project.name}] AI tool failed for issue #{issue.iid}: {output}")
                    self.discord.notify_error(
                        project.name,
                        f"AI tool failed for issue #{issue.iid}",
                        details=output,
                    )
                    return False

                self.logger.info(f"[{project.name}] AI tool completed successfully for issue #{issue.iid}")
                # Determine whether the LLM actually produced any work
                post_ai_commit = git.get_current_commit()
                has_new_commits = post_ai_commit and post_ai_commit != pre_ai_commit
                has_uncommitted = git.has_uncommitted_changes()
                
                # Check if branch has any commits compared to master.
                # This is important for retries where work was done in a previous run.
                has_any_commits = git.has_unpushed_work(self.default_branch)
                
                llm_made_changes = has_new_commits or has_uncommitted or has_any_commits
                is_finished = "/done" in output


                if not llm_made_changes:
                    self.logger.info(f"[{project.name}] AI tool made no changes for issue #{issue.iid}")
                else:
                    # If LLM says it's done but left uncommitted changes, try a mop-up run
                    if is_finished and has_uncommitted:
                        self.logger.info(f"[{project.name}] AI tool claims it is done but left uncommitted changes. Attempting mop-up.")
                        mop_up_prompt = (
                            "It looks like you completed the task but forgot to commit and push your changes. "
                            "Please review your changes with `git status` and `git diff`, run tests to be sure, "
                            "then commit with a descriptive message and push the branch."
                        )
                        success_mop, output_mop = self._run_ai_tool_with_failover(mop_up_prompt, project.path, agent=agent_name)
                        if success_mop:
                            has_uncommitted = git.has_uncommitted_changes()
                            output = output_mop # Update output for later analysis

                    # Safety check: if there are still uncommitted changes, the LLM failed its task
                    if has_uncommitted:
                        self.logger.error(f"[{project.name}] AI tool left uncommitted changes for issue #{issue.iid}")
                        self.discord.notify_error(
                            project.name,
                            f"AI tool failed to commit changes for issue #{issue.iid}",
                            details="The AI tool made changes but did not commit them. The watcher will not commit on its behalf to avoid poor commit messages."
                        )
                        return False

                    # If the LLM committed but didn't push, we provide a safety net push
                    if git.has_unpushed_commits(branch):
                        self.logger.info(f"[{project.name}] Pushing unpushed commits for issue #{issue.iid} (safety net)")
                        if not git.push("origin", branch, set_upstream=True):
                            self.logger.error(f"[{project.name}] Failed to push changes for issue #{issue.iid}")
                            self.discord.notify_error(
                                project.name,
                                f"Failed to push changes for issue #{issue.iid}",
                                details="Git push returned failure. No changes were pushed to remote.",
                            )
                            return False
                    else:
                        self.logger.info(f"[{project.name}] All changes already pushed by AI tool for issue #{issue.iid}")

                # Create MR, or reuse existing one if already open for this branch
                mr = None
                try:
                    mr = self.gitlab.create_merge_request(
                        project.project_id,
                        source_branch=branch,
                        target_branch=self.default_branch,
                        title=issue.title,
                        description=f"{issue.description}\n\nCloses #{issue.iid}",
                        labels=issue.labels,
                    )
                except GitLabAPIError as api_err:
                    if api_err.status_code == 409:
                        # GitLab 409: an open MR already exists for this branch.
                        # This is not an error — find and reuse the existing MR.
                        self.logger.info(
                            f"[{project.name}] MR already exists for branch `{branch}` (HTTP 409) "
                            "— reusing the existing open MR"
                        )
                        open_mrs = self.gitlab.get_merge_requests(
                            project.project_id,
                            state="opened",
                        )
                        mr = next((m for m in open_mrs if m.source_branch == branch), None)
                    
                    if mr is None:
                        self.logger.error(f"[{project.name}] GitLab API Error during MR creation/lookup: {api_err}")
                        self.discord.notify_error(
                            project.name,
                            f"GitLab API Error during MR creation/lookup (issue #{issue.iid})",
                            details=f"Status Code: {api_err.status_code}\nMessage: {api_err.message}",
                        )
                        return False

                if mr:
                    clean_labels = [l for l in issue.labels if l != self.label_in_progress]
                    if llm_made_changes:
                        # Track the MR we just created so the watcher knows it's ours
                        self.state.add_tracked_mr(project.project_id, mr.iid, mr.source_branch, created_by_watcher=True, agent=agent_name)
                        # Move to Review
                        self.gitlab.update_issue_labels(
                            project.project_id,
                            issue.iid,
                            clean_labels + [self.label_review],
                        )
                        self.discord.notify_mr_created(
                            project.name,
                            issue.title,
                            mr.web_url,
                            issue.iid,
                        )
                    else:
                        self.logger.info(f"[{project.name}] AI tool made no changes for issue #{issue.iid} - moving to Review with AI-No-Changes label")
                        self.gitlab.update_issue_labels(
                            project.project_id,
                            issue.iid,
                            clean_labels + [self.label_review, "AI-No-Changes"],
                        )
                        self.discord.notify_no_changes_needed(
                            project.name,
                            issue.title,
                            mr.web_url,
                        )
                else:
                    self.discord.notify_error(
                        project.name,
                        f"MR creation failed for issue #{issue.iid}",
                    )
                    return False
                return True
            except Exception as e:
                self.logger.error(f"[{project.name}] Unexpected error during AI tool execution: {str(e)}")
                self.discord.notify_error(
                    project.name,
                    f"Unexpected error during AI tool execution (issue #{issue.iid})",
                    details=str(e),
                )
                return False
        except Exception as e:
            self.logger.error(f"[{project.name}] Critical error in process_issue: {str(e)}")
            self.discord.notify_error(
                project.name,
                f"Critical error in process_issue (issue #{issue.iid})",
                details=str(e),
            )
            return False
        finally:
            self.state.set_processing(project.project_id, False)

    def _read_project_docs(self, repo_path: Path) -> str:
        """Read relevant project documentation files (CLAUDE.md, ARCHITECTURE.md, etc)."""
        combined_content = ""
        doc_files = ["CLAUDE.md", "CONTRIBUTING.md", "ARCHITECTURE.md", "README.md"]
        repo_root = repo_path.resolve()

        for doc_file in doc_files:
            p = repo_path / doc_file
            if p.is_symlink():
                self.logger.warning(f"Skipping symlinked documentation file for security: {doc_file}")
                continue
            if not p.is_file():
                continue
            try:
                resolved = p.resolve()
                if not resolved.is_relative_to(repo_root):
                    self.logger.warning(f"Skipping documentation file resolving outside repo: {doc_file}")
                    continue
                content = resolved.read_text(encoding="utf-8")
                combined_content += f"--- {doc_file} ---\n{content}\n\n"
            except Exception as e:
                self.logger.warning(f"Failed to read {doc_file}: {e}")
        
        if len(combined_content) > MAX_DOC_CONTENT_LENGTH:

            self.logger.warning(f"Project documentation content too long ({len(combined_content)} chars), truncating to {MAX_DOC_CONTENT_LENGTH}")
            combined_content = combined_content[:MAX_DOC_CONTENT_LENGTH] + "\n\n...(documentation truncated due to length limits)"
            
        return combined_content

    def process_comment(
        self,
        project: ProjectConfig,
        mr: MergeRequest,
        note_id: int,
        comment: str,
        discussion_id: str = "",
    ) -> bool:
        """Process an MR comment: checkout branch, run Claude, push.

        Args:
            project: Project configuration
            mr: The merge request
            comment: The comment to process

        Returns:
            True if successful, False otherwise
        """
        try:
            git = self.git_factory(project.path)

            # Resolve agent from MR labels or state file
            agent_name, cleaned_mr_labels = self._extract_agent_from_labels(mr.labels)
            if sorted(mr.labels) != sorted(cleaned_mr_labels):
                self.logger.info(f"[{project.name}] Cleaning up redundant agent labels for MR !{mr.iid}")
                try:
                    self.gitlab.update_merge_request_labels(project.project_id, mr.iid, cleaned_mr_labels)
                except Exception as label_err:
                    self.logger.warning(f"[{project.name}] Failed to update MR labels: {label_err}")
                mr.labels = cleaned_mr_labels

            if not agent_name:
                state = self.state.load(project.project_id)
                mr_info = state.tracked_mrs.get(str(mr.iid))
                if mr_info:
                    agent_name = mr_info.get("agent")

            if agent_name:
                self.state.add_tracked_mr(
                    project.project_id,
                    mr.iid,
                    mr.source_branch,
                    created_by_watcher=False,
                    agent=agent_name,
                )

            # Read project documentation files
            doc_content = self._read_project_docs(project.path)

            agent_line = f"Agent: `{agent_name}`\n" if agent_name else ""
            self.discord.send(
                f"🤖 **Processing Comment** [{project.name}]\n"
                f"{agent_line}"
                f"[{mr.title}]({mr.web_url})\n\n"
                f"Starting to work on: {comment}"
            )

            # Add eyes emoji to indicate processing has started
            self.gitlab.create_note_award_emoji(project.project_id, mr.iid, note_id, "eyes", discussion_id=discussion_id)

            # Switch to MR branch
            try:
                self.logger.info(f"[{project.name}] Preparing repository (fetch/checkout/pull)")
                git.fetch()
                git.checkout(mr.source_branch)
                git.pull("origin", mr.source_branch)
            except Exception as e:
                self.logger.error(f"[{project.name}] Git preparation failed: {str(e)}")
                self.gitlab.create_note_award_emoji(project.project_id, mr.iid, note_id, "x", discussion_id=discussion_id)
                self.discord.notify_error(
                    project.name,
                    f"Git preparation failed on branch `{mr.source_branch}` (fetch/checkout/pull)",
                    details=str(e),
                )
                return False

            # Build prompt for Claude
            continue_instruction = ""
            has_unpushed = git.has_unpushed_commits(mr.source_branch)
            has_uncommitted = git.has_uncommitted_changes()
            if has_uncommitted:
                continue_instruction = (
                    "\n\nNote: This branch has uncommitted changes from a previous run. "
                    "Please review them with git diff and git status, commit all changes, "
                    "then push the branch and continue from where the previous work left off. "
                    "Do not start over."
                )
            elif has_unpushed:
                continue_instruction = (
                    "\n\nNote: This branch already has previous work (commits exist but not pushed). "
                    "Please review the current state with git log and git diff, "
                    "push the existing commits, then continue from where the previous work left off. "
                    "Do not start over."
                )

            prompt = f"""{self._get_instructions(continue_instruction, is_mr_comment=True)}

            === PROJECT DOCUMENTATION ===
            {doc_content}

            === TASK ===
            You are working on a merge request titled: {mr.title}
            Branch: {mr.source_branch}

            A reviewer left this feedback:
            {comment}"""

            # Snapshot HEAD so we can detect whether the LLM made any new commits
            pre_ai_commit = git.get_current_commit()

            # Run AI tool
            try:
                self.logger.info(f"[{project.name}] Starting AI tool for merge request !{mr.iid}")
                success, output = self._run_ai_tool_with_failover(prompt, project.path, agent=agent_name)
                
                if not success:
                    self.logger.error(f"[{project.name}] AI tool failed for MR !{mr.iid}: {output}")
                    self.gitlab.create_note_award_emoji(project.project_id, mr.iid, note_id, "x", discussion_id=discussion_id)
                    self.discord.notify_error(
                        project.name,
                        f"AI tool failed for merge request !{mr.iid}",
                        details=output,
                    )
                    return False

                self.logger.info(f"[{project.name}] AI tool completed successfully for MR !{mr.iid}")

                # Cleanup processing emoji if it was set
                self.gitlab.delete_note_award_emoji(project.project_id, mr.iid, note_id, "eyes")

                # Determine whether the LLM actually produced any work
                post_ai_commit = git.get_current_commit()
                has_new_commits = post_ai_commit and post_ai_commit != pre_ai_commit
                has_uncommitted = git.has_uncommitted_changes()
                llm_made_changes = has_new_commits or has_uncommitted
                is_finished = "/done" in output

                if not llm_made_changes and not is_finished:
                    # Distinguish: intentional no-op vs silent failure
                    suspected_error_pattern = None
                    for hint in NO_CHANGES_ERROR_HINTS:
                        if re.search(hint, output, re.IGNORECASE):
                            suspected_error_pattern = hint
                            break

                    if suspected_error_pattern:
                        self.logger.error(
                            f"[{project.name}] AI tool made no changes for MR !{mr.iid} and output "
                            f"contains a suspected error indicator ('{suspected_error_pattern}'). "
                            "Treating as failure."
                        )
                        self.gitlab.create_note_award_emoji(
                            project.project_id, mr.iid, note_id, "x", discussion_id=discussion_id
                        )
                        # Include a short excerpt so the team can see what went wrong
                        output_excerpt = output[-1000:] if len(output) > 1000 else output
                        self.discord.notify_error(
                            project.name,
                            f"AI tool made no changes for MR !{mr.iid} — possible silent failure",
                            details=output_excerpt,
                        )
                        return False

                    # Clean output, no error hints → LLM reviewed and found nothing to do
                    self.logger.info(
                        f"[{project.name}] AI tool made no changes for MR !{mr.iid} "
                        "and output contains no error indicators — treating as no-op review."
                    )
                    # The 'eyes' emoji added at the start of processing remains as the marker.
                    # If the comment is part of a discussion thread, reply to explain.
                    if discussion_id:
                        self.gitlab.create_note_reply(
                            project.project_id,
                            mr.iid,
                            discussion_id,
                            "\u2705 Reviewed. No code changes were necessary to address this feedback.",
                        )
                    self.discord.notify_no_changes_needed(
                        project.name,
                        mr.title,
                        mr.web_url,
                    )
                    return True

                # If LLM says it's done but left uncommitted changes, try a mop-up run
                if is_finished and has_uncommitted:
                    self.logger.info(f"[{project.name}] AI tool claims it is done but left uncommitted changes for MR !{mr.iid}. Attempting mop-up.")
                    mop_up_prompt = (
                        "It looks like you completed the task but forgot to commit and push your changes. "
                        "Please review your changes with `git status` and `git diff`, run tests to be sure, "
                        "then commit with a descriptive message and push the branch."
                    )
                    success_mop, output_mop = self._run_ai_tool_with_failover(mop_up_prompt, project.path, agent=agent_name)
                    if success_mop:
                        has_uncommitted = git.has_uncommitted_changes()
                        output = output_mop

                # Safety check: if there are still uncommitted changes, the LLM failed its task
                if has_uncommitted:
                    self.logger.error(f"[{project.name}] AI tool left uncommitted changes for MR !{mr.iid}")
                    self.gitlab.create_note_award_emoji(project.project_id, mr.iid, note_id, "x", discussion_id=discussion_id)
                    self.discord.notify_error(
                        project.name,
                        f"AI tool failed to commit changes for MR !{mr.iid}",
                        details="The AI tool made changes but did not commit them. The watcher will not commit on its behalf to avoid poor commit messages."
                    )
                    return False

                # If the LLM already pushed, we skip git.push
                if not git.has_unpushed_commits(mr.source_branch):
                    self.logger.info(f"[{project.name}] No unpushed work found for MR !{mr.iid} - assuming already pushed by AI tool.")
                else:
                    # Push changes (safety net)
                    if not git.push("origin", mr.source_branch):
                        self.logger.error(f"[{project.name}] Failed to push changes for MR !{mr.iid}")
                        self.gitlab.create_note_award_emoji(project.project_id, mr.iid, note_id, "x", discussion_id=discussion_id)
                        self.discord.notify_error(
                            project.name,
                            f"Failed to push changes for MR !{mr.iid}",
                        )
                        return False

                success = self.gitlab.create_note_award_emoji(
                    project.project_id, 
                    mr.iid,
                    note_id, 
                    "white_check_mark",
                    discussion_id=discussion_id
                )
                
                if not success and discussion_id:
                    self.logger.warning(f"Failed to add emoji to note {note_id}, using fallback reply to discussion {discussion_id}.")
                    self.gitlab.create_note_reply(
                        project.project_id,
                        mr.iid,
                        discussion_id,
                        "Handled by AI bot ✅"
                    )
                self.discord.notify_changes_applied(
                    project.name,
                    mr.title,
                    mr.web_url,
                )
                return True
            except Exception as e:
                self.logger.error(f"[{project.name}] Unexpected error during AI tool execution: {str(e)}")
                self.discord.notify_error(
                    project.name,
                    f"Unexpected error during AI tool execution (MR !{mr.iid})",
                    details=str(e),
                )
                return False
        except Exception as e:
            self.logger.error(f"[{project.name}] Critical error in process_comment: {str(e)}")
            self.discord.notify_error(
                project.name,
                f"Critical error in process_comment (MR !{mr.iid})",
                details=str(e),
            )
            return False
        finally:
            self.state.set_processing(project.project_id, False)


    def cleanup_after_merge(
        self,
        project: ProjectConfig,
        branch: str,
        mr_title: str,
        mr_url: str,
        mr_iid: Optional[int] = None,
    ) -> None:
        """Cleanup after MR merge: switch to default branch, delete branch.

        Args:
            project: Project configuration
            branch: The merged branch name
            mr_title: The MR title
            mr_url: The MR URL
            mr_iid: Optional MR IID for specific state cleanup
        """
        git = self.git_factory(project.path)

        self.discord.notify_mr_merged(project.name, mr_title, mr_url)

        # Switch to default branch and pull
        git.checkout(self.default_branch)
        git.pull()

        # Delete branch
        if branch:
            git.delete_branch(branch, force=True)
            self.discord.notify_cleanup_complete(project.name, branch)

        # Reset specific MR state if IID is provided, otherwise we rely on the caller or reset
        if mr_iid is not None:
            self.state.remove_tracked_mr(project.project_id, mr_iid)
        else:
            # Legacy behavior: reset EVERYTHING if no IID provided
            # (though Watcher now always tries to be specific)
            self.state.reset(project.project_id)


__all__ = [
    "Processor",
    "MAX_TITLE_LENGTH",
    "MAX_DESCRIPTION_LENGTH",
    "MAX_SLUG_LENGTH",
    "MAX_BRANCH_LENGTH",
    "CLAUDE_CLI_TIMEOUT_SECONDS",
    "AI_TOOL_ERROR_PATTERNS",
    "SILENCE_TIMEOUT",
    "MAX_ERROR_SNIPPET_LENGTH",
]
