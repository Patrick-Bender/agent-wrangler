"""What an agent harness (Claude Code today, maybe others later) must provide.

A harness knows how to build the command line for a new or resumed session,
how to turn its own lifecycle events into the generic statuses below, and,
optionally, how to find sessions started outside Agent Wrangler.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..agents import Agent

# Generic statuses shared by every harness.
STARTING = "starting"      # process launched, not ready yet
IDLE = "idle"              # ready, never given a prompt
WORKING = "working"        # busy on a turn
WAITING = "waiting"        # finished a turn, waiting for you
PERMISSION = "permission"  # blocked on a permission prompt
EXITED = "exited"          # process is gone (may be resumable)

BUSY_STATUSES = {STARTING, WORKING}


@dataclass
class LaunchContext:
    """Things the server hands every harness when building a command."""

    hook_command: str  # shell command that forwards stdin JSON to the server
    state_dir: str


class Harness:
    id: str = ""
    name: str = ""

    def available(self) -> bool:
        return True

    def launch_argv(self, agent: Agent, prompt: str | None, ctx: LaunchContext) -> list[str]:
        raise NotImplementedError

    def resume_argv(self, agent: Agent, ctx: LaunchContext, fork: bool = False) -> list[str] | None:
        """Command to bring an exited agent back, or None if it can't be resumed."""
        return None

    def handle_event(self, agent: Agent, payload: dict[str, Any]) -> None:
        """Apply a hook event from the running agent to its record."""

    def importable_sessions(self, exclude_pids: set[int]) -> list[dict[str, Any]]:
        """Sessions started outside Agent Wrangler that could be brought in."""
        return []

    async def release_external(self, session: dict[str, Any]) -> None:
        """Stop an external process that owns a session before taking it over."""
