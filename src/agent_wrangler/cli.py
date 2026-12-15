"""Entry point: `agent-wrangler` opens the app window."""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import logging.handlers
import os
import subprocess
import sys
import urllib.request
from pathlib import Path


def _import_login_env() -> None:
    """Adopt the login shell's environment when started from a desktop launcher.

    Apps opened from Finder or an app menu get a bare environment, without the
    PATH (or API keys) your shell profile sets up, so `claude` wouldn't be found.
    """
    if sys.stdin is not None and sys.stdin.isatty():
        return  # started from a terminal: the environment is already right
    shell = os.environ.get("SHELL") or ("/bin/zsh" if sys.platform == "darwin" else "/bin/bash")
    marker = "__AGENT_WRANGLER_ENV__"
    try:
        out = subprocess.run(
            [shell, "-lic", f"printf '%s' {marker}; env -0"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=8,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return
    _, _, env_blob = out.partition(marker.encode())
    for entry in env_blob.split(b"\0"):
        key, sep, value = entry.decode("utf-8", "replace").partition("=")
        if sep and key and key not in ("PWD", "OLDPWD", "SHLVL", "_"):
            os.environ[key] = value


GTK_HELP = """Agent Wrangler needs GTK's WebKit web view and its Python bindings (PyGObject).
  Ubuntu/Debian:  sudo apt install python3-gi gir1.2-webkit2-4.1
  Fedora:         sudo dnf install python3-gobject webkit2gtk4.1
  Arch:           sudo pacman -S python-gobject webkit2gtk-4.1"""


def _ensure_gtk() -> None:
    """Make the system's PyGObject importable (Linux).

    PyGObject is tied to the system's GTK libraries, so it comes from the
    distribution rather than from pip. Python packages it compiles only
    work with the system Python's version, so we must be running on it.
    """
    try:
        import gi  # noqa: F401 - already importable (e.g. a venv with system site-packages)
    except ImportError:
        system_python = next((p for p in ("/usr/bin/python3", "/usr/local/bin/python3") if os.path.exists(p)), None)
        probe = None
        if system_python:
            try:
                probe = subprocess.run(
                    [system_python, "-I", "-c",
                     "import gi, os, sys; print(sys.version_info[0], sys.version_info[1], "
                     "os.path.dirname(os.path.dirname(gi.__file__)))"],
                    capture_output=True, text=True, timeout=10,
                ).stdout.split(maxsplit=2)
            except (OSError, subprocess.TimeoutExpired):
                probe = None
        if not probe or len(probe) != 3:
            _fatal(GTK_HELP)
        major, minor, path = int(probe[0]), int(probe[1]), probe[2].strip()
        if (major, minor) != sys.version_info[:2]:
            _fatal(
                f"Agent Wrangler is running on Python {sys.version_info[0]}.{sys.version_info[1]}, but your "
                f"system's GTK bindings are for Python {major}.{minor}. Reinstall it on the system Python:\n"
                f"  uv tool install --reinstall --python {system_python} "
                f"git+https://github.com/Patrick-Bender/agent-wrangler"
            )
        sys.path.append(path)  # after our own packages, so those still win
    import gi

    try:
        gi.require_version("Gtk", "3.0")
        try:
            gi.require_version("WebKit2", "4.1")
        except ValueError:
            gi.require_version("WebKit2", "4.0")
    except ValueError:
        _fatal(GTK_HELP)


def _fatal(message: str) -> None:
    """Report a startup problem in the terminal, the log and, if launched from a menu, a notification."""
    logging.error(message)
    print(message, file=sys.stderr)
    if not (sys.stdin is not None and sys.stdin.isatty()) and sys.platform.startswith("linux"):
        try:
            subprocess.run(["notify-send", "Agent Wrangler can't start", message.splitlines()[0]], timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
    sys.exit(1)


def _setup_logging(state_dir: Path, debug: bool = False) -> None:
    handler = logging.handlers.RotatingFileHandler(state_dir / "agent-wrangler.log", maxBytes=2_000_000, backupCount=1)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("aiohttp.access").setLevel(logging.INFO if debug else logging.WARNING)


def _focus_running_instance(state_dir: Path) -> bool:
    try:
        info = json.loads((state_dir / "instance.json").read_text())
        req = urllib.request.Request(
            f"http://127.0.0.1:{info['port']}/api/focus",
            data=b"{}",
            headers={"Content-Type": "application/json", "X-Agent-Wrangler-Token": info["token"]},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=3).read()
        return True
    except (OSError, ValueError, KeyError):
        return False


def main() -> None:
    if os.name != "posix":
        sys.exit("Agent Wrangler runs on Linux and macOS (it needs POSIX pseudo-terminals).")

    p = argparse.ArgumentParser(prog="agent-wrangler", description="Desktop app for running many Claude Code sessions.")
    p.add_argument("--cwd", help="Default folder for new agents (default: the current folder, or your home folder "
                                 "when started from a launcher)")
    p.add_argument("--claude-bin", help="Path to the claude executable (default: found on PATH)")
    p.add_argument(
        "--state-dir",
        default=os.environ.get("AGENT_WRANGLER_HOME") or str(Path.home() / ".agent-wrangler"),
        help="Where agent records and logs are kept (default: ~/.agent-wrangler)",
    )
    p.add_argument("--debug", action="store_true", help="Log every request and enable the web inspector")
    p.add_argument("--install-launcher", action="store_true",
                   help="Add Agent Wrangler to your app menu (Linux) or ~/Applications (macOS), then exit")
    args = p.parse_args()

    if args.install_launcher:
        from .launcher import install

        print(install())
        return

    state_dir = Path(args.state_dir).expanduser()
    state_dir.mkdir(parents=True, exist_ok=True)
    _setup_logging(state_dir, args.debug)

    # One window per state dir: a second launch just brings the first forward.
    lock = open(state_dir / "instance.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if _focus_running_instance(state_dir):
            return
        sys.exit("Agent Wrangler is already running.")

    from_launcher = not (sys.stdin is not None and sys.stdin.isatty())
    _import_login_env()
    default_cwd = args.cwd or (str(Path.home()) if from_launcher else os.getcwd())

    if sys.platform.startswith("linux"):
        _ensure_gtk()

    from .agents import AgentManager
    from .app import run
    from .harnesses import default_harnesses

    harnesses = default_harnesses(args.claude_bin)
    if not harnesses["claude"].available():
        logging.warning("can't find Claude Code (%s)", harnesses["claude"].binary)
        print(f"warning: can't find Claude Code ({harnesses['claude'].binary}); pass --claude-bin", file=sys.stderr)
    manager = AgentManager(harnesses, state_dir, os.path.abspath(os.path.expanduser(default_cwd)))

    def write_instance(port: int) -> None:
        path = state_dir / "instance.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"port": port, "token": manager.token, "pid": os.getpid()}, f)

    try:
        code = run(manager, state_dir, on_ready=write_instance, debug=args.debug)
    finally:
        (state_dir / "instance.json").unlink(missing_ok=True)
    sys.exit(code)


if __name__ == "__main__":
    main()
