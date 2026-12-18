"""Any OpenAI-compatible chat API as the post writer.

Covers OpenAI, Google Gemini, OpenRouter, Groq, DeepSeek, Mistral, xAI, local
Ollama / LM Studio, or your own endpoint (provider = "custom" + base_url).
"""
from __future__ import annotations

import re

import requests

from .base import AIError


class OpenAICompatProvider:
    def __init__(self, name: str, base_url: str, model: str, api_key: str = "", timeout: float = 180):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.label = f"{name}/{model}"

    def generate(self, system: str, prompt: str) -> str:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        }
        try:
            r = requests.post(f"{self.base_url}/chat/completions", json=body, headers=headers, timeout=self.timeout)
        except requests.RequestException as e:
            raise AIError(f"Can't reach {self.name}: {e}", transient=True) from e
        if r.status_code in (401, 403):
            raise AIError(f"{self.name} rejected the API key ({r.status_code}): {r.text[:200]}")
        if r.status_code == 429 or r.status_code >= 500:
            raise AIError(f"{self.name} is busy or unavailable ({r.status_code}); will retry later.", transient=True)
        if r.status_code != 200:
            raise AIError(f"{self.name} API error {r.status_code}: {r.text[:300]}")
        try:
            choice = r.json()["choices"][0]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise AIError(f"{self.name} sent an unexpected response: {r.text[:300]}") from e
        if choice.get("finish_reason") == "length":
            raise AIError(f"{self.name} stopped before finishing the post (length limit).")
        if choice.get("finish_reason") == "content_filter":
            raise AIError(f"{self.name} declined to write this post.")
        content = (choice.get("message") or {}).get("content") or ""
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        # Some reasoning models put their scratch work in <think> tags.
        return re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
