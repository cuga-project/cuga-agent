"""Parse `/command` results for the shell tool and split-stream callers."""

from dataclasses import dataclass
import re
from typing import Any

from ..common.run_output import format_run_command_output


@dataclass(frozen=True)
class CommandOutput:
    combined: str
    stdout: str
    stderr: str
    failure: dict[str, Any] | None

    @property
    def failure_detail(self) -> str:
        assert self.failure is not None
        return str(self.failure.get("evalue") or self.failure.get("ename") or "command failed")

    def as_split_output(self) -> tuple[str, str, bool]:
        """Keep the existing filesystem and skill bootstrap result format."""
        stderr = self.stderr
        if self.failure:
            stderr = f"{stderr}\n[exit] {self.failure_detail}".strip()
        return self.stdout, stderr, bool(self.failure)

    def format(self, cmd: str, timeout: float, *, merged: bool = True) -> str:
        """The tool result: the ordered stream when ``merged``, else stdout and a [stderr] block."""
        out, err = (self.combined, "") if merged else (self.stdout, self.stderr)
        if not self.failure:
            return format_run_command_output(out, err, merged=merged)
        failure_kind = self.failure.get("ename")
        if failure_kind == "CommandTimeout":
            return format_run_command_output(out, err, timed_out=True, timeout=timeout, merged=merged)

        if failure_kind == "CommandError":
            exit_code = self.failure.get("exit_code")
            if type(exit_code) is not int:
                # Older sandbox-api versions only send the process status in evalue.
                match = re.fullmatch(r"exit status (-?\d+)", self.failure_detail)
                exit_code = int(match[1]) if match else None
            if exit_code:
                return format_run_command_output(out, err, returncode=exit_code, cmd=cmd, merged=merged)

        # Keep backend diagnostics when the stream never reported a process exit.
        return format_run_command_output(out, err, backend_error=self.failure_detail, merged=merged)
