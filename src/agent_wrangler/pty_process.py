"""A child process attached to a pseudo-terminal, driven by an asyncio loop.

POSIX only (Linux and macOS), standard library only.

The app runs this loop on a background thread next to the GUI thread, so
processes are started with subprocess (fork+exec in C, safe in a threaded
program) rather than os.fork. A tiny helper then makes the pty the child's
controlling terminal, so it gets SIGWINCH on resize and /dev/tty works.
"""

from __future__ import annotations

import asyncio
import errno
import fcntl
import os
import signal
import struct
import subprocess
import sys
import termios
from typing import Callable

# Runs in the child: claim the pty (stdin) as controlling terminal, then exec.
_CTTY_HELPER = r"""
import fcntl, os, sys, termios
try:
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
except OSError:
    pass
try:
    os.execvp(sys.argv[1], sys.argv[1:])
except OSError as e:
    sys.stderr.write("agent-wrangler: failed to start %r: %s\r\n" % (sys.argv[1], e))
    sys.exit(127)
"""


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


class PtyProcess:
    def __init__(
        self,
        argv: list[str],
        cwd: str,
        env: dict[str, str],
        cols: int,
        rows: int,
        on_output: Callable[[bytes], None],
        on_exit: Callable[[int | None], None],
    ) -> None:
        self.argv = argv
        self.cwd = cwd
        self.env = env
        self.cols = cols
        self.rows = rows
        self._on_output = on_output
        self._on_exit = on_exit
        self.proc: subprocess.Popen | None = None
        self.fd: int | None = None
        self.exit_code: int | None = None
        self._wbuf = bytearray()
        self._loop = asyncio.get_running_loop()
        self._closed = False

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc else None

    @property
    def alive(self) -> bool:
        return self.proc is not None and not self._closed

    def start(self) -> None:
        master, slave = os.openpty()
        _set_winsize(slave, self.cols, self.rows)
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-I", "-c", _CTTY_HELPER, *self.argv],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=self.cwd,
                env=self.env,
                start_new_session=True,  # own session + process group, so killpg reaches it all
                close_fds=True,
            )
        finally:
            os.close(slave)
        os.set_blocking(master, False)
        self.fd = master
        self._loop.add_reader(master, self._on_readable)

    def _on_readable(self) -> None:
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return
        except OSError as e:  # Linux raises EIO once the child side is gone
            if e.errno != errno.EIO:
                raise
            data = b""
        if data:
            self._on_output(data)
        else:
            self._close()

    def write(self, data: bytes) -> None:
        if not self.alive:
            return
        if self._wbuf:
            self._wbuf += data
            return
        try:
            n = os.write(self.fd, data)
        except BlockingIOError:
            n = 0
        except OSError:
            return
        if n < len(data):
            self._wbuf += data[n:]
            self._loop.add_writer(self.fd, self._on_writable)

    def _on_writable(self) -> None:
        try:
            n = os.write(self.fd, self._wbuf)
        except BlockingIOError:
            return
        except OSError:
            self._wbuf.clear()
            n = 0
        del self._wbuf[:n]
        if not self._wbuf:
            self._loop.remove_writer(self.fd)

    def resize(self, cols: int, rows: int) -> None:
        self.cols, self.rows = cols, rows
        if self.alive:
            try:
                _set_winsize(self.fd, cols, rows)
            except OSError:
                pass

    def terminate(self) -> None:
        """SIGHUP/SIGTERM the process group, escalating to SIGKILL."""
        if not self.alive:
            return
        for sig in (signal.SIGHUP, signal.SIGTERM):
            self._signal_group(sig)
        self._loop.call_later(3, self._signal_group, signal.SIGKILL)

    def _signal_group(self, sig: int) -> None:
        if self.proc is None or self.exit_code is not None:
            return
        try:
            os.killpg(self.proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def poll(self) -> None:
        """Notice an exited child even if a grandchild still holds the pty open."""
        if self.alive and self.proc.poll() is not None:
            self._close(reap=False)
            self._finish()

    def _close(self, reap: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        self._loop.remove_reader(self.fd)
        if self._wbuf:
            self._loop.remove_writer(self.fd)
        os.close(self.fd)
        if reap:
            self._reap(0)

    def _reap(self, attempt: int) -> None:
        if self.proc.poll() is None:  # output closed but not dead yet
            if attempt == 20:
                self._signal_group(signal.SIGKILL)
            self._loop.call_later(0.1, self._reap, attempt + 1)
            return
        self._finish()

    def _finish(self) -> None:
        if self.exit_code is None:
            self.exit_code = self.proc.returncode
            self._on_exit(self.exit_code)
