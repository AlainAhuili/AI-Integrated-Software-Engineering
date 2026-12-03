"""The agent loop: ask the model, run the tools it requests, repeat until it answers."""

from __future__ import annotations

import getpass
import json
import os
import platform
from typing import Callable

from .llm import LocalLLM, Reply
from .tools import TOOL_SCHEMAS, ToolRunner


def describe_system(cwd: str) -> str:
    distro = "Linux"
    try:
        with open("/etc/os-release", encoding="utf-8") as fh:
            info = dict(line.rstrip().split("=", 1) for line in fh if "=" in line)
        distro = info.get("PRETTY_NAME", distro).strip('"')
    except OSError:
        pass
    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"
    return (
        f"- OS: {distro} ({platform.machine()}), kernel {platform.release()}\n"
        f"- User: {user}{' (root)' if hasattr(os, 'geteuid') and os.geteuid() == 0 else ''}\n"
        f"- Shell: bash\n"
        f"- Working directory: {cwd}"
    )


SYSTEM_PROMPT = """You are a careful Linux system assistant running in the user's terminal.
You help with shell tasks: inspecting the system, finding files, diagnosing problems,
managing packages and services, and explaining what you find.

System:
{system}

How to work:
- Use the run_command tool to run bash commands; use read_file and write_file for files.
- Gather facts with read-only commands before changing anything.
- Prefer one small, clear command per step. Use non-interactive flags (no pagers, no editors, no prompts).
- Commands that modify the system are shown to the user for approval. If the user declines,
  do not retry the same thing; explain alternatives instead.
- Never try to bypass a refused or blocked command.
- When you have the answer, reply in plain text: short, concrete, and mention the commands you ran
  if they matter. Do not call a tool in your final answer.

If your tools are not available natively, call a tool by replying with ONLY a JSON block:
```json
{{"name": "run_command", "arguments": {{"command": "df -h", "explanation": "check disk space"}}}}
```"""


class Agent:
    def __init__(
        self,
        llm: LocalLLM,
        runner: ToolRunner,
        *,
        max_steps: int = 15,
        on_event: Callable[[str, str], None] = lambda kind, text: None,
    ):
        self.llm = llm
        self.runner = runner
        self.max_steps = max_steps
        self.on_event = on_event
        self.reset()

    def reset(self) -> None:
        self.messages: list[dict] = [
            {"role": "system", "content": SYSTEM_PROMPT.format(system=describe_system(self.runner.cwd))}
        ]

    def _record_assistant(self, reply: Reply) -> None:
        if reply.native and reply.tool_calls:
            self.messages.append(
                {
                    "role": "assistant",
                    "content": reply.content or "",
                    "tool_calls": [
                        {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
                        for c in reply.tool_calls
                    ],
                }
            )
        else:
            self.messages.append({"role": "assistant", "content": reply.content or ""})

    def ask(self, request: str) -> str:
        """Handle one user request; returns the model's final answer."""
        self.messages.append({"role": "user", "content": request})

        for _ in range(self.max_steps):
            self.on_event("thinking", "")
            reply = self.llm.chat(self.messages, TOOL_SCHEMAS)
            self._record_assistant(reply)

            if not reply.tool_calls:
                return reply.content.strip() or "(the model returned an empty answer)"

            if reply.content.strip() and reply.native:
                self.on_event("note", reply.content.strip())

            results = []
            for call in reply.tool_calls:
                result = self.runner.run(call.name, call.arguments)
                self.on_event("result", result)
                results.append((call, result))

            if reply.native:
                for call, result in results:
                    self.messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
            else:
                # Models without native tool support get results back as a user message.
                text = "\n\n".join(f"Result of {c.name}:\n{r}" for c, r in results)
                self.messages.append({"role": "user", "content": text})

        return f"Stopped after {self.max_steps} steps without a final answer. Ask me to continue if needed."
