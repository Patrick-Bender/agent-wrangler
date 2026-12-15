"""Claude Code harness.

Status comes from Claude Code hooks, injected per session with --settings, so
the user's own settings files are never modified. Every session gets an
explicit --session-id, so it can be resumed after it (or the server) exits.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .base import IDLE, PERMISSION, STARTING, WAITING, WORKING, Harness, LaunchContext

if TYPE_CHECKING:
    from ..agents import Agent

CLAUDE_HOME = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")

HOOK_EVENTS = [
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PermissionRequest",
    "Notification",
    "Stop",
]
TOOL_EVENTS = {"PreToolUse", "PostToolUse", "PermissionRequest"}


def _clip(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def describe_tool(name: str, tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return name
    for key in ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt"):
        val = tool_input.get(key)
        if isinstance(val, str) and val:
            return f"{name}: {_clip(val, 160)}"
    return name


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _read_lines(path: Path, head: int, tail: int) -> tuple[list[str], list[str]]:
    with open(path, "rb") as f:
        size = f.seek(0, 2)
        f.seek(0)
        first = f.read(head).decode("utf-8", "replace").splitlines()[:-1]
        f.seek(max(0, size - tail))
        last = f.read().decode("utf-8", "replace").splitlines()
        if size > tail:
            last = last[1:]  # first line is probably cut in half
    return first, last


def _loads(line: str) -> dict | None:
    try:
        d = json.loads(line)
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def last_assistant_text(transcript_path: str) -> str:
    try:
        _, lines = _read_lines(Path(transcript_path), 0, 512 * 1024)
    except OSError:
        return ""
    for line in reversed(lines):
        d = _loads(line)
        if d and d.get("type") == "assistant" and not d.get("isSidechain"):
            text = _text_of((d.get("message") or {}).get("content")).strip()
            if text:
                return text
    return ""


def _is_real_prompt(d: dict) -> bool:
    return d.get("type") == "user" and not d.get("isMeta") and not d.get("isSidechain")


_meta_cache: dict[str, tuple[tuple[float, int], dict]] = {}


def transcript_meta(path: Path) -> dict:
    st = path.stat()
    key = (st.st_mtime, st.st_size)
    cached = _meta_cache.get(str(path))
    if cached and cached[0] == key:
        return cached[1]
    meta: dict[str, Any] = {"cwd": None, "title": None, "first_prompt": None, "last_prompt": None}
    first, last = _read_lines(path, 64 * 1024, 512 * 1024)
    for line in first:
        d = _loads(line)
        if not d:
            continue
        meta["cwd"] = meta["cwd"] or d.get("cwd")
        if not meta["first_prompt"] and _is_real_prompt(d):
            text = _text_of((d.get("message") or {}).get("content")).strip()
            if text and not text.startswith("<"):
                meta["first_prompt"] = _clip(text, 200)
    for line in reversed(last):
        d = _loads(line)
        if not d:
            continue
        t = d.get("type")
        if t == "custom-title" and d.get("customTitle"):
            meta["title"] = d["customTitle"]  # a name you chose beats an AI title
        elif t == "ai-title" and not meta["title"]:
            meta["title"] = d.get("aiTitle")
        elif t == "summary" and not meta["title"]:
            meta["title"] = d.get("summary")
        elif t == "last-prompt" and not meta["last_prompt"]:
            meta["last_prompt"] = _clip(d.get("lastPrompt") or "", 200)
        meta["cwd"] = meta["cwd"] or d.get("cwd")
    _meta_cache[str(path)] = (key, meta)
    return meta


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class ClaudeCodeHarness(Harness):
    id = "claude"
    name = "Claude Code"

    def __init__(self, binary: str | None = None) -> None:
        self.binary = binary or os.environ.get("AGENT_WRANGLER_CLAUDE_BIN") or shutil.which("claude") or "claude"
        self._settings_path: str | None = None

    def available(self) -> bool:
        return shutil.which(self.binary) is not None or os.path.isfile(self.binary)

    def _settings(self, ctx: LaunchContext) -> str:
        if self._settings_path is None:
            hook = {"type": "command", "command": ctx.hook_command, "timeout": 5}
            hooks = {
                ev: [{"matcher": "*", "hooks": [hook]} if ev in TOOL_EVENTS else {"hooks": [hook]}]
                for ev in HOOK_EVENTS
            }
            path = Path(ctx.state_dir) / "claude-hooks.json"
            path.write_text(json.dumps({"hooks": hooks}, indent=2))
            self._settings_path = str(path)
        return self._settings_path

    def launch_argv(self, agent: Agent, prompt: str | None, ctx: LaunchContext) -> list[str]:
        agent.session_id = str(uuid.uuid4())
        argv = [self.binary, "--session-id", agent.session_id, "--settings", self._settings(ctx), *agent.args]
        if agent.name:
            argv += ["--name", agent.name]
        if prompt:
            argv += ["--", prompt]
        return argv

    def resume_argv(self, agent: Agent, ctx: LaunchContext, fork: bool = False) -> list[str] | None:
        if not agent.session_id:
            return None
        argv = [self.binary, "--resume", agent.session_id, "--settings", self._settings(ctx), *agent.args]
        if fork:
            argv.append("--fork-session")  # SessionStart reports the new id
        return argv

    def handle_event(self, agent: Agent, payload: dict[str, Any]) -> None:
        event = payload.get("hook_event_name")
        if sid := payload.get("session_id"):
            agent.session_id = sid
        if tp := payload.get("transcript_path"):
            agent.extra["transcript_path"] = tp

        if event == "SessionStart":
            if agent.status in (STARTING, IDLE):
                agent.set_status(IDLE, "")
        elif event == "UserPromptSubmit":
            agent.last_prompt = _clip(payload.get("prompt") or "", 500)
            agent.set_status(WORKING, "Thinking…")
        elif event == "PreToolUse":
            agent.set_status(WORKING, describe_tool(payload.get("tool_name", "tool"), payload.get("tool_input")))
        elif event == "PostToolUse":
            if agent.status != WORKING:
                agent.set_status(WORKING, agent.activity)
        elif event == "PermissionRequest":
            tool = describe_tool(payload.get("tool_name", "tool"), payload.get("tool_input"))
            agent.set_status(PERMISSION, f"Needs permission: {tool}")
        elif event == "Notification":
            message = payload.get("message") or ""
            kind = payload.get("notification_type") or ""
            if kind == "permission_prompt" or "permission" in message.lower():
                if agent.status != PERMISSION:  # PermissionRequest usually got here first, with more detail
                    agent.set_status(PERMISSION, message or "Needs permission")
            elif agent.status == WORKING:
                agent.set_status(WAITING, message)
        elif event == "Stop":
            text = payload.get("last_assistant_message")
            if not isinstance(text, str) or not text.strip():
                text = last_assistant_text(agent.extra.get("transcript_path", ""))
            agent.last_message = text.strip()[:4000]
            agent.set_status(WAITING, "")

    # ---- importing sessions started elsewhere -------------------------------

    def importable_sessions(self, exclude_pids: set[int]) -> list[dict[str, Any]]:
        live: dict[str, dict] = {}
        for f in (CLAUDE_HOME / "sessions").glob("*.json"):
            d = _loads(f.read_text(errors="replace")) if f.is_file() else None
            if not d or not d.get("sessionId") or not isinstance(d.get("pid"), int):
                continue
            if d["pid"] in exclude_pids or d["pid"] == os.getpid() or not _pid_alive(d["pid"]):
                continue
            if d.get("kind") not in (None, "interactive"):
                continue
            live[d["sessionId"]] = d

        transcripts = sorted(
            (CLAUDE_HOME / "projects").glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True
        )[:60]
        by_id = {p.stem: p for p in transcripts}
        for sid in live:
            if sid not in by_id:
                hits = list((CLAUDE_HOME / "projects").glob(f"*/{sid}.jsonl"))
                if hits:
                    by_id[sid] = hits[0]

        out = []
        for sid, path in by_id.items():
            try:
                meta = transcript_meta(path)
                mtime = path.stat().st_mtime
            except OSError:
                continue
            reg = live.get(sid, {})
            if not meta["first_prompt"] and not reg:
                continue  # empty session: nothing worth importing
            out.append(
                {
                    "session_id": sid,
                    "title": reg.get("name") or meta["title"] or meta["first_prompt"] or sid[:8],
                    "cwd": reg.get("cwd") or meta["cwd"],
                    "last_prompt": meta["last_prompt"] or meta["first_prompt"],
                    "updated_at": mtime,
                    "live": bool(reg),
                    "pid": reg.get("pid"),
                    "live_status": reg.get("status"),
                }
            )
        out.sort(key=lambda s: (not s["live"], -s["updated_at"]))
        return out

    async def release_external(self, session: dict[str, Any]) -> None:
        pid = session.get("pid")
        if not pid or not _pid_alive(pid):
            return
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            await asyncio.sleep(0.2)
            if not _pid_alive(pid):
                return
        os.kill(pid, signal.SIGKILL)
        await asyncio.sleep(0.3)
