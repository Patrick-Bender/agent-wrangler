"""Agent records and the manager that runs them."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shlex
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .harnesses import Harness, LaunchContext
from .harnesses.base import BUSY_STATUSES, EXITED, IDLE, PERMISSION, STARTING, WAITING, WORKING
from .pty_process import PtyProcess

BUFFER_LIMIT = 4 * 1024 * 1024  # bytes of terminal output kept for replay
STARTUP_QUIET_SECONDS = 4  # a starting agent this quiet is waiting on a startup question
QUIET_SECONDS = 10  # a "working" agent with no screen output this long has probably stopped


@dataclass
class Agent:
    id: str
    harness: str
    name: str
    cwd: str
    args: list[str] = field(default_factory=list)
    status: str = STARTING
    status_since: float = field(default_factory=time.time)
    activity: str = ""  # what it is doing now / why it stopped
    last_prompt: str = ""
    last_message: str = ""
    unread: bool = False  # finished a turn you haven't looked at yet
    session_id: str | None = None
    exit_code: int | None = None
    created_at: float = field(default_factory=time.time)
    extra: dict[str, Any] = field(default_factory=dict)  # harness-private state

    def set_status(self, status: str, activity: str | None = None) -> None:
        if status != self.status:
            if status in (WAITING, PERMISSION) and self.status in BUSY_STATUSES | {PERMISSION, WAITING}:
                self.unread = True
            self.status = status
            self.status_since = time.time()
        if activity is not None:
            self.activity = activity

    def public(self, running: bool, resumable: bool) -> dict[str, Any]:
        d = asdict(self)
        d.pop("extra")
        d["running"] = running
        d["resumable"] = resumable
        return d


class Runtime:
    """Live state of a running agent's process."""

    def __init__(self) -> None:
        self.proc: PtyProcess | None = None
        self.buffer = bytearray()
        self.subscribers: set[Callable[[bytes], None]] = set()
        self.last_output = time.monotonic()
        self.escape_at = 0.0  # last time Esc was sent (Claude Code's interrupt key)

    def append(self, data: bytes) -> None:
        self.buffer += data
        if len(self.buffer) > BUFFER_LIMIT:
            cut = len(self.buffer) - BUFFER_LIMIT * 3 // 4
            nl = self.buffer.find(b"\n", cut)
            del self.buffer[: nl + 1 if nl != -1 else cut]


class AgentManager:
    def __init__(self, harnesses: dict[str, Harness], state_dir: Path, default_cwd: str) -> None:
        self.harnesses = harnesses
        self.state_dir = state_dir
        self.default_cwd = default_cwd
        self.token = secrets.token_urlsafe(24)
        self.server_url = ""  # set once the server knows its port
        self.agents: dict[str, Agent] = {}
        self.runtimes: dict[str, Runtime] = {}
        self.listeners: set[Callable[[dict], None]] = set()
        self._save_handle: asyncio.TimerHandle | None = None
        self._tick_task: asyncio.Task | None = None
        state_dir.mkdir(parents=True, exist_ok=True)
        self._load()

    # ---- persistence ------------------------------------------------------

    @property
    def _state_file(self) -> Path:
        return self.state_dir / "agents.json"

    def _load(self) -> None:
        try:
            raw = json.loads(self._state_file.read_text())
        except (OSError, ValueError):
            return
        known = set(Agent.__dataclass_fields__)
        for item in raw.get("agents", []):
            agent = Agent(**{k: v for k, v in item.items() if k in known})
            if agent.status != EXITED:
                agent.status, agent.activity = EXITED, "Agent Wrangler restarted"
            agent.unread = False
            self.agents[agent.id] = agent

    def _save_now(self) -> None:
        self._save_handle = None
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"agents": [asdict(a) for a in self.agents.values()]}, indent=1))
        os.replace(tmp, self._state_file)

    def _save_soon(self) -> None:
        if self._save_handle is None:
            self._save_handle = asyncio.get_running_loop().call_later(1, self._save_now)

    # ---- notifications ----------------------------------------------------

    def public(self, agent: Agent) -> dict[str, Any]:
        rt = self.runtimes.get(agent.id)
        running = bool(rt and rt.proc and rt.proc.alive)
        harness = self.harnesses.get(agent.harness)
        resumable = (
            not running
            and harness is not None
            and harness.resume_argv(agent, self._ctx()) is not None
        )
        return agent.public(running, resumable)

    def list_public(self) -> list[dict[str, Any]]:
        return [self.public(a) for a in self.agents.values()]

    def _changed(self, agent: Agent) -> None:
        msg = {"type": "agent", "agent": self.public(agent)}
        for listener in list(self.listeners):
            listener(msg)
        self._save_soon()

    def _broadcast(self, msg: dict) -> None:
        for listener in list(self.listeners):
            listener(msg)

    # ---- lifecycle --------------------------------------------------------

    def _ctx(self) -> LaunchContext:
        hook = Path(__file__).with_name("hook.py")
        return LaunchContext(
            hook_command=f"{shlex.quote(sys.executable)} -I {shlex.quote(str(hook))}",
            state_dir=str(self.state_dir),
        )

    def _env(self, agent: Agent) -> dict[str, str]:
        env = dict(os.environ)
        # Don't let a child Claude Code think it is nested inside the one that
        # might have launched Agent Wrangler.
        for key in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
            env.pop(key, None)
        env.update(
            TERM="xterm-256color",
            COLORTERM="truecolor",
            AGENT_WRANGLER_URL=self.server_url,
            AGENT_WRANGLER_AGENT_ID=agent.id,
            AGENT_WRANGLER_TOKEN=self.token,
        )
        return env

    def _spawn(self, agent: Agent, argv: list[str]) -> None:
        rt = self.runtimes.setdefault(agent.id, Runtime())
        old = rt.proc
        cols, rows = (old.cols, old.rows) if old else (120, 40)
        if old:
            rt.append(b"\r\n\x1b[2m--- restarted ---\x1b[0m\r\n")

        def on_output(data: bytes) -> None:
            rt.last_output = time.monotonic()
            rt.append(data)
            for sub in list(rt.subscribers):
                sub(data)

        def on_exit(code: int | None) -> None:
            if rt.proc is not proc:
                return
            agent.exit_code = code
            agent.set_status(EXITED, f"Exited with code {code}" if code else "Exited")
            agent.unread = False
            self._changed(agent)

        proc = PtyProcess(argv, agent.cwd, self._env(agent), cols, rows, on_output, on_exit)
        rt.proc = proc
        rt.last_output = time.monotonic()
        agent.exit_code = None
        agent.set_status(STARTING, "")
        proc.start()
        self._changed(agent)

    def create(self, harness_id: str, cwd: str, name: str = "", prompt: str = "", args: str = "") -> Agent:
        harness = self.harnesses.get(harness_id)
        if harness is None:
            raise ValueError(f"Unknown harness {harness_id!r}")
        cwd = os.path.abspath(os.path.expanduser(cwd or self.default_cwd))
        if not os.path.isdir(cwd):
            raise ValueError(f"Not a directory: {cwd}")
        agent = Agent(
            id=secrets.token_hex(4),
            harness=harness_id,
            name=name.strip(),
            cwd=cwd,
            args=shlex.split(args),
        )
        self.agents[agent.id] = agent
        if prompt.strip():
            agent.last_prompt = prompt.strip()[:500]
        self._spawn(agent, harness.launch_argv(agent, prompt.strip() or None, self._ctx()))
        return agent

    def resume(self, agent_id: str) -> Agent:
        agent = self.agents[agent_id]
        rt = self.runtimes.get(agent_id)
        if rt and rt.proc and rt.proc.alive:
            return agent
        argv = self.harnesses[agent.harness].resume_argv(agent, self._ctx())
        if argv is None:
            raise ValueError("This agent can't be resumed")
        self._spawn(agent, argv)
        return agent

    async def import_session(self, harness_id: str, session_id: str, mode: str, name: str = "") -> Agent:
        """Bring in a session started elsewhere. mode: "resume", "takeover" or "fork"."""
        harness = self.harnesses[harness_id]
        existing = next((a for a in self.agents.values() if a.session_id == session_id), None)
        if existing:
            return self.resume(existing.id)
        session = next((s for s in self._importable(harness) if s["session_id"] == session_id), None)
        if session is None:
            raise ValueError("Session not found")
        if session["live"] and mode == "resume":
            raise ValueError("That session is still running in another terminal: take it over or fork it")
        if session["live"] and mode == "takeover":
            await harness.release_external(session)
        cwd = session.get("cwd") or self.default_cwd
        if not os.path.isdir(cwd):
            cwd = self.default_cwd
        agent = Agent(
            id=secrets.token_hex(4),
            harness=harness_id,
            name=name or session.get("title") or "",
            cwd=cwd,
            session_id=session_id,
            last_prompt=session.get("last_prompt") or "",
        )
        self.agents[agent.id] = agent
        self._spawn(agent, harness.resume_argv(agent, self._ctx(), fork=(mode == "fork")))
        return agent

    def _is_running(self, agent_id: str) -> bool:
        rt = self.runtimes.get(agent_id)
        return bool(rt and rt.proc and rt.proc.alive)

    def _importable(self, harness: Harness) -> list[dict]:
        ours = {rt.proc.pid for rt in self.runtimes.values() if rt.proc and rt.proc.alive}
        return harness.importable_sessions(ours)

    def importable(self, harness_id: str) -> list[dict]:
        harness = self.harnesses[harness_id]
        tiles = {a.session_id for a in self.agents.values()}  # those resume from their tile
        return [s for s in self._importable(harness) if s["session_id"] not in tiles]

    def kill(self, agent_id: str) -> None:
        rt = self.runtimes.get(agent_id)
        if rt and rt.proc:
            rt.proc.terminate()

    def remove(self, agent_id: str) -> None:
        self.kill(agent_id)
        self.agents.pop(agent_id, None)
        rt = self.runtimes.pop(agent_id, None)
        if rt:
            rt.subscribers.clear()
        self._broadcast({"type": "removed", "id": agent_id})
        self._save_soon()

    def rename(self, agent_id: str, name: str) -> None:
        agent = self.agents[agent_id]
        agent.name = name.strip()
        self._changed(agent)

    def mark_seen(self, agent_id: str) -> None:
        agent = self.agents.get(agent_id)
        if agent and agent.unread:
            agent.unread = False
            self._changed(agent)

    # ---- terminal I/O -----------------------------------------------------

    def write(self, agent_id: str, data: bytes) -> None:
        rt = self.runtimes.get(agent_id)
        if not (rt and rt.proc):
            return
        rt.proc.write(data)
        if data == b"\x1b":
            rt.escape_at = time.monotonic()
        agent = self.agents[agent_id]
        # Answering a permission prompt: assume it continues. If it was a
        # denial, the quiet check below moves it back to waiting.
        if agent.status == PERMISSION:
            agent.set_status(WORKING, agent.activity.removeprefix("Needs permission: "))
            self._changed(agent)

    def interrupt(self, agent_id: str) -> None:
        rt = self.runtimes.get(agent_id)
        if rt and rt.proc:
            rt.proc.write(b"\x1b")
            rt.escape_at = time.monotonic()

    def resize(self, agent_id: str, cols: int, rows: int, redraw: bool = False) -> None:
        rt = self.runtimes.get(agent_id)
        if not (rt and rt.proc and rt.proc.alive) or cols < 2 or rows < 2:
            return
        same = (cols, rows) == (rt.proc.cols, rt.proc.rows)
        if same and redraw:
            # Nudge the size so the app repaints for the newly attached view.
            rt.proc.resize(cols, rows - 1)
            asyncio.get_running_loop().call_later(0.05, rt.proc.resize, cols, rows)
        elif not same:
            rt.proc.resize(cols, rows)

    def subscribe(self, agent_id: str, sink: Callable[[bytes], None]) -> bytes:
        rt = self.runtimes.setdefault(agent_id, Runtime())
        rt.subscribers.add(sink)
        return bytes(rt.buffer)

    def unsubscribe(self, agent_id: str, sink: Callable[[bytes], None]) -> None:
        rt = self.runtimes.get(agent_id)
        if rt:
            rt.subscribers.discard(sink)

    # ---- hook events & housekeeping ----------------------------------------

    def hook_event(self, agent_id: str, payload: dict[str, Any]) -> None:
        agent = self.agents.get(agent_id)
        if agent is None:
            return
        harness = self.harnesses.get(agent.harness)
        if harness:
            harness.handle_event(agent, payload)
            self._changed(agent)

    def start(self) -> None:
        self._tick_task = asyncio.get_running_loop().create_task(self._tick())

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(2)
            now = time.monotonic()
            for agent_id, rt in list(self.runtimes.items()):
                if not rt.proc:
                    continue
                rt.proc.poll()
                agent = self.agents.get(agent_id)
                if not (agent and rt.proc.alive):
                    continue
                if agent.status == STARTING and now - rt.last_output > STARTUP_QUIET_SECONDS:
                    # No session yet and nothing moving on screen: it is asking
                    # something before it starts (trust this folder? log in?).
                    agent.set_status(IDLE, "Waiting for you: check its terminal")
                    agent.unread = True
                    self._changed(agent)
                elif agent.status == WORKING and time.time() - agent.status_since > 2:
                    # After an Esc, a short silence is enough to call it stopped.
                    quiet = 2.5 if rt.escape_at > now - QUIET_SECONDS else QUIET_SECONDS
                    if now - rt.last_output <= quiet:
                        continue
                    # Working agents animate a spinner; silence means it was
                    # interrupted (Esc) or a prompt was denied without a hook firing.
                    agent.set_status(WAITING, "Stopped (interrupted?)")
                    self._changed(agent)

    async def shutdown(self) -> None:
        if self._tick_task:
            self._tick_task.cancel()
        procs = [rt.proc for rt in self.runtimes.values() if rt.proc and rt.proc.alive]
        for proc in procs:
            proc.terminate()
        for _ in range(30):
            if not any(p.alive for p in procs):
                break
            await asyncio.sleep(0.1)
            for p in procs:
                p.poll()
        if self._save_handle:
            self._save_handle.cancel()
        for agent in self.agents.values():
            if agent.status != EXITED:
                agent.status, agent.activity = EXITED, "Agent Wrangler stopped"
            agent.unread = False
        self._save_now()
