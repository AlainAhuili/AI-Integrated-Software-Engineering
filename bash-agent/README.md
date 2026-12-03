# bashagent: a local Linux bash assistant

Describe what you want in plain language. A model running **on your own machine** plans the
steps, runs shell commands, reads the output and keeps going until it has an answer. Nothing
leaves the device: no cloud API, no telemetry, no dependencies beyond Python 3.9+.

```
$ bashagent "why is my disk almost full?"
  $ df -h
  $ du -xh / --max-depth=2 2>/dev/null | sort -h | tail -15
  $ journalctl --disk-usage
/var/log/journal takes 6.1 GB. You can shrink it with `sudo journalctl --vacuum-size=500M`.
```

## Quick start (Ollama)

```bash
# 1. Run a local model
curl -fsSL https://ollama.com/install.sh | sh
ollama pull qwen2.5:7b

# 2. Install the assistant
cd bash-agent
pip install -e .          # or run without installing: python3 -m bashagent

# 3. Use it
bashagent "which process is listening on port 8080?"   # one-shot
bashagent                                               # interactive session
echo "summarise failed ssh logins today" | bashagent    # from a pipe
```

## Other local servers

Any server with an OpenAI-compatible `/v1/chat/completions` endpoint works.

| Server | Start it | Flag |
|---|---|---|
| Ollama (default) | `ollama serve` | none |
| llama.cpp | `llama-server -m model.gguf --jinja --port 8080` | `--base-url http://localhost:8080/v1` |
| LM Studio | Developer tab, Start server | `--base-url http://localhost:1234/v1` |

`--jinja` lets llama.cpp use native tool calls. Models without tool-call support still work:
the assistant falls back to JSON tool calls written as plain text.

## Choosing a model

| Device | Model | Notes |
|---|---|---|
| Laptop / desktop, 16 GB RAM | `qwen2.5:7b` (default), `llama3.1:8b` | Reliable tool use |
| Raspberry Pi 5, small VMs, 8 GB | `qwen2.5:3b` | Good for routine diagnostics |
| Very constrained edge devices | `qwen2.5:1.5b`, `qwen2.5:0.5b` | Simple, single-step questions |

Pick one with `-m qwen2.5:3b` or `BASHAGENT_MODEL=qwen2.5:3b`.

## Safety

Every command is classified before it runs:

| Level | What | Examples |
|---|---|---|
| **Safe**: runs right away | Read-only inspection | `ls`, `df -h`, `ps aux`, `git status`, `systemctl status x`, `journalctl -u x` |
| **Confirm**: you decide | Anything that changes state, or that the classifier cannot prove is read-only | `rm`, `apt install`, `sudo …`, `> file`, `systemctl restart`, `find -delete`, `$(…)` |
| **Blocked**: never runs | Catastrophic commands | `rm -rf /`, `mkfs`, `dd of=/dev/sda`, fork bombs, `chmod -R 777 /` |

At the confirm prompt you can answer **y**es, **N**o (the default), or **e**dit the command
before it runs. An edited command is checked again, so an edit can never get past the block list.
`write_file` always asks.

- Without a terminal (a pipe, cron, CI), every confirm-level action is declined automatically.
- `--confirm-all` asks before every command, read-only ones included.
- `--dry-run` shows what would run and runs nothing.
- Commands run with stdin closed, a timeout (120 s by default) that kills the whole process
  group, and output trimmed before it goes back to the model.

The classifier is a guard rail, not a sandbox. Read what you approve, and don't run the
assistant as root unless you need to.

### Audit log

Every action is appended as one JSON line to `~/.local/state/bashagent/audit.log`: time,
working directory, command, verdict, approval, exit code.

```bash
tail -n 20 ~/.local/state/bashagent/audit.log | python3 -m json.tool --json-lines
```

## Reference

```
bashagent [request ...] [-m MODEL] [--base-url URL] [--confirm-all] [--dry-run]
          [--max-steps N] [--no-color] [--version]
```

Interactive commands: `/help`, `/reset` (forget the conversation), `/cwd`, `/exit`.

| Variable | Default |
|---|---|
| `BASHAGENT_BASE_URL` | `http://localhost:11434/v1` |
| `BASHAGENT_MODEL` | `qwen2.5:7b` |
| `BASHAGENT_API_KEY` | empty (for servers started with an API key) |
| `BASHAGENT_MAX_STEPS` | `15` |
| `BASHAGENT_COMMAND_TIMEOUT` | `120` seconds |
| `BASHAGENT_AUDIT_LOG` | `~/.local/state/bashagent/audit.log` |
| `NO_COLOR` | set it to turn off colours |

## How it works

```
request ─▶ model ─▶ tool call ─▶ safety.classify ─▶ (approve?) ─▶ bash ─▶ output ─┐
             ▲                                                                    │
             └──────────────────────── result fed back ◀──────────────────────────┘
```

| File | Role |
|---|---|
| `bashagent/llm.py` | OpenAI-compatible client and the text tool-call fallback |
| `bashagent/agent.py` | The loop, the system prompt and the system description |
| `bashagent/tools.py` | `run_command`, `read_file`, `write_file`, approvals, audit |
| `bashagent/safety.py` | Safe / confirm / blocked classifier |
| `bashagent/cli.py` | Terminal UI |

## Development

```bash
cd bash-agent
python3 -m unittest discover -s tests -t .
```

The tests drive the real agent loop and CLI against a scripted fake model server, so they need
no model and no network. CI runs them on Python 3.9 and 3.12 (`.github/workflows/bash-agent.yml`).
