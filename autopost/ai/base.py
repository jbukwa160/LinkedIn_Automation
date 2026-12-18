"""What every AI writer looks like.

A provider only needs a `label` and `generate(system, prompt) -> str`. To add a
new one, write a class with those two things and register it in ai/__init__.py.
"""
from __future__ import annotations

from typing import Protocol


class AIError(RuntimeError):
    """transient=True: worth retrying later (network, rate limit, server error)."""

    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient


class AINotConfigured(AIError):
    """No provider, model or API key set: the queue is the only source of posts."""


class Provider(Protocol):
    label: str

    def generate(self, system: str, prompt: str) -> str: ...
