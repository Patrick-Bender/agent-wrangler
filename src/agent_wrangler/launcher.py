"""Install a desktop launcher: an app-menu entry on Linux, an .app on macOS."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import sys
from pathlib import Path

ICON = Path(__file__).with_name("static") / "icon.svg"


def _command() -> str:
    exe = shutil.which("agent-wrangler")
    if exe:
        return shlex.quote(os.path.realpath(exe)) if os.path.isabs(exe) else shlex.quote(exe)
    return f"{shlex.quote(sys.executable)} -m agent_wrangler"


def install() -> str:
    if sys.platform == "darwin":
        return _install_macos()
    return _install_linux()


def _install_linux() -> str:
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    icon_dir = data / "icons/hicolor/scalable/apps"
    icon_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ICON, icon_dir / "agent-wrangler.svg")
    apps = data / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    entry = apps / "agent-wrangler.desktop"
    entry.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Agent Wrangler\n"
        "Comment=Run and wrangle many Claude Code sessions\n"
        f"Exec={_command()}\n"
        "Icon=agent-wrangler\n"
        "Terminal=false\n"
        "Categories=Development;\n"
        "StartupWMClass=agent-wrangler\n"
    )
    return f"Installed {entry}: look for Agent Wrangler in your app menu."


def _install_macos() -> str:
    app = Path.home() / "Applications/Agent Wrangler.app"
    macos = app / "Contents/MacOS"
    macos.mkdir(parents=True, exist_ok=True)
    (app / "Contents/Info.plist").write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Agent Wrangler</string>
  <key>CFBundleDisplayName</key><string>Agent Wrangler</string>
  <key>CFBundleIdentifier</key><string>com.github.agent-wrangler</string>
  <key>CFBundleExecutable</key><string>agent-wrangler</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleVersion</key><string>0.1.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
"""
    )
    script = macos / "agent-wrangler"
    script.write_text(f"#!/bin/sh\nexec {_command()} \"$@\"\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return f"Installed {app}: open it from ~/Applications, Spotlight or Launchpad."
