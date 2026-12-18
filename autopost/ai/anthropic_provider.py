"""Claude as the post writer, through the official Anthropic SDK.

Credentials: ANTHROPIC_API_KEY in .env (or the variable named by [ai] api_key_env).
With no key set, the SDK also picks up an `ant auth login` sign-in.
"""
from __future__ import annotations

from .base import AIError

# Models that accept server-side fallbacks: if a safety classifier declines a
# request, the API re-runs it on a fallback model inside the same call.
_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}


class AnthropicProvider:
    def __init__(self, model: str, api_key: str = "", effort: str = "", max_tokens: int = 16000, base_url: str = ""):
        try:
            import anthropic
        except ImportError as e:
            raise AIError("The 'anthropic' package isn't installed: run .venv/bin/pip install anthropic") from e
        self._sdk = anthropic
        kwargs: dict = {"max_retries": 3}
        if api_key:
            kwargs["api_key"] = api_key
        if base_url:
            kwargs["base_url"] = base_url
        self.client = anthropic.Anthropic(**kwargs)
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.label = f"anthropic/{model}"

    def generate(self, system: str, prompt: str) -> str:
        sdk = self._sdk
        params: dict = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
        }
        if self.effort:  # low | medium | high (leave empty for models without effort support)
            params["output_config"] = {"effort": self.effort}
        try:
            if self.model in _FALLBACK_MODELS:
                resp = self.client.beta.messages.create(
                    **params, betas=["server-side-fallback-2026-07-01"], fallbacks="default")
            else:
                resp = self.client.messages.create(**params)
        except sdk.AuthenticationError as e:
            raise AIError("Anthropic rejected the API key (401). Check ANTHROPIC_API_KEY in .env.") from e
        except sdk.PermissionDeniedError as e:
            raise AIError(f"Anthropic: this key can't use {self.model}: {e.message}") from e
        except sdk.NotFoundError as e:
            raise AIError(f"Anthropic: unknown model '{self.model}'. Fix [ai] model in profile.toml.") from e
        except sdk.BadRequestError as e:
            raise AIError(f"Anthropic rejected the request: {e.message}") from e
        except sdk.RateLimitError as e:
            raise AIError("Anthropic rate limit hit; will retry later.", transient=True) from e
        except sdk.APIStatusError as e:
            raise AIError(f"Anthropic API error {e.status_code}: {e.message}", transient=e.status_code >= 500) from e
        except sdk.APIConnectionError as e:
            raise AIError(f"Can't reach the Anthropic API: {e}", transient=True) from e

        if resp.stop_reason == "refusal":
            raise AIError("The model declined to write this post; the next attempt uses a different topic.")
        if resp.stop_reason == "max_tokens":
            raise AIError("The model ran out of tokens before finishing; raise [ai] max_tokens.")
        return "".join(block.text for block in resp.content if block.type == "text").strip()
