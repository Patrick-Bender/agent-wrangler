"""The desktop app: a native window around the agent backend.

The window is the operating system's own web view, through pywebview:
WebKitGTK on Linux, WKWebView on macOS. The GUI owns the main thread (macOS
requires it); the agent backend runs its own asyncio loop on a background
thread.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

import webview

from .agents import AgentManager
from .harnesses.base import EXITED, IDLE, PERMISSION, WAITING
from .server import make_app, start_server

log = logging.getLogger(__name__)
ICON = Path(__file__).with_name("static") / "icon.svg"
NEEDS_YOU = {WAITING, PERMISSION, IDLE}
APP_NAME = "Agent Wrangler"
QUIT_MESSAGE = "Quitting stops your running agents. You can resume them next time you open Agent Wrangler."


class Backend:
    """Runs the agent manager and its internal server on a background thread."""

    def __init__(self, manager: AgentManager, debug: bool = False) -> None:
        self.manager = manager
        self.debug = debug
        self.loop = asyncio.new_event_loop()
        self.port = 0
        self.on_focus = lambda: None
        self.on_window_size = lambda w, h: None
        self._runner = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, name="agent-backend", daemon=True)

    def start(self) -> int:
        self._thread.start()
        self._ready.wait()
        if self._error:
            raise self._error
        return self.port

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._setup())
        except BaseException as e:  # noqa: BLE001 - reported to the starting thread
            self._error = e
            self._ready.set()
            return
        self._ready.set()
        self.loop.run_forever()

    async def _setup(self) -> None:
        app = make_app(
            self.manager,
            on_focus=lambda: self.on_focus(),
            on_notify=notify,
            debug=self.debug,
            on_window_size=lambda w, h: self.on_window_size(w, h),
        )
        self._runner, self.port = await start_server(app)
        self.manager.server_url = f"http://127.0.0.1:{self.port}"
        self.manager.start()

    def call(self, fn, *args) -> None:
        self.loop.call_soon_threadsafe(fn, *args)

    def stop(self) -> None:
        async def shutdown():
            await self.manager.shutdown()
            await self._runner.cleanup()
            rest = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for t in rest:
                t.cancel()
            await asyncio.gather(*rest, return_exceptions=True)

        try:
            asyncio.run_coroutine_threadsafe(shutdown(), self.loop).result(timeout=10)
        except Exception:  # noqa: BLE001 - quitting anyway
            log.exception("shutdown failed")
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=2)


def notify(title: str, body: str) -> None:
    """Native desktop notification (the page decides when one is wanted)."""
    try:
        if sys.platform == "darwin":
            script = f"display notification {_applescript_str(body)} with title {_applescript_str(title)}"
            subprocess.Popen(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif shutil.which("notify-send"):
            subprocess.Popen(
                ["notify-send", "--app-name", APP_NAME, "--icon", str(ICON), "--", title, body],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except OSError:
        log.exception("notification failed")


def _applescript_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _load_geometry(path: Path) -> dict:
    try:
        g = json.loads(path.read_text())
        # Size only: a remembered position can land off-screen after a monitor
        # change, and Wayland doesn't let apps place their windows anyway.
        return {k: max(int(g[k]), 400) for k in ("width", "height") if k in g}
    except (OSError, ValueError, TypeError):
        return {}


def run(manager: AgentManager, state_dir: Path, on_ready=None, debug: bool = False) -> int:
    """Start the backend and show the window; returns when the window closes."""
    backend = Backend(manager, debug)
    backend.start()
    if on_ready:
        on_ready(backend.port)

    geometry_file = state_dir / "window.json"
    geometry = {"width": 1400, "height": 900, **_load_geometry(geometry_file)}
    window = webview.create_window(
        APP_NAME,
        f"http://127.0.0.1:{backend.port}/?t={manager.token}",
        **geometry,
        min_size=(720, 460),
        background_color="#16161a",
        text_select=True,
    )

    # The page reports its inner size (window events include the frame on GTK).
    backend.on_window_size = lambda w, h: geometry.update(width=w, height=h)

    # Title shows how many agents need you; closing asks only while agents run.
    def watch_agents() -> None:
        last_title = [None]

        def on_event(_msg: dict) -> None:
            agents = list(manager.agents.values())
            n = sum(1 for a in agents if a.status in NEEDS_YOU)
            window.confirm_close = any(a.status != EXITED for a in agents)
            title = f"({n}) {APP_NAME}" if n else APP_NAME
            if title != last_title[0]:
                last_title[0] = title
                threading.Thread(target=window.set_title, args=(title,), daemon=True).start()

        manager.listeners.add(on_event)
        on_event({})

    backend.call(watch_agents)

    gui = None
    if sys.platform.startswith("linux"):
        gui = "gtk"
        from gi.repository import GLib  # made importable by cli._ensure_gtk

        GLib.set_prgname("agent-wrangler")  # Wayland app id: matches the launcher's icon

        def bring_to_front() -> None:
            window.restore()
            window.show()
            GLib.idle_add(lambda: window.native and window.native.present() and False)

        # Ctrl+C / SIGTERM: close cleanly (agents saved, resumable) without asking.
        def on_signal() -> bool:
            window.confirm_close = False
            window.destroy()
            return False

        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, on_signal)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, on_signal)
    else:

        def bring_to_front() -> None:
            window.restore()
            window.show()

    backend.on_focus = lambda: threading.Thread(target=bring_to_front, daemon=True).start()

    webview.settings["OPEN_DEVTOOLS_IN_DEBUG"] = False  # --debug: inspector via right-click, not popped open
    webview.start(
        gui=gui,
        icon=str(ICON),
        private_mode=True,
        localization={"global.quitConfirmation": QUIT_MESSAGE},
        debug=debug,  # right-click > Inspect Element
    )

    try:
        geometry_file.write_text(json.dumps(geometry))
    except OSError:
        pass
    backend.stop()
    return 0
