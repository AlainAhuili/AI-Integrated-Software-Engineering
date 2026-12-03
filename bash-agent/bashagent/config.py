from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Config:
    base_url: str = "http://localhost:11434/v1"  # Ollama's OpenAI-compatible endpoint
    model: str = "qwen2.5:7b"
    api_key: str = ""  # local servers usually need none
    max_steps: int = 15
    command_timeout: int = 120
    max_output_chars: int = 8000
    request_timeout: int = 300
    temperature: float = 0.2
    audit_log: Path = Path.home() / ".local" / "state" / "bashagent" / "audit.log"

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Config":
        env = os.environ if env is None else env
        cfg = cls()
        cfg.base_url = env.get("BASHAGENT_BASE_URL", cfg.base_url).rstrip("/")
        cfg.model = env.get("BASHAGENT_MODEL", cfg.model)
        cfg.api_key = env.get("BASHAGENT_API_KEY", cfg.api_key)
        cfg.max_steps = int(env.get("BASHAGENT_MAX_STEPS", cfg.max_steps))
        cfg.command_timeout = int(env.get("BASHAGENT_COMMAND_TIMEOUT", cfg.command_timeout))
        if env.get("BASHAGENT_AUDIT_LOG"):
            cfg.audit_log = Path(env["BASHAGENT_AUDIT_LOG"]).expanduser()
        return cfg
