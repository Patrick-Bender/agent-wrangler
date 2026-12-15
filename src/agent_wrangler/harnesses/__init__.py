from .base import Harness, LaunchContext
from .claude_code import ClaudeCodeHarness


def default_harnesses(claude_bin: str | None = None) -> dict[str, Harness]:
    harnesses: list[Harness] = [ClaudeCodeHarness(claude_bin)]
    return {h.id: h for h in harnesses}


__all__ = ["Harness", "LaunchContext", "default_harnesses"]
