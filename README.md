# agent-wrangler

A desktop app for running many Claude Code sessions at once.

Every agent is one real, interactive `claude` session, shown as a tile. The window is split in two:

- **Needs you** (top): agents that finished a turn, are waiting on a permission prompt, or have stopped.
- **Working** (bottom): agents in the middle of a turn.

Click a tile (or press its number key) to drop into the full Claude Code terminal for that agent. There you can answer it, approve tools, press Esc to interrupt, use slash commands, and anything else you'd do in a normal terminal. `Ctrl+]` takes you back to the tiles.

It runs on Linux and macOS, in a native window that uses the system's own web view: WebKitGTK on Linux, WKWebView (Safari's engine) on macOS. Nothing like a bundled browser is downloaded, so the whole install is about 15 MB.

## Install & run

You need [uv](https://docs.astral.sh/uv/) and Claude Code (`claude` on your `PATH`).

**macOS**

```sh
uv tool install git+https://github.com/Patrick-Bender/agent-wrangler
agent-wrangler --install-launcher   # optional: ~/Applications/Agent Wrangler.app
agent-wrangler
```

**Linux**

The window uses GTK's WebKit through your distribution's Python bindings. Those only work with the system Python, so install the app on it:

```sh
sudo apt install python3-gi gir1.2-webkit2-4.1        # Fedora: python3-gobject webkit2gtk4.1
uv tool install --python /usr/bin/python3 git+https://github.com/Patrick-Bender/agent-wrangler
agent-wrangler --install-launcher   # optional: app-menu entry
agent-wrangler
```

Many desktop installs already have both packages. If something is missing, or the app ends up on another Python, it says exactly what to run instead of crashing.

**From a clone**: `uv run agent-wrangler`. On Linux, set the environment up on the system Python first: `uv sync --python /usr/bin/python3`.

Starting it again while it's open brings the existing window forward. Closing the window stops your agents, after asking if any are running. Their tiles are kept, so you can resume them next time (one by one, or with **Resume all stopped**). Each one continues its conversation where it left off.

Options:

| Option | Default | |
|---|---|---|
| `--cwd` | the current folder (your home folder when opened from a launcher) | default folder for new agents |
| `--claude-bin` | `claude` on `PATH` (`AGENT_WRANGLER_CLAUDE_BIN`) | |
| `--state-dir` | `~/.agent-wrangler` (`AGENT_WRANGLER_HOME`) | agent records, window size, log |
| `--install-launcher` | | add a launcher, then exit |
| `--debug` | | log every request and page error to `~/.agent-wrangler/agent-wrangler.log`; right-click → Inspect Element |

When opened from a launcher, the app loads your login shell's environment, like a terminal would. So `claude` is found even in `~/.local/bin` or Homebrew, and keys set in your shell profile reach the agents.

## Using it

- **+ New agent** (`N`): pick a folder, an optional first prompt, and optional extra `claude` arguments (`--model opus`, `--permission-mode acceptEdits`, …). With no prompt, the terminal opens so you can type.
- **Import session** (`I`): lists your recent Claude Code sessions from `~/.claude/projects`, newest first. Sessions that are still running in another terminal are marked.
  - **Resume here**: reopens a session that isn't running with `claude --resume`.
  - **Take over**: closes the session in the other terminal (SIGTERM), then continues it here with its full history.
  - **Fork**: leaves the other terminal alone and continues a copy here (`--fork-session`).
- **In the terminal view**:
  - `Ctrl+]`: back to the board.
  - `Alt+]` / **Next waiting →**: jump to the next agent that needs you.
  - `Shift+Enter`: newline in the prompt.
  - `Ctrl+Shift+C`: copy the selection.
  - **Interrupt**: sends Esc.
  - **Kill**: ends the process. It can be resumed later.
  - **Remove**: kills the agent and drops its tile.
  - Click the name to rename the agent.
- **Notifications**: when the window isn't focused, a native notification appears as soon as an agent finishes or needs permission. The window title always shows how many agents need you.
- **Links**: links clicked inside a terminal open in your normal browser.

## How it works

```
native window (system web view: tiles + xterm.js) ⇄ WebSocket ⇄ backend thread (aiohttp) ⇄ pty ⇄ claude
                                                                      ↑
                                                     hook.py ← Claude Code hooks (POST status)
```

- **Window and backend**: [pywebview](https://pywebview.flowrl.com/) opens a native window with the OS's web view, which renders the HTML + xterm.js UI. The UI talks to an in-process backend that runs on its own thread.
- **Terminals**: each agent runs in a pseudo-terminal opened with Python's standard library, so there is nothing native to compile. The server keeps the last 4 MB of output, so a newly opened view can catch up, and then streams live.
- **Status**: hooks are injected per session with `claude --settings <file>`. Your own settings files are never touched. The events are `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PermissionRequest`, `Notification` and `Stop`. Each one forwards its JSON to the server, which updates the tile: the prompt, the current tool, and the final reply. Two cases don't fire a hook: pressing Esc, and a session that is still at a startup question such as "trust this folder?". For those the server watches the screen. A working Claude Code always animates its spinner, so a silent screen means it stopped.
- **Resuming**: every new session gets an explicit `--session-id`, so it can always be brought back with `claude --resume`.
- **Only the app gets in**: the backend listens on a random loopback port that changes every launch, and every request must carry a secret generated at launch. Only the app's window (as a cookie) and its agents' hooks (as a header) have it. A browser pointed at the port gets *403: Agent Wrangler only runs in its own window*, and cross-site requests are refused too.

### Adding another agent harness

Harnesses live in `src/agent_wrangler/harnesses/`. To add one, subclass `Harness` (`base.py`) and implement:

- `launch_argv`: the command that starts a session.
- `resume_argv`: optional, the command that brings an exited session back.
- `handle_event`: turns the harness's events into the generic statuses (`working`, `waiting`, `permission`, …).
- `importable_sessions` / `release_external`: optional, for importing sessions started elsewhere.

Then register the class in `harnesses/__init__.py`. If there is more than one harness, the *New agent* dialog shows a selector.

## Layout

```
src/agent_wrangler/
  cli.py            entry point: single instance, login env, GTK setup, logging
  app.py            native window (pywebview), backend thread, notifications
  launcher.py       --install-launcher (.desktop / .app)
  server.py         internal HTTP + WebSocket API (token-locked)
  agents.py         agent records, lifecycle, persistence, status heuristics
  pty_process.py    asyncio-driven pseudo-terminal process
  hook.py           hook forwarder run by the agent (stdlib only)
  harnesses/        base.py (interface), claude_code.py
  static/           index.html, app.js, style.css, vendor/ (xterm.js 6)
```
