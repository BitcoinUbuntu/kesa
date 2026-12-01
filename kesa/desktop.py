"""Kesa as a desktop app: the local app in its own window.

    kesa app                    # or the installed KesaApp.exe, or python -m kesa.desktop
    kesa app --config PATH      # another config (and its runs/, drafts/, key file)

The same loopback server as ``kesa serve`` (``serve.build_server``: the session
token, Host/Origin checks and strict CSP all unchanged) runs on a free port in a
background thread, and a pywebview window (WebView2 on Windows) shows it. A
native window, not a browser tab, so no browser extension can read the API key
or the password as they are typed.

Rules this module keeps:
  * Closing the window never stops a live run. While a payout is sending, the
    close is cancelled and the user is asked whether Kesa should close by itself
    when the run has finished. After the window has gone, the process still
    waits for any run (one started at the last moment) to end before it exits.
  * One copy per config folder: a second launch brings the open window forward
    (or says Kesa is already open) and exits. Two copies on one config would be
    two run managers on the same runs/ (the results-file lock still keeps them
    from paying the same payout twice, but one copy is the clear rule).
  * Nothing here sends, reads the key or logs a secret: it only starts the server,
    shows the window and stops the server.

The config lives in a per-user folder (``%APPDATA%\\Kesa\\kesa.toml`` on
Windows) unless ``--config`` is given; ``kesa serve`` and ``kesa pay`` are
unchanged when there is a ``kesa.toml`` in the current folder; without one
they use this config too (``config.cli_config_path``), so the app and the CLI
share each payout's results file and its double-pay checks.
"""

from __future__ import annotations

import argparse
import importlib.util as importlib_util
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional

from . import __stage__, __version__
from .config import APP_NAME, app_config_path, app_folder  # noqa: F401
from .runlock import RunLocked, results_lock
from .serve import HOST, PortInUse, RunManager, app_url, build_server

WINDOW_TITLE = "Kesa"

# The page background (--bg in the app's CSS), so the window doesn't flash
# white before the first page paints.
_BACKGROUND = "#0D1420"

# Port 0: the OS picks a free port, so the app never collides with a running
# `kesa serve` (8808) or anything else. Nothing in the window depends on the
# port: pages, forms and fetches are same-origin, and WebView2 runs in private
# mode, so no cookies or storage are kept between launches.
DEFAULT_APP_PORT = 0

# Seconds a connection may sit idle before its request thread gives up (the
# window's own requests are answered at once; a slow outbound balance check is
# not a socket read from the client, so it is not cut short).
REQUEST_TIMEOUT = 60

# Seconds the closing app waits for open connections before it closes those
# only waiting for a request (never one being handled, never during a run).
CLOSE_GRACE = 3.0

# Minimal copy, as everywhere in the app.
ASK_CLOSE_TITLE = "A payout is sending"
ASK_CLOSE_TEXT = "Close Kesa when it has finished?"
ALREADY_OPEN_TEXT = "Kesa is already open."
NO_WEBVIEW_TEXT = ("The desktop window needs pywebview: pip install \"kesa[app]\". "
                   "Or use kesa serve and open it in a browser.")
# Linux: pywebview draws the window with GTK (or Qt), which pip can't install.
NO_GUI_TEXT = ("The desktop window needs GTK. On Ubuntu or Mint: sudo apt install "
               "python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-webkit2-4.1, then make "
               "the venv with --system-site-packages. Or use kesa serve and open it in a "
               "browser.")

_log = logging.getLogger("kesa.desktop")


# --------------------------------------------------------------------------- #
# Messages outside the window (before it opens, or a second launch).          #
# --------------------------------------------------------------------------- #
def _message_box(text: str) -> None:
    """Show ``text`` in a native message box on Windows (a windowed .exe has no
    console), else print it to stderr."""
    if os.name == "nt":
        try:
            import ctypes
            # MB_OK | MB_ICONINFORMATION | MB_SETFOREGROUND
            ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, 0x0 | 0x40 | 0x10000)
            return
        except Exception:  # pragma: no cover - no user32 (never on Windows)
            pass
    print(f"{APP_NAME}: {text}", file=sys.stderr)


def _find_kesa_window(title: str = WINDOW_TITLE) -> int:
    """The open Kesa window's handle, or 0. Matched by title AND by window
    class (a WinForms window, as pywebview makes): an Explorer window open on
    the app's folder (%APPDATA%, then Kesa) is titled "Kesa" too."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, buf, 256)
        if buf.value == title:
            user32.GetClassNameW(hwnd, buf, 256)
            if buf.value.startswith("WindowsForms10."):
                found.append(hwnd)
                return False
        return True

    user32.EnumWindows(each, 0)
    return found[0] if found else 0


def _bring_forward(title: str = WINDOW_TITLE) -> bool:
    """Bring an open Kesa window to the front. True if one was found."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        hwnd = _find_kesa_window(title)
        if not hwnd:
            return False
        ctypes.windll.user32.ShowWindow(hwnd, 9)          # SW_RESTORE (if minimised)
        ctypes.windll.user32.SetForegroundWindow(hwnd)
        return True
    except Exception:  # pragma: no cover
        return False


def _ask_on_top(title: str, text: str) -> bool:
    """OK / Cancel in a native box kept on top (pywebview's own dialog, asked
    from a worker thread, has no owner and can open behind the window)."""
    import ctypes
    # MB_OKCANCEL | MB_ICONQUESTION | MB_SETFOREGROUND | MB_TOPMOST; IDOK = 1
    return ctypes.windll.user32.MessageBoxW(None, text, title,
                                            0x1 | 0x20 | 0x10000 | 0x40000) == 1


# --------------------------------------------------------------------------- #
# Closing the window.                                                         #
# --------------------------------------------------------------------------- #
class CloseGuard:
    """Decides whether the window may close, so a live run is never cut off.

    ``on_closing`` is pywebview's ``closing`` handler: it runs on the GUI
    thread, and returning False cancels the close. With no run in flight it
    allows the close. During a run it cancels the close and, on another thread
    (a dialog from the GUI thread itself would block it), asks whether to close
    when the run has finished; on yes a watcher closes the window once the run
    manager is no longer running.

    A close is accepted only once the run lock is taken for good
    (``RunManager.shut``): a /send still in flight then can't start a run
    after the window has gone (it is refused, nothing sent). While the lock is
    briefly held without a run (a run just starting, or a held-row edit), the
    close waits for it instead of asking. If the window is still there a while
    after a close was accepted (Windows asked it to close for a shutdown or
    log-off that was then cancelled), the lock is given back.
    """

    def __init__(self, window, run_manager: RunManager, *, poll: float = 0.5,
                 ask: Optional[Callable[[str, str], bool]] = None,
                 reopen_after: float = 10.0):
        self.window = window
        self.run_manager = run_manager
        self.poll = poll
        self.ask = ask
        self._lock = threading.Lock()
        self._asking = False
        self._shut = False
        self._closed = threading.Event()
        self.reopen_after = reopen_after
        self.close_when_done = False

    def on_closed(self) -> None:
        """pywebview's ``closed`` handler: the window has really gone."""
        self._closed.set()

    def _reopen_if_still_open(self) -> None:
        if self._closed.wait(self.reopen_after):
            return
        with self._lock:
            if self._shut and not self._closed.is_set():
                self._shut = False
                self.run_manager.unshut()

    def on_closing(self) -> bool:
        if self._shut:
            return True
        running = self.run_manager.is_running()
        if not running and self.run_manager.shut():
            self._shut = True               # no run can start from now on
            threading.Thread(target=self._reopen_if_still_open, name="kesa-close-check",
                             daemon=True).start()
            return True
        with self._lock:
            if self._asking or self.close_when_done:
                return False
            if not running:                 # the lock is busy for a moment
                self.close_when_done = True
                threading.Thread(target=self._close_after_run, name="kesa-close-wait",
                                 daemon=True).start()
                return False
            self._asking = True
        threading.Thread(target=self._ask, name="kesa-close-ask", daemon=True).start()
        return False

    def _ask(self) -> None:
        ask = self.ask or self.window.create_confirmation_dialog
        try:
            yes = bool(ask(ASK_CLOSE_TITLE, ASK_CLOSE_TEXT))
        except Exception:
            yes = False
        with self._lock:
            self._asking = False
            if not yes or self.close_when_done:
                return
            self.close_when_done = True
        self._close_after_run()

    def _close_after_run(self) -> None:
        time.sleep(self.poll)                # a run that was just starting is "running" now
        while self.run_manager.is_running():
            time.sleep(self.poll)
        # The closing handler runs again on this destroy: it allows it now (no
        # run), or, if a new run began in the meantime, asks again.
        with self._lock:
            self.close_when_done = False
        try:
            self.window.destroy()
        except Exception:
            pass


def stop_server(httpd, run_manager: RunManager, *, poll: float = 0.5,
                grace: float = CLOSE_GRACE) -> None:
    """Stop the server without cutting off a run.

    ``shutdown`` stops new connections. Requests already being handled finish
    (``server_close`` waits for them: the server was told to track them), so a
    /send that was in flight has either started its run or refused by now. A
    connection only waiting for a request (an idle one, or a local program
    dripping its headers in) is closed after ``grace`` seconds, unless a run is
    in flight. Then wait for a live run to end: its thread is a daemon and
    would die with the process."""
    try:
        try:
            httpd.shutdown()
            drop = getattr(httpd, "drop_waiting", None)
            if drop is not None:
                drop(grace, lambda: not run_manager.is_running())
        finally:
            httpd.server_close()
    finally:
        while run_manager.is_running():
            time.sleep(poll)


# --------------------------------------------------------------------------- #
# The app.                                                                    #
# --------------------------------------------------------------------------- #
# DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
_PER_MONITOR_V2 = -4


def use_per_monitor_dpi(user32=None) -> bool:
    """Tell Windows the window handles every monitor's scaling itself.

    pywebview calls SetProcessDPIAware (one scale: the main screen's), so on a
    second monitor with other scaling Windows stretches a bitmap of the window
    and the text goes soft. Per-monitor-v2 awareness, set first, wins (the
    later call is then refused, harmlessly); WebView2 re-renders sharply at
    each monitor's scale. Best effort: False when Windows doesn't offer it."""
    if os.name != "nt" and user32 is None:
        return False
    try:
        if user32 is None:
            import ctypes
            user32 = ctypes.windll.user32
            ctx = ctypes.c_void_p(_PER_MONITOR_V2)
        else:
            ctx = _PER_MONITOR_V2
        return bool(user32.SetProcessDpiAwarenessContext(ctx))
    except Exception:
        return False


def _import_webview():
    import webview  # pywebview; optional dependency: pip install "kesa[app]"
    return webview


def _icon_path() -> Optional[str]:
    """The window icon, when shipped beside the package: the .ico on Windows, a
    PNG elsewhere (GTK can't read the compressed images inside an .ico; macOS
    ignores it)."""
    name = "kesa.ico" if os.name == "nt" else "kesa.png"
    p = Path(__file__).parent / "static" / name
    return str(p) if p.is_file() else None


def _is_linux() -> bool:
    return sys.platform.startswith("linux")


def _linux_gui_missing() -> bool:
    """True on Linux when neither GTK's nor Qt's Python bindings can be found,
    so pywebview would only print tracebacks and fail."""
    if not _is_linux():
        return False
    return not any(importlib_util.find_spec(m) for m in ("gi", "qtpy"))


def run_app(config_path: Optional[str | Path] = None,
            key_file: Optional[str | Path] = None,
            port: int = DEFAULT_APP_PORT,
            *, webview_module=None,
            notify: Callable[[str], None] = _message_box,
            debug: bool = False) -> int:
    """Start the server, show the window, block until it closes. Exit code."""
    config_path = Path(config_path) if config_path else app_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)

    # One copy per config folder. The OS lock is dropped when the process ends,
    # crashed or not (runlock.py), so a stale lock file never blocks a launch.
    instance_lock = results_lock(config_path.parent / "kesa-app")
    try:
        instance_lock.__enter__()
    except RunLocked:
        if not _bring_forward():
            notify(ALREADY_OPEN_TEXT)
        return 1
    try:
        if webview_module is None:
            use_per_monitor_dpi()        # before pywebview sets its own
        try:
            webview = webview_module or _import_webview()
        except ImportError:
            notify(NO_WEBVIEW_TEXT)
            return 2
        if webview_module is None and _linux_gui_missing():
            notify(NO_GUI_TEXT)
            return 2
        # Linux: pywebview's own "no GTK or Qt" error (bindings found, a library
        # not). Elsewhere it's left to surface as before.
        no_gui = (getattr(getattr(webview, "errors", None), "WebViewException", ())
                  if _is_linux() else ())

        run_manager = RunManager()
        try:
            httpd = build_server(None, port, config_path, key_file, run_manager=run_manager)
        except PortInUse as exc:
            notify(str(exc))
            return 2
        # Track request threads, so stop_server's server_close waits for them,
        # and time out an idle connection, so none can hold the exit forever.
        httpd.daemon_threads = False
        httpd.RequestHandlerClass.timeout = REQUEST_TIMEOUT
        bound = httpd.server_address[1]
        server_thread = threading.Thread(target=httpd.serve_forever,
                                         name="kesa-server", daemon=True)
        server_thread.start()
        try:
            # Downloads (Download CSV, the results CSV) go through a Save As
            # dialog; pywebview cancels them otherwise.
            webview.settings["ALLOW_DOWNLOADS"] = True
            window = webview.create_window(
                WINDOW_TITLE, app_url(httpd),
                width=1200, height=860, min_size=(420, 560),
                background_color=_BACKGROUND, text_select=True, zoomable=True)
            guard = CloseGuard(window, run_manager,
                               ask=_ask_on_top if os.name == "nt" else None)
            window.events.closing += guard.on_closing
            window.events.closed += guard.on_closed
            # private_mode: no cookies / web storage kept on disk between
            # launches (the app needs none: the session token is in each page).
            try:
                webview.start(gui="edgechromium" if os.name == "nt" else None,
                              private_mode=True, icon=_icon_path(), debug=debug)
            except no_gui:
                notify(NO_GUI_TEXT)
                return 2
        finally:
            stop_server(httpd, run_manager)
        return 0
    finally:
        instance_lock.__exit__(None, None, None)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="kesa app",
        description=f"Kesa ({__stage__} v{__version__}) in its own window.")
    add_app_arguments(p)
    return p


def add_app_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", metavar="PATH",
                   help=f"config file (default: {app_config_path()})")
    p.add_argument("--key-file", metavar="PATH",
                   help="encrypted key file "
                        "(default: KESA_KEY_FILE, else key_file in the config, else kesa.key.enc beside it)")
    p.add_argument("--port", type=int, default=DEFAULT_APP_PORT,
                   help="port on 127.0.0.1 (default: a free one)")
    p.add_argument("--debug", action="store_true",
                   help="allow the window's developer tools")


def _quiet_frozen_streams() -> None:
    """A windowed .exe has no console: sys.stdout / sys.stderr are None, and a
    stray write to one would raise. Point them at the null device."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))


def main(argv: Optional[List[str]] = None) -> int:
    _quiet_frozen_streams()
    args = build_parser().parse_args(argv)
    try:
        return run_app(args.config, args.key_file, args.port, debug=args.debug)
    except Exception as exc:  # never a silent failure in a windowed app
        _message_box(f"Kesa could not start: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
