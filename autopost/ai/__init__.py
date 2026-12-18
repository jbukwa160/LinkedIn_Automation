"""Pluggable AI writers. Each profile picks one in profile.toml -> [ai].

Adding a key later is all it takes: put e.g. ANTHROPIC_API_KEY=... in .env and
the scheduler starts writing new posts whenever the queue runs dry.
"""
from __future__ import annotations

import os
from pathlib import Path

from ..config import Profile
from .base import AIError, AINotConfigured, Provider

# provider name -> how to reach it. "openai" kind = any OpenAI-compatible chat API.
PRESETS: dict[str, dict] = {
    "anthropic": {"kind": "anthropic", "key_env": "ANTHROPIC_API_KEY", "model": "claude-opus-5-5"},
    "openai": {"kind": "openai", "key_env": "OPENAI_API_KEY", "base_url": "https://api.openai.com/v1"},
    "gemini": {"kind": "openai", "key_env": "GEMINI_API_KEY",
               "base_url": "https://generativelanguage.googleapis.com/v1beta/openai"},
    "openrouter": {"kind": "openai", "key_env": "OPENROUTER_API_KEY", "base_url": "https://openrouter.ai/api/v1"},
    "groq": {"kind": "openai", "key_env": "GROQ_API_KEY", "base_url": "https://api.groq.com/openai/v1"},
    "deepseek": {"kind": "openai", "key_env": "DEEPSEEK_API_KEY", "base_url": "https://api.deepseek.com/v1"},
    "mistral": {"kind": "openai", "key_env": "MISTRAL_API_KEY", "base_url": "https://api.mistral.ai/v1"},
    "xai": {"kind": "openai", "key_env": "XAI_API_KEY", "base_url": "https://api.x.ai/v1"},
    "ollama": {"kind": "openai", "key_env": "", "base_url": "http://localhost:11434/v1", "needs_key": False},
    "lmstudio": {"kind": "openai", "key_env": "", "base_url": "http://localhost:1234/v1", "needs_key": False},
    "custom": {"kind": "openai", "key_env": "AI_API_KEY", "base_url": ""},
    "none": {"kind": "none"},
}

__all__ = ["AIError", "AINotConfigured", "Provider", "PRESETS", "resolve", "status", "get_provider"]


def resolve(profile: Profile) -> dict:
    """Merge the profile's [ai] settings with the provider preset."""
    cfg = profile.cfg["ai"]
    name = str(cfg.get("provider") or "none").strip().lower()
    if name not in PRESETS:
        raise AIError(f"Unknown AI provider '{name}'. Use one of: {', '.join(PRESETS)}")
    preset = PRESETS[name]
    key_env = cfg.get("api_key_env") or preset.get("key_env", "")
    return {
        "name": name,
        "kind": preset["kind"],
        "model": str(cfg.get("model") or preset.get("model", "")),
        "base_url": str(cfg.get("base_url") or preset.get("base_url", "")),
        "key_env": key_env,
        "api_key": os.environ.get(key_env, "").strip() if key_env else "",
        "needs_key": preset.get("needs_key", True),
        "effort": str(cfg.get("effort") or ""),
        "max_tokens": int(cfg.get("max_tokens") or 16000),
    }


def _anthropic_sign_in_present() -> bool:
    """True if the Anthropic SDK can find credentials without an API key (`ant auth login`)."""
    if os.environ.get("ANTHROPIC_AUTH_TOKEN") or os.environ.get("ANTHROPIC_PROFILE"):
        return True
    config_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "anthropic"
    return config_dir.is_dir() and any(config_dir.iterdir())


def status(profile: Profile) -> tuple[bool, str]:
    """(ready, description) without calling any API."""
    try:
        r = resolve(profile)
    except AIError as e:
        return False, str(e)
    if r["kind"] == "none":
        return False, "off (provider = none)"
    if not r["model"]:
        return False, f"{r['name']}: set [ai] model in profile.toml"
    if r["kind"] == "openai" and not r["base_url"]:
        return False, f"{r['name']}: set [ai] base_url in profile.toml"
    if r["needs_key"] and not r["api_key"]:
        if r["kind"] == "anthropic" and _anthropic_sign_in_present():
            return True, f"anthropic / {r['model']} (signed in with ant auth login)"
        return False, f"{r['name']} / {r['model']}: no API key yet (add {r['key_env']}=... to .env)"
    return True, f"{r['name']} / {r['model']}"


def get_provider(profile: Profile) -> Provider:
    ready, why = status(profile)
    if not ready:
        raise AINotConfigured(why)
    r = resolve(profile)
    if r["kind"] == "anthropic":
        from .anthropic_provider import AnthropicProvider
        return AnthropicProvider(model=r["model"], api_key=r["api_key"], effort=r["effort"],
                                 max_tokens=r["max_tokens"], base_url=r["base_url"])
    from .openai_compat import OpenAICompatProvider
    return OpenAICompatProvider(name=r["name"], base_url=r["base_url"], model=r["model"], api_key=r["api_key"])
