"""LLM back-ends. Only used to write an answer from retrieved sources."""
from __future__ import annotations

import os
from typing import Protocol


class LLM(Protocol):
    name: str

    def chat(self, messages: list[dict]) -> str: ...


class OllamaLLM:
    # The gateway gives a request 90 s; two LLM calls (answer + one retry) must fit inside it.
    def __init__(self, model: str | None = None, host: str | None = None, timeout: float | None = None):
        from ollama import Client

        self.model = model or os.getenv("OLLAMA_MODEL", "llama3.1")
        self.name = f"ollama:{self.model}"
        timeout = timeout or float(os.getenv("OLLAMA_TIMEOUT", "40"))
        self._client = Client(host=host or os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434"), timeout=timeout)

    def chat(self, messages: list[dict]) -> str:
        # num_predict caps the answer (the prompt asks for at most 6 sentences): at temperature 0 a
        # small model can fall into repeating itself until the client times out.
        opts = {"temperature": 0, "num_ctx": 8192, "num_predict": 512}
        try:
            # Reasoning models (gemma4, qwen3.x) would otherwise think first: slower, and the
            # answer only has to restate the sources.
            resp = self._client.chat(model=self.model, messages=messages, options=opts, think=False)
        except Exception as e:  # older models / servers that do not know the flag
            if "think" not in str(e).lower():
                raise
            resp = self._client.chat(model=self.model, messages=messages, options=opts)
        return resp["message"]["content"]


class ScriptedLLM:
    """Test double: returns canned replies and records the prompts it saw."""

    def __init__(self, replies: list[str] | None = None, default: str = "NO_ANSWER"):
        self.name = "scripted"
        self.replies = list(replies or [])
        self.default = default
        self.calls: list[list[dict]] = []

    def chat(self, messages: list[dict]) -> str:
        self.calls.append(messages)
        return self.replies.pop(0) if self.replies else self.default
