"""Client for local OpenAI-compatible chat servers (Ollama, llama.cpp, LM Studio).

Uses only the standard library so the agent runs on minimal edge devices.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field


class LLMError(Exception):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class Reply:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    # False when tool calls were recovered from plain text because the model
    # (or server) does not support native function calling.
    native: bool = True
    raw_message: dict = field(default_factory=dict)


_JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def parse_text_tool_calls(content: str, known_tools: set[str]) -> list[ToolCall]:
    """Recover tool calls that a model wrote as JSON text instead of native calls.

    Accepts ```json {"name": ..., "arguments": {...}}``` blocks, or a bare JSON
    object as the whole reply.
    """
    candidates = _JSON_BLOCK.findall(content or "")
    stripped = (content or "").strip()
    if not candidates and stripped.startswith("{") and stripped.endswith("}"):
        candidates = [stripped]

    calls = []
    for i, text in enumerate(candidates):
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue
        name = obj.get("name") or obj.get("tool")
        args = obj.get("arguments", obj.get("parameters", obj.get("args", {})))
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                continue
        if name in known_tools and isinstance(args, dict):
            calls.append(ToolCall(id=f"text_call_{i}", name=name, arguments=args))
    return calls


class LocalLLM:
    def __init__(self, base_url: str, model: str, api_key: str = "", timeout: int = 300, temperature: float = 0.2):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.temperature = temperature

    def _post(self, path: str, payload: dict) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=json.dumps(payload).encode(), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as err:
            detail = err.read().decode(errors="replace")[:500]
            raise LLMError(f"Model server returned HTTP {err.code}: {detail}") from err
        except urllib.error.URLError as err:
            raise LLMError(
                f"Cannot reach the model server at {self.base_url} ({err.reason}). "
                "Is it running? For Ollama: `ollama serve`."
            ) from err

    def check(self) -> list[str]:
        """Return the models the server offers; raises LLMError if unreachable."""
        req = urllib.request.Request(f"{self.base_url}/models")
        if self.api_key:
            req.add_header("Authorization", f"Bearer {self.api_key}")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
        except (urllib.error.URLError, OSError) as err:
            raise LLMError(
                f"Cannot reach the model server at {self.base_url}. "
                "Start it first, e.g. `ollama serve` (Ollama) or `llama-server --jinja -m model.gguf` (llama.cpp)."
            ) from err
        return [m.get("id", "") for m in data.get("data", [])]

    def chat(self, messages: list[dict], tools: list[dict]) -> Reply:
        payload = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "temperature": self.temperature,
            "stream": False,
        }
        data = self._post("/chat/completions", payload)
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as err:
            raise LLMError(f"Unexpected response from model server: {str(data)[:300]}") from err

        content = message.get("content") or ""
        calls = []
        for i, tc in enumerate(message.get("tool_calls") or []):
            fn = tc.get("function", {})
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args) if args.strip() else {}
                except json.JSONDecodeError:
                    args = {"_invalid_json": args}
            calls.append(ToolCall(id=tc.get("id") or f"call_{i}", name=fn.get("name", ""), arguments=args))

        if calls:
            return Reply(content=content, tool_calls=calls, native=True, raw_message=message)

        known = {t["function"]["name"] for t in tools}
        text_calls = parse_text_tool_calls(content, known)
        return Reply(content=content, tool_calls=text_calls, native=not text_calls, raw_message=message)
