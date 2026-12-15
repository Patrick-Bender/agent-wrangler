"""Internal HTTP + WebSocket server behind the app window.

It listens on a random loopback port and serves only the app: every request
must carry the per-launch secret, as a cookie (set when the window loads its
bootstrap URL) or a header (hooks, a second launch asking for focus). A
browser pointed at the port gets 403.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import socket
import webbrowser
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web

from .agents import AgentManager

STATIC = Path(__file__).with_name("static")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}

COOKIE = "aw_token"
TOKEN_HEADER = "X-Agent-Wrangler-Token"

MANAGER = web.AppKey("manager", AgentManager)
ON_FOCUS = web.AppKey("on_focus", Callable)
ON_NOTIFY = web.AppKey("on_notify", Callable)
DEBUG = web.AppKey("debug", bool)
ON_WINDOW_SIZE = web.AppKey("on_window_size", Callable)


def _hostname(host_header: str) -> str:
    return urlsplit(f"//{host_header}").hostname or ""


@web.middleware
async def guard(request: web.Request, handler):
    """Only the app itself gets in.

    The terminal sockets can type into an agent, so nothing else on the
    machine, and no web page you happen to visit, may reach them.
    """
    host = request.headers.get("Host", "")
    if _hostname(host) not in {h.strip("[]") for h in LOOPBACK_HOSTS}:
        raise web.HTTPForbidden(text="Bad Host header")
    token = request.app[MANAGER].token
    if request.path == "/" and "t" in request.query:  # bootstrap: the window's first load
        if not hmac.compare_digest(request.query["t"], token):
            raise web.HTTPForbidden(text="Agent Wrangler only runs in its own window.")
        resp = web.HTTPFound("/")
        resp.set_cookie(COOKIE, token, httponly=True, samesite="Strict", path="/")
        raise resp
    presented = request.cookies.get(COOKIE) or request.headers.get(TOKEN_HEADER, "")
    if not hmac.compare_digest(presented, token):
        raise web.HTTPForbidden(text="Agent Wrangler only runs in its own window.")
    origin = request.headers.get("Origin")
    unsafe = request.method not in ("GET", "HEAD") or request.headers.get("Upgrade", "").lower() == "websocket"
    if unsafe and origin is not None and urlsplit(origin).netloc != host:
        raise web.HTTPForbidden(text="Cross-origin request refused")
    return await handler(request)


def _agent_or_404(manager: AgentManager, agent_id: str):
    agent = manager.agents.get(agent_id)
    if agent is None:
        raise web.HTTPNotFound(text="No such agent")
    return agent


async def _json(request: web.Request) -> dict:
    try:
        data = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise web.HTTPBadRequest(text="Expected JSON")
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text="Expected a JSON object")
    return data


def _bad(e: Exception) -> web.HTTPBadRequest:
    return web.HTTPBadRequest(text=str(e), content_type="text/plain")


routes = web.RouteTableDef()


@routes.get("/")
async def index(request: web.Request):
    return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@routes.get("/api/config")
async def config(request: web.Request):
    m = request.app[MANAGER]
    return web.json_response(
        {
            "debug": request.app[DEBUG],
            "default_cwd": m.default_cwd,
            "harnesses": [{"id": h.id, "name": h.name, "available": h.available()} for h in m.harnesses.values()],
            "recent_cwds": list(dict.fromkeys(a.cwd for a in sorted(m.agents.values(), key=lambda a: -a.created_at))),
        }
    )


@routes.get("/api/agents")
async def list_agents(request: web.Request):
    return web.json_response(request.app[MANAGER].list_public())


@routes.post("/api/agents")
async def create_agent(request: web.Request):
    m = request.app[MANAGER]
    d = await _json(request)
    try:
        agent = m.create(
            d.get("harness") or "claude",
            cwd=str(d.get("cwd") or ""),
            name=str(d.get("name") or ""),
            prompt=str(d.get("prompt") or ""),
            args=str(d.get("args") or ""),
        )
    except ValueError as e:
        raise _bad(e)
    return web.json_response(m.public(agent))


@routes.get("/api/import/{harness}")
async def importable(request: web.Request):
    m = request.app[MANAGER]
    harness = request.match_info["harness"]
    if harness not in m.harnesses:
        raise web.HTTPNotFound()
    sessions = await asyncio.get_running_loop().run_in_executor(None, m.importable, harness)
    return web.json_response(sessions)


@routes.post("/api/import/{harness}")
async def do_import(request: web.Request):
    m = request.app[MANAGER]
    d = await _json(request)
    harness = request.match_info["harness"]
    if harness not in m.harnesses:
        raise web.HTTPNotFound()
    try:
        agent = await m.import_session(
            harness, str(d.get("session_id") or ""), str(d.get("mode") or "resume"), str(d.get("name") or "")
        )
    except ValueError as e:
        raise _bad(e)
    return web.json_response(m.public(agent))


@routes.post("/api/agents/{id}/{action:resume|kill|interrupt|seen|rename}")
async def agent_action(request: web.Request):
    m = request.app[MANAGER]
    agent_id, action = request.match_info["id"], request.match_info["action"]
    _agent_or_404(m, agent_id)
    try:
        if action == "resume":
            m.resume(agent_id)
        elif action == "kill":
            m.kill(agent_id)
        elif action == "interrupt":
            m.interrupt(agent_id)
        elif action == "seen":
            m.mark_seen(agent_id)
        elif action == "rename":
            m.rename(agent_id, str((await _json(request)).get("name") or ""))
    except ValueError as e:
        raise _bad(e)
    return web.json_response(m.public(m.agents[agent_id]))


@routes.delete("/api/agents/{id}")
async def delete_agent(request: web.Request):
    m = request.app[MANAGER]
    _agent_or_404(m, request.match_info["id"])
    m.remove(request.match_info["id"])
    return web.json_response({"ok": True})


@routes.post("/api/agents/{id}/hook")
async def hook(request: web.Request):
    request.app[MANAGER].hook_event(request.match_info["id"], await _json(request))
    return web.json_response({"ok": True})


@routes.post("/api/focus")
async def focus(request: web.Request):
    """A second launch of the app asks this one to come to the front."""
    request.app[ON_FOCUS]()
    return web.json_response({"ok": True})


@routes.post("/api/debug-log")
async def debug_log(request: web.Request):
    """With --debug, the page reports its errors and diagnostics into the app log."""
    if request.app[DEBUG]:
        logging.getLogger("agent_wrangler.page").info("%s", (await request.text())[:4000])
    return web.json_response({"ok": True})


@routes.post("/api/window-size")
async def window_size(request: web.Request):
    """The page reports its size, remembered for the next launch (frame excluded)."""
    d = await _json(request)
    try:
        request.app[ON_WINDOW_SIZE](int(d["width"]), int(d["height"]))
    except (KeyError, TypeError, ValueError):
        raise web.HTTPBadRequest(text="width and height expected")
    return web.json_response({"ok": True})


@routes.post("/api/notify")
async def notify(request: web.Request):
    """Desktop notification, asked for by the page when the window isn't focused."""
    d = await _json(request)
    title, body = str(d.get("title") or "")[:200], str(d.get("body") or "")[:400]
    await asyncio.get_running_loop().run_in_executor(None, request.app[ON_NOTIFY], title, body)
    return web.json_response({"ok": True})


@routes.post("/api/open-url")
async def open_url(request: web.Request):
    """Links clicked in a terminal open in your normal browser."""
    url = str((await _json(request)).get("url") or "")
    if not url.startswith(("http://", "https://")):
        raise web.HTTPBadRequest(text="Only http(s) links can be opened")
    await asyncio.get_running_loop().run_in_executor(None, webbrowser.open, url)
    return web.json_response({"ok": True})


@routes.get("/api/events")
async def events(request: web.Request):
    """Pushes the agent list, then every change to it."""
    m = request.app[MANAGER]
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)
    queue: asyncio.Queue[dict] = asyncio.Queue()
    m.listeners.add(queue.put_nowait)
    try:
        await ws.send_json({"type": "agents", "agents": m.list_public()})

        async def pump():
            while True:
                await ws.send_json(await queue.get())

        pump_task = asyncio.create_task(pump())
        async for _ in ws:  # nothing to read; wait for close
            pass
        pump_task.cancel()
    finally:
        m.listeners.discard(queue.put_nowait)
    return ws


@routes.get("/api/agents/{id}/term")
async def term(request: web.Request):
    """Terminal stream: binary frames out, JSON text frames in.

    In:  {"t": "i", "d": "<input>"}  or  {"t": "r", "cols": n, "rows": n, "redraw": bool}
    Out: the replay buffer first, then live output, as binary frames.
    """
    m = request.app[MANAGER]
    agent_id = request.match_info["id"]
    _agent_or_404(m, agent_id)
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=8 * 1024 * 1024)
    await ws.prepare(request)
    queue: asyncio.Queue[bytes] = asyncio.Queue()
    replay = m.subscribe(agent_id, queue.put_nowait)

    async def pump():
        if replay:
            await ws.send_bytes(replay)
        await ws.send_str('{"t":"ready"}')  # replay done; live output follows
        while True:
            chunk = await queue.get()
            while not queue.empty() and len(chunk) < 256 * 1024:
                chunk += queue.get_nowait()
            await ws.send_bytes(chunk)

    pump_task = asyncio.create_task(pump())
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                d = json.loads(msg.data)
            except ValueError:
                continue
            if d.get("t") == "i" and isinstance(d.get("d"), str):
                m.write(agent_id, d["d"].encode("utf-8", "replace"))
            elif d.get("t") == "r":
                m.resize(agent_id, int(d.get("cols", 0)), int(d.get("rows", 0)), bool(d.get("redraw")))
    finally:
        pump_task.cancel()
        m.unsubscribe(agent_id, queue.put_nowait)
    return ws


def make_app(
    manager: AgentManager,
    on_focus: Callable[[], None] = lambda: None,
    on_notify: Callable[[str, str], None] = lambda title, body: None,
    debug: bool = False,
    on_window_size: Callable[[int, int], None] = lambda w, h: None,
) -> web.Application:
    app = web.Application(middlewares=[guard])
    app[MANAGER] = manager
    app[ON_FOCUS] = on_focus
    app[ON_NOTIFY] = on_notify
    app[DEBUG] = debug
    app[ON_WINDOW_SIZE] = on_window_size
    app.add_routes(routes)
    app.router.add_static("/static", STATIC)
    return app


async def start_server(app: web.Application) -> tuple[web.AppRunner, int]:
    """Serve on a random free loopback port; returns the runner and the port."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    runner = web.AppRunner(app, shutdown_timeout=0.5)
    await runner.setup()
    await web.SockSite(runner, sock).start()
    return runner, sock.getsockname()[1]
