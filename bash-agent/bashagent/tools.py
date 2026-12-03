"""Tools the model can call, and the guarded runner that executes them."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import safety

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": (
                "Run a bash command on the user's Linux machine and return its exit code and output. "
                "Use non-interactive forms (e.g. `top -bn1`, `git --no-pager log`). "
                "Commands that change the system are shown to the user for approval first."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The bash command to run."},
                    "explanation": {"type": "string", "description": "One short sentence on why this command is needed."},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file and return its contents (truncated if large).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Path of the file to read."}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a text file. The user must approve every write.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path of the file to write."},
                    "content": {"type": "string", "description": "Full new contents of the file."},
                },
                "required": ["path", "content"],
            },
        },
    },
]


@dataclass
class Approval:
    approved: bool
    command: Optional[str] = None  # possibly edited by the user


# Called with (title, details, risk_reason); returns the user's decision.
Approver = Callable[[str, str, str], Approval]


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    return f"{text[:head]}\n... [{len(text) - limit} characters omitted] ...\n{text[-tail:]}"


_CD = re.compile(r"^\s*cd(?:\s+(.+?))?\s*$")


class ToolRunner:
    def __init__(
        self,
        approver: Approver,
        *,
        cwd: Optional[str] = None,
        timeout: int = 120,
        max_output_chars: int = 8000,
        audit_log: Optional[Path] = None,
        confirm_all: bool = False,
        dry_run: bool = False,
        on_event: Callable[[str, str], None] = lambda kind, text: None,
    ):
        self.approver = approver
        self.cwd = os.path.abspath(cwd or os.getcwd())
        self.timeout = timeout
        self.max_output_chars = max_output_chars
        self.audit_log = audit_log
        self.confirm_all = confirm_all
        self.dry_run = dry_run
        self.on_event = on_event

    # ---- audit ---------------------------------------------------------------

    def _audit(self, **entry) -> None:
        if not self.audit_log:
            return
        entry = {"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "cwd": self.cwd, **entry}
        try:
            self.audit_log.parent.mkdir(parents=True, exist_ok=True)
            with open(self.audit_log, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")
        except OSError:
            pass  # auditing must never break the session

    # ---- dispatch --------------------------------------------------------------

    def run(self, name: str, arguments: dict) -> str:
        if "_invalid_json" in arguments:
            return "Error: the tool arguments were not valid JSON. Call the tool again with valid JSON arguments."
        try:
            if name == "run_command":
                return self.run_command(str(arguments.get("command", "")), str(arguments.get("explanation", "")))
            if name == "read_file":
                return self.read_file(str(arguments.get("path", "")))
            if name == "write_file":
                return self.write_file(str(arguments.get("path", "")), str(arguments.get("content", "")))
        except Exception as err:  # report tool failures back to the model, never crash
            return f"Error: {type(err).__name__}: {err}"
        return f"Error: unknown tool '{name}'. Available tools: run_command, read_file, write_file."

    def _resolve(self, path: str) -> str:
        return os.path.abspath(os.path.join(self.cwd, os.path.expanduser(path)))

    # ---- run_command -------------------------------------------------------------

    def run_command(self, command: str, explanation: str = "") -> str:
        verdict = safety.classify(command)
        if verdict.level == safety.BLOCKED:
            self.on_event("blocked", f"{command}  ({verdict.reason})")
            self._audit(tool="run_command", command=command, verdict="blocked", reason=verdict.reason)
            return f"Refused: this command is blocked for safety ({verdict.reason}). Do not try to work around this."

        if verdict.level == safety.CONFIRM or self.confirm_all:
            decision = self.approver("Run command", command, explanation or verdict.reason)
            if not decision.approved:
                self._audit(tool="run_command", command=command, verdict=verdict.level, approved=False)
                return "The user declined to run this command. Ask them how to proceed or suggest an alternative."
            if decision.command and decision.command != command:
                command = decision.command
                # Re-check what the user typed: an edit may not bypass the block list.
                edited = safety.classify(command)
                if edited.level == safety.BLOCKED:
                    self._audit(tool="run_command", command=command, verdict="blocked", reason=edited.reason)
                    return f"Refused: the edited command is blocked for safety ({edited.reason})."

        self.on_event("run", command)
        if self.dry_run:
            self._audit(tool="run_command", command=command, verdict=verdict.level, dry_run=True)
            return "Dry run: the command was not executed."

        match = _CD.match(command)
        if match and not any(c in command for c in ";|&"):
            target = os.path.expanduser((match.group(1) or "~").strip("'\""))
            new_cwd = os.path.abspath(os.path.join(self.cwd, target))
            if not os.path.isdir(new_cwd):
                return f"exit_code: 1\ncd: {target}: No such directory"
            self.cwd = new_cwd
            self._audit(tool="run_command", command=command, verdict=verdict.level, exit_code=0)
            return f"exit_code: 0\nWorking directory is now {self.cwd}"

        # Own process group, so a timeout also stops everything the command started.
        proc = subprocess.Popen(
            ["bash", "-c", command],
            cwd=self.cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
        )
        try:
            stdout, _ = proc.communicate(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, _ = proc.communicate()
            self._audit(tool="run_command", command=command, verdict=verdict.level, timeout=True)
            return f"Timed out after {self.timeout}s. Partial output:\n{truncate(out or '', self.max_output_chars)}"

        self._audit(tool="run_command", command=command, verdict=verdict.level, exit_code=proc.returncode)
        output = stdout.strip() or "(no output)"
        return f"exit_code: {proc.returncode}\n{truncate(output, self.max_output_chars)}"

    # ---- files ---------------------------------------------------------------------

    def read_file(self, path: str) -> str:
        if not path:
            return "Error: path is required."
        full = self._resolve(path)
        self.on_event("read", full)
        if not os.path.isfile(full):
            return f"Error: {full} is not a file."
        with open(full, "rb") as fh:
            data = fh.read(self.max_output_chars * 4)
        if b"\x00" in data[:4096]:
            return f"Error: {full} looks like a binary file."
        self._audit(tool="read_file", path=full)
        return truncate(data.decode("utf-8", errors="replace"), self.max_output_chars)

    def write_file(self, path: str, content: str) -> str:
        if not path:
            return "Error: path is required."
        full = self._resolve(path)
        exists = os.path.exists(full)
        preview = truncate(content, 1500)
        title = f"{'Overwrite' if exists else 'Create'} file {full}"
        decision = self.approver(title, preview, f"{len(content)} characters")
        if not decision.approved:
            self._audit(tool="write_file", path=full, approved=False)
            return "The user declined to write this file."
        self.on_event("write", full)
        if self.dry_run:
            return "Dry run: the file was not written."
        os.makedirs(os.path.dirname(full) or ".", exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)
        self._audit(tool="write_file", path=full, approved=True, bytes=len(content.encode()))
        return f"Wrote {len(content)} characters to {full}."
