"""One writer per results file, across processes.

A results CSV is the payout's state and its double-pay guard, so only one
process may change it at a time: a live run (the app's or ``kesa pay``) holds
its lock for the whole run, and marking a held row, Check with Blink's write and
"Fix failed rows" each hold it for their read-check-write. Anything that cannot
get it refuses at once and changes nothing.

The lock is an OS lock on a small file beside the results file
(``<results>.lock``): ``msvcrt.locking`` on Windows, ``fcntl.flock`` elsewhere,
both held on this process's own open handle. The operating system drops it when
the handle closes - including when the process crashes or is killed - so a lock
file left behind is just an empty file: the next taker locks it normally.
Nothing ever deletes the lock file, so there is no stale-lock cleanup that could
race a live run. Two handles in one process conflict too (different threads,
or the app's run and its own settle), which is what we want.

Also here: the side file a run writes when another (lock-less) writer changed
the results file under it and this run's outcome for a row could not be merged
safely (``<results>.unmerged.csv``). While one exists, nothing may run, settle
or move rows in that payout: its outcomes are not in the main file yet, so a
resume could pay a row that was already paid.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

LOCKED_MESSAGE = ("This payout is being sent or changed by another Kesa window or "
                  "command. Try again when it ends.")


class RunLocked(Exception):
    """Another holder has this results file's lock. Nothing was changed."""


def lock_path(results_path) -> Path:
    """``<results>.lock``, named from the results file's real path, so every
    spelling of it (relative, another case, a short 8.3 name, a symlink)
    takes the same lock."""
    p = Path(os.path.realpath(results_path))
    return p.with_name(p.name + ".lock")


def unmerged_path(results_path) -> Path:
    p = Path(os.path.realpath(results_path))
    return p.with_name(p.name + ".unmerged.csv")


def unmerged_message(results_path) -> str:
    return (f"Outcomes a run couldn't record are in {unmerged_path(results_path)}. "
            "Check your wallet, put them into the results file, then remove that file.")


if os.name == "nt":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:  # pragma: no cover - exercised on POSIX only
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


@contextmanager
def results_lock(results_path):
    """Hold ``results_path``'s lock for the ``with`` block, or raise RunLocked
    at once (never waits). The lock file is created if missing, never removed."""
    path = lock_path(results_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not _try_lock(fd):
            raise RunLocked(LOCKED_MESSAGE)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


# A named Windows mutex that exists while a live run sends (the app's, kesa
# serve's or kesa pay's). The installer names it in AppMutex, so setup and the
# uninstaller refuse to replace or remove Kesa mid-run - even when told to
# force-close applications. Only its existence matters, so any thread may
# create it and close it. A no-op elsewhere.
RUN_MUTEX = "Kesa-6F1E4B2A-run"


@contextmanager
def windows_mutex(name: str):
    handle = kernel32 = None
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = kernel32.CreateMutexW(None, False, name)
        except Exception:  # pragma: no cover - a missing mutex never stops a run
            handle = None
    try:
        yield
    finally:
        if handle:
            kernel32.CloseHandle(handle)


REMOVE_WHILE_SENDING = ("A payout is sending on this computer. Try again when it ends. "
                        "Nothing changed.")


def run_live_on_this_machine(name: str = RUN_MUTEX) -> bool:
    """True when a live run anywhere on this computer holds ``name`` (the app,
    another copy of it, ``kesa serve`` or ``kesa pay``): for a change that must
    wait for it, like removing the saved wallet. Windows only, like the mutex;
    elsewhere, or when Windows can't say, False (the caller's own checks still
    apply)."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenMutexW.restype = ctypes.c_void_p
        kernel32.OpenMutexW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        synchronize = 0x00100000
        handle = kernel32.OpenMutexW(synchronize, False, name)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        # It exists but this process may not open it: still a live run.
        return ctypes.get_last_error() == 5          # ERROR_ACCESS_DENIED
    except Exception:  # pragma: no cover - can't tell: the caller's checks stand
        return False
