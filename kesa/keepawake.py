"""Keep the computer from going to sleep while a payout sends.

A big payout can run overnight, with a wait between payments. If the computer
sleeps mid-payment, that row is left held for the user to check, so a live run
asks the operating system not to sleep until it ends (finished, stopped or
failed). Only sleep is held off: the screen may still turn off.

- Windows: ``SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)`` on the
  thread that sends, cleared with ``ES_CONTINUOUS`` when the run ends. Windows
  ties the request to that thread and drops it if the thread or process ends.
- macOS: ``caffeinate -i -w <pid>`` (idle sleep only), stopped when the run ends;
  it also quits by itself if Kesa does.
- Linux: ``systemd-inhibit --what=sleep`` where it exists, holding the lock for
  a ``tail --pid=<pid>`` that quits by itself if Kesa does. Elsewhere, nothing.

``keep_awake()`` never raises an Exception and never stops a run: if the request can't be
made, the run goes on as before. Nesting and runs on several threads are safe.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
from contextlib import contextmanager

WHY = "Sending a payout"

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

# Windows: how many keep_awake() blocks this thread is inside. The request is
# per thread, and clearing it clears it for the whole thread, so only the
# outermost block sets and clears it.
_local = threading.local()


def _platform() -> str:
    return sys.platform


def _win_set_state(flags: int) -> int:
    """The Windows call. Returns the previous state, 0 on failure."""
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.SetThreadExecutionState.restype = ctypes.c_uint32
    kernel32.SetThreadExecutionState.argtypes = [ctypes.c_uint32]
    return int(kernel32.SetThreadExecutionState(flags))


def _helper_argv(platform: str, pid: int):
    """The command that holds off sleep on macOS / Linux, or None."""
    if platform == "darwin":
        if shutil.which("caffeinate"):
            return ["caffeinate", "-i", "-w", str(pid)]
    elif platform.startswith("linux"):
        if shutil.which("systemd-inhibit") and shutil.which("tail"):
            return ["systemd-inhibit", "--what=sleep", "--who=Kesa", f"--why={WHY}",
                    "--mode=block", "tail", f"--pid={pid}", "-f", "/dev/null"]
    return None


def _spawn(argv):
    """Start the helper in its own process group (so ending it ends its child)."""
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, close_fds=True,
                            start_new_session=True)


def _end(proc) -> None:
    try:
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except Exception:
            proc.terminate()
        try:
            proc.wait(timeout=1)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                proc.kill()
            proc.wait(timeout=1)
    except Exception:
        pass


def _acquire():
    """Ask not to sleep. Returns what ``_release`` needs to undo it."""
    platform = _platform()
    if platform == "win32":
        depth = getattr(_local, "depth", 0)
        if depth == 0:
            try:
                _win_set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            except Exception:
                pass
        _local.depth = depth + 1        # counted even if the call failed: balanced
        return ("win", None)
    argv = _helper_argv(platform, os.getpid())
    if argv is None:
        return None
    return ("helper", _spawn(argv))


def _release(held) -> None:
    if held is None:
        return
    kind, proc = held
    if kind == "win":
        depth = getattr(_local, "depth", 0)
        if depth <= 0:                  # never acquired on this thread
            return
        _local.depth = depth - 1
        if depth == 1:
            _win_set_state(ES_CONTINUOUS)
    elif proc is not None:
        _end(proc)


@contextmanager
def keep_awake():
    """Hold off sleep for the block (the screen may still turn off). Use it on
    the thread that sends. Never raises; the block's own errors pass through."""
    try:
        held = _acquire()
    except Exception:
        held = None
    try:
        yield
    finally:
        try:
            _release(held)
        except Exception:
            pass
