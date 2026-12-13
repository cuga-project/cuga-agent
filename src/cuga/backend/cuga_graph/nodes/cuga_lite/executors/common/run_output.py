"""Format ``run_command`` tool return strings and resolve per-call timeouts."""

import os
import re
import shlex
from typing import Awaitable, Callable, Optional

# Consume whole words so quotes, escapes, and a literal # inside a word stay intact.
_SHELL_SCAN_RE = re.compile(
    r"""(?s)(?P<separator>&&|\|\||\|&|[&;|\n()<>`]|#[^\n]*)|"""
    r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^ \t\n'"\\;&|()<>`])+"""
)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_GREP_COMMANDS = frozenset({"grep", "rg", "egrep", "fgrep"})


def is_grep_or_rg_command(cmd: str) -> bool:
    """Recognize a direct search or a search at the end of a simple pipeline."""
    text = (cmd or "").strip()
    segment_start = 0
    segment_end = len(text)
    for match in _SHELL_SCAN_RE.finditer(text):
        separator = match.group("separator")
        if separator is None:
            continue
        if separator in ("|", "|&"):
            segment_start = match.end()
        elif (separator in (";", "\n") or separator.startswith("#")) and not text[match.end() :].strip():
            segment_end = match.start()
            break
        else:
            # A compound command can return 1 without ever running its search.
            return False
    try:
        tokens = shlex.split(text[segment_start:segment_end])
    except ValueError:
        return False
    for token in tokens:
        if _ENV_ASSIGN_RE.match(token):
            continue
        return os.path.basename(token) in _GREP_COMMANDS
    return False


def _format_timeout_value(timeout: float) -> str:
    if float(timeout).is_integer():
        return str(int(timeout))
    return f"{float(timeout):g}"


def format_run_command_output(
    stdout: str,
    stderr: str = "",
    *,
    backend_error: Optional[str] = None,
    returncode: Optional[int] = None,
    cmd: str = "",
    timed_out: bool = False,
    timeout: Optional[float] = None,
    merged: bool = True,
) -> str:
    """Format ``run_command`` output consistently across all executors.

    With ``merged`` (``advanced_features.run_command_merged_output``):

    - Merges ``stderr`` into ``stdout`` if callers pass them separately.
    - Keeps partial output on timeout and appends a timeout notice.
    - Keeps backend errors separate from measured process exit codes.
    - Reports an unambiguous ``grep`` / ``rg`` exit code 1 with no output as ``"no matches"``.

    Without it, the result keeps the contract the prompts describe: stdout only on
    success, and on failure a ``\\n[stderr]\\n`` block with stderr and the reason.
    """
    notice = None
    if timed_out:
        if timeout is not None:
            notice = f"(command timed out after {_format_timeout_value(timeout)}s)"
        else:
            notice = "(command timed out)"

    if not merged:
        if notice is not None:
            reason = notice
        elif backend_error is not None:
            reason = f"[run_command error] {backend_error}"
        elif returncode not in (None, 0):
            reason = f"(exit code {returncode})"
        else:
            return stdout or "(command completed with no output)"
        detail = f"{stderr.rstrip(chr(10))}\n{reason}" if stderr.strip() else reason
        return f"{stdout}\n[stderr]\n{detail}"

    if stdout and stderr:
        combined = stdout if stdout.endswith("\n") else stdout + "\n"
        combined += stderr
    else:
        combined = stdout or stderr

    if notice is not None:
        if combined:
            return f"{combined.rstrip(chr(10))}\n{notice}"
        return notice

    if backend_error is not None:
        error = f"[run_command error] {backend_error}"
        return f"{combined.rstrip(chr(10))}\n{error}" if combined else error

    if returncode == 1 and not combined.strip() and is_grep_or_rg_command(cmd):
        return "no matches"

    if returncode not in (None, 0):
        exit_line = f"(exit code {returncode})"
        if combined:
            return f"{combined.rstrip(chr(10))}\n{exit_line}"
        return exit_line

    return combined or "(command completed with no output)"


def run_command_merged_output_enabled() -> bool:
    """Whether ``run_command`` returns the merged output shape (off by default until evaluated)."""
    try:
        from cuga.config import settings

        return bool(getattr(settings.advanced_features, "run_command_merged_output", False))
    except Exception:
        return False


def run_command_output_text(merged: bool) -> str:
    """The sentence each executor's ``run_command`` description uses for its return value."""
    if merged:
        return (
            "Returns stdout and stderr together as a plain string, in the order they were written "
            "(appends `(exit code N)` on a non-zero exit, returns `no matches` when grep or rg finds "
            "nothing, and appends `(command timed out after Ns)` after the output so far) — not a dict. "
            "Accepts an optional `timeout` in seconds (clamped to the configured maximum). "
        )
    return "Returns stdout as a plain string (appends `\\n[stderr]\\n...` only on failure) — not a dict. "


def run_command_tool_function(
    run: Callable[[str, Optional[int]], Awaitable[str]], *, merged: bool
) -> Callable[..., Awaitable[str]]:
    """``run_command(cmd)``, or ``run_command(cmd, timeout=None)`` when the merged shape is on.

    The per-call ``timeout`` belongs to the merged shape, so the model sees it only then.
    """
    if merged:

        async def run_command_with_timeout(cmd: str, timeout: Optional[int] = None) -> str:
            """Run a shell command in the workspace and return its output.

            Args:
                cmd: Shell command (e.g. "uv pip install pandas", "node script.js")
                timeout: Optional per-call timeout in seconds (clamped to the configured maximum).
            """
            return await run(cmd, timeout)

        run_command_with_timeout.__name__ = "run_command"
        return run_command_with_timeout

    async def run_command(cmd: str) -> str:
        """Run a shell command in the workspace and return its output.

        Args:
            cmd: Shell command (e.g. "uv pip install pandas", "node script.js")
        """
        return await run(cmd, None)

    return run_command


def run_command_block_cap() -> float:
    """Longest command that fits in a code block: the block limit minus 5 s, at least 5 s.

    A code block is cancelled at ``sandbox_execution_timeout``. A command that stops a
    little earlier returns its own output and timeout notice instead of a lost block.
    """
    try:
        from cuga.config import settings

        block = float(settings.advanced_features.sandbox_execution_timeout)
    except Exception:
        return float("inf")
    return max(5.0, block - 5.0)


def get_run_command_settings() -> tuple[int, int, float]:
    """Return ``(default_timeout, max_timeout, kill_grace_s)`` from settings."""
    try:
        from cuga.config import settings

        adv = getattr(settings, "advanced_features", None)
        default_t = int(getattr(adv, "run_command_default_timeout", 120) or 120)
        max_t = int(getattr(adv, "run_command_max_timeout", 120) or 120)
        raw_grace = getattr(adv, "run_command_kill_grace_s", 1.0)
        grace_s = float(1.0 if raw_grace is None else raw_grace)
    except Exception:
        return 120, 120, 1.0
    if default_t <= 0:
        default_t = 120
    if max_t <= 0:
        max_t = 120
    if grace_s < 0:
        grace_s = 0.0
    return default_t, max_t, grace_s


def resolve_run_command_timeout(
    requested: Optional[float] = None,
    *,
    default_timeout: Optional[int] = None,
    max_timeout: Optional[int] = None,
) -> float:
    """Resolve a per-call timeout against configured default and maximum limits."""
    cfg_default, cfg_max, _ = get_run_command_settings()
    eff_default = float(default_timeout if default_timeout is not None else cfg_default)
    eff_max = float(max_timeout if max_timeout is not None else cfg_max)
    if requested is None or requested <= 0:
        return min(eff_default, eff_max)
    return min(float(requested), eff_max)
