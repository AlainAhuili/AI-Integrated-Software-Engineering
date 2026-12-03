"""Command-line interface: one-shot requests or an interactive session."""

from __future__ import annotations

import argparse
import os
import sys

from . import __version__
from .agent import Agent
from .config import Config
from .llm import LLMError, LocalLLM
from .tools import Approval, ToolRunner

HELP = """Commands:
  /help    show this help
  /reset   forget the conversation so far
  /cwd     show the agent's working directory
  /exit    quit (or Ctrl-D)"""


class Ui:
    def __init__(self, color: bool):
        self.color = color

    def _c(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def dim(self, t): return self._c("2", t)
    def bold(self, t): return self._c("1", t)
    def green(self, t): return self._c("32", t)
    def yellow(self, t): return self._c("33", t)
    def red(self, t): return self._c("31", t)
    def cyan(self, t): return self._c("36", t)

    def event(self, kind: str, text: str) -> None:
        if kind == "thinking":
            print(self.dim("… thinking"), file=sys.stderr)
        elif kind == "run":
            print(self.cyan(f"$ {text}"), file=sys.stderr)
        elif kind == "read":
            print(self.cyan(f"📄 reading {text}"), file=sys.stderr)
        elif kind == "write":
            print(self.cyan(f"✎ writing {text}"), file=sys.stderr)
        elif kind == "blocked":
            print(self.red(f"⛔ blocked: {text}"), file=sys.stderr)
        elif kind == "note":
            print(self.dim(text), file=sys.stderr)
        elif kind == "result":
            lines = text.splitlines()
            shown = "\n".join(lines[:15]) + (f"\n… ({len(lines) - 15} more lines)" if len(lines) > 15 else "")
            print(self.dim(shown), file=sys.stderr)


def _prefilled_input(prompt: str, text: str) -> str:
    try:
        import readline

        readline.set_startup_hook(lambda: readline.insert_text(text))
        try:
            return input(prompt)
        finally:
            readline.set_startup_hook()
    except ImportError:
        return input(prompt) or text


def make_approver(ui: Ui, interactive: bool):
    def approve(title: str, details: str, reason: str) -> Approval:
        print(file=sys.stderr)
        print(ui.yellow(ui.bold(f"⚠ {title}")), file=sys.stderr)
        print(f"  {details}" if "\n" not in details else details, file=sys.stderr)
        if reason:
            print(ui.dim(f"  reason: {reason}"), file=sys.stderr)
        if not interactive:
            print(ui.red("  Declined automatically: no terminal to ask for approval."), file=sys.stderr)
            return Approval(False)
        editable = title == "Run command"
        options = "[y]es / [N]o" + (" / [e]dit" if editable else "")
        try:
            answer = input(f"  Allow? {options}: ").strip().lower()
        except EOFError:
            return Approval(False)
        if answer in ("y", "yes"):
            return Approval(True, details)
        if editable and answer in ("e", "edit"):
            edited = _prefilled_input("  edit> ", details).strip()
            return Approval(bool(edited), edited or None)
        return Approval(False)

    return approve


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bashagent",
        description="An agentic Linux bash assistant powered by a local model (Ollama, llama.cpp, LM Studio).",
    )
    p.add_argument("request", nargs="*", help="what you want done; omit for an interactive session")
    p.add_argument("-m", "--model", help="model name (env BASHAGENT_MODEL, default qwen2.5:7b)")
    p.add_argument("--base-url", help="OpenAI-compatible server URL (env BASHAGENT_BASE_URL, default Ollama)")
    p.add_argument("--confirm-all", action="store_true", help="ask before every command, even read-only ones")
    p.add_argument("--dry-run", action="store_true", help="show what would run without executing anything")
    p.add_argument("--max-steps", type=int, help="tool calls allowed per request (default 15)")
    p.add_argument("--no-color", action="store_true", help="disable colored output")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = Config.from_env()
    if args.model:
        cfg.model = args.model
    if args.base_url:
        cfg.base_url = args.base_url.rstrip("/")
    if args.max_steps:
        cfg.max_steps = args.max_steps

    interactive = sys.stdin.isatty()
    ui = Ui(color=sys.stderr.isatty() and not args.no_color and "NO_COLOR" not in os.environ)

    llm = LocalLLM(cfg.base_url, cfg.model, cfg.api_key, timeout=cfg.request_timeout, temperature=cfg.temperature)
    try:
        models = llm.check()
    except LLMError as err:
        print(ui.red(str(err)), file=sys.stderr)
        return 2
    if models and cfg.model not in models and f"{cfg.model}:latest" not in models:
        print(ui.yellow(f"Model '{cfg.model}' is not on the server. Available: {', '.join(models) or 'none'}"), file=sys.stderr)
        print(ui.yellow(f"For Ollama, download it with: ollama pull {cfg.model}"), file=sys.stderr)
        return 2

    runner = ToolRunner(
        make_approver(ui, interactive),
        timeout=cfg.command_timeout,
        max_output_chars=cfg.max_output_chars,
        audit_log=cfg.audit_log,
        confirm_all=args.confirm_all,
        dry_run=args.dry_run,
        on_event=ui.event,
    )
    agent = Agent(llm, runner, max_steps=cfg.max_steps, on_event=ui.event)

    def handle(request: str) -> bool:
        try:
            answer = agent.ask(request)
        except LLMError as err:
            print(ui.red(str(err)), file=sys.stderr)
            return False
        except KeyboardInterrupt:
            print(ui.yellow("\nInterrupted."), file=sys.stderr)
            return False
        print()
        print(answer)
        print()
        return True

    if args.request:
        return 0 if handle(" ".join(args.request)) else 1

    if not interactive:
        request = sys.stdin.read().strip()
        return 0 if request and handle(request) else 1

    print(ui.bold(f"bashagent {__version__}") + ui.dim(f"  model {cfg.model} @ {cfg.base_url}"))
    print(ui.dim("Ask for anything you'd do in a terminal. /help for commands, Ctrl-D to quit."))
    while True:
        try:
            line = input(ui.green("\nyou> ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line in ("/exit", "/quit"):
            return 0
        if line == "/help":
            print(HELP)
        elif line == "/reset":
            agent.reset()
            print(ui.dim("Conversation cleared."))
        elif line == "/cwd":
            print(runner.cwd)
        else:
            handle(line)


if __name__ == "__main__":
    sys.exit(main())
