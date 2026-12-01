"""G3: the desktop app entry point (kesa/desktop.py), with a FAKE pywebview.

No real window opens. Mock backends only: ZERO real sends, no real key, and
nothing here touches the user's app folder (APPDATA is pointed at tmp_path).
"""

from __future__ import annotations

import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from conftest import FakeBackend, stand_in_key

import kesa.desktop as desktop
from kesa import cli, runs
from kesa.config import app_config_path, cli_config_path
from kesa.models import Outcome, PayResult
from kesa.serve import handle_review
from kesa.models import PayoutRow
from kesa.runlock import results_lock
from kesa.serve import RunManager, build_server


# --------------------------------------------------------------------------- #
# A stand-in for the pywebview module.                                        #
# --------------------------------------------------------------------------- #
class _Event(list):
    def __iadd__(self, fn):
        self.append(fn)
        return self


class _Events:
    def __init__(self):
        self.closing = _Event()
        self.closed = _Event()


class FakeWindow:
    def __init__(self, title, url, **kw):
        self.title, self.url, self.kw = title, url, kw
        self.events = _Events()
        self.destroyed = threading.Event()
        self.answer = True
        self.asked = []

    def create_confirmation_dialog(self, title, message):
        self.asked.append((title, message))
        return self.answer

    def destroy(self):
        self.destroyed.set()

    def try_close(self) -> bool:
        """What the GUI does on the close button: every closing handler runs;
        any False cancels the close."""
        return all(fn() is not False for fn in self.events.closing)


class FakeWebview:
    """create_window + start; ``during`` runs inside start (the window is
    "open" until it returns)."""

    def __init__(self, during=None):
        self.settings = {"ALLOW_DOWNLOADS": False}
        self.windows = []
        self.start_kw = None
        self.during = during

    def create_window(self, title, url, **kw):
        w = FakeWindow(title, url, **kw)
        self.windows.append(w)
        return w

    def start(self, **kw):
        self.start_kw = kw
        if self.during:
            self.during(self.windows[0])


def _get(url):
    with urllib.request.urlopen(url, timeout=60) as r:
        return r.status, r.read().decode("utf-8", "replace")


def _post(url, data=b"x=1", headers=None):
    req = urllib.request.Request(url, data=data, method="POST", headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status
    except urllib.error.HTTPError as exc:
        return exc.code


@pytest.fixture
def appdata(tmp_path, monkeypatch):
    """The user's app folder, redirected into tmp_path."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    if sys.platform == "darwin":            # ~/Library/Application Support/Kesa
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(desktop, "_bring_forward", lambda *a, **k: False)
    return tmp_path


# --------------------------------------------------------------------------- #
# Start, show, stop.                                                          #
# --------------------------------------------------------------------------- #
def test_the_window_shows_the_local_app_and_closing_stops_the_server(appdata, monkeypatch):
    seen, servers = {}, []
    real_build = desktop.build_server
    monkeypatch.setattr(desktop, "build_server",
                        lambda *a, **k: servers.append(real_build(*a, **k)) or servers[-1])

    def during(window):
        seen["url"] = window.url
        seen["home"] = _get(window.url)
        base = window.url.split("?", 1)[0].rstrip("/")
        # The hardening is the same as kesa serve: a foreign Origin and a
        # missing session token are both refused.
        seen["foreign"] = _post(base + "/settings", headers={"Origin": "http://evil.example"})
        seen["no_token"] = _post(base + "/settings", headers={"Origin": base})
        seen["timeout"] = servers[0].RequestHandlerClass.timeout

    wv = FakeWebview(during)
    cfg = appdata / "cfg" / "kesa.toml"
    assert desktop.run_app(cfg, webview_module=wv, notify=pytest.fail) == 0

    w = wv.windows[0]
    assert w.title == "Kesa"
    # The window opens with this launch's secret (nothing else can open the app).
    secret = servers[0].RequestHandlerClass.launch_secret
    assert seen["url"].startswith("http://127.0.0.1:") and seen["url"].endswith(f"/?k={secret}")
    status, page = seen["home"]
    assert status == 200 and "Kesa" in page
    assert seen["foreign"] == 403 and seen["no_token"] == 403
    assert seen["timeout"] == desktop.REQUEST_TIMEOUT       # no idle connection holds exit
    assert wv.settings["ALLOW_DOWNLOADS"] is True          # Download CSV works
    assert w.kw["text_select"] is True                      # addresses can be copied
    assert wv.start_kw["private_mode"] is True              # nothing kept on disk
    if sys.platform == "win32":
        assert wv.start_kw["gui"] == "edgechromium"
    icon = wv.start_kw["icon"]
    # The .ico on Windows; a PNG elsewhere (GTK can't read the .ico's images).
    want = "kesa.ico" if sys.platform == "win32" else "kesa.png"
    assert icon and Path(icon).name == want and Path(icon).is_file()
    # Closed: the server is gone.
    with pytest.raises(urllib.error.URLError):
        _get(seen["url"])
    assert cfg.parent.is_dir()


def test_the_config_lives_in_the_user_folder_by_default(appdata):
    wv = FakeWebview()
    assert desktop.run_app(webview_module=wv, notify=pytest.fail) == 0
    expected = desktop.app_config_path()
    if sys.platform == "win32":
        assert expected == appdata / "Roaming" / "Kesa" / "kesa.toml"
    assert expected.parent.is_dir()
    assert (expected.parent / "kesa-app.lock").exists()     # the one-copy lock


def test_kesa_app_passes_its_options_and_kesa_serve_is_unchanged(monkeypatch, tmp_path):
    got = {}
    monkeypatch.setattr(desktop, "run_app",
                        lambda *a, **k: got.update(args=a, kw=k) or 0)
    rc = cli.main(["app", "--config", str(tmp_path / "x.toml"), "--port", "0"])
    assert rc == 0
    assert got["args"] == (str(tmp_path / "x.toml"), None, 0)
    # serve still defaults to kesa.toml in the current folder.
    args = cli.build_parser().parse_args(["serve"])
    assert args.config is None and args.port == 8808


# --------------------------------------------------------------------------- #
# One copy per config folder.                                                 #
# --------------------------------------------------------------------------- #
def test_a_second_launch_on_the_same_config_says_so_and_opens_nothing(appdata, monkeypatch):
    cfg = appdata / "kesa.toml"
    told = []
    wv = FakeWebview()
    with results_lock(cfg.parent / "kesa-app"):              # the first copy
        rc = desktop.run_app(cfg, webview_module=wv, notify=told.append)
    assert rc == 1 and told == [desktop.ALREADY_OPEN_TEXT]
    assert wv.windows == [] and wv.start_kw is None
    # A second launch that finds the open window just brings it forward.
    told.clear()
    monkeypatch.setattr(desktop, "_bring_forward", lambda *a, **k: True)
    with results_lock(cfg.parent / "kesa-app"):
        assert desktop.run_app(cfg, webview_module=wv, notify=told.append) == 1
    assert told == []


def test_another_config_folder_is_another_copy(appdata):
    with results_lock(appdata / "a" / "kesa-app"):
        assert desktop.run_app(appdata / "b" / "kesa.toml", webview_module=FakeWebview(),
                               notify=pytest.fail) == 0


def test_the_lock_is_released_on_every_exit(appdata, monkeypatch):
    cfg = appdata / "kesa.toml"
    told = []
    # No pywebview installed: a clear message, exit 2.
    monkeypatch.setattr(desktop, "_import_webview",
                        lambda: (_ for _ in ()).throw(ImportError("no webview")))
    assert desktop.run_app(cfg, notify=told.append) == 2
    assert told == [desktop.NO_WEBVIEW_TEXT]

    # The window fails to start: the error goes up (main shows it), and the
    # server and the lock are both released.
    class Broken(FakeWebview):
        def start(self, **kw):
            raise RuntimeError("WebView2 missing")
    with pytest.raises(RuntimeError):
        desktop.run_app(cfg, webview_module=Broken(), notify=told.append)

    # A port in use: its message, exit 2.
    other = build_server(port=0, config_path=appdata / "other" / "kesa.toml")
    try:
        told.clear()
        port = other.server_address[1]
        assert desktop.run_app(cfg, port=port, webview_module=FakeWebview(),
                               notify=told.append) == 2
        assert "already in use" in told[0]
    finally:
        other.server_close()

    with results_lock(cfg.parent / "kesa-app"):              # free again
        pass


def test_main_never_fails_silently(monkeypatch):
    shown = []
    monkeypatch.setattr(desktop, "_message_box", shown.append)
    monkeypatch.setattr(desktop, "run_app",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk gone")))
    assert desktop.main([]) == 1
    assert shown and "disk gone" in shown[0]


def test_a_windowed_exe_without_streams_gets_null_ones(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    desktop._quiet_frozen_streams()
    print("nowhere")                                         # must not raise
    sys.stderr.write("nowhere\n")


# --------------------------------------------------------------------------- #
# Closing the window never cuts off a run.                                    #
# --------------------------------------------------------------------------- #
class _Runs:
    """A run manager whose run ends when told; ``busy`` = its lock held
    without a run (a run just starting, or a held-row edit)."""

    def __init__(self, running=False, busy=False):
        self.running = running
        self.busy = busy
        self.shut_for_good = False

    def is_running(self):
        return self.running

    def shut(self):
        if self.running or self.busy:
            return False
        self.shut_for_good = True
        return True

    def unshut(self):
        self.shut_for_good = False


def _wait(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_no_run_the_window_closes():
    w = FakeWindow("Kesa", "u")
    runs_ = _Runs(False)
    guard = desktop.CloseGuard(w, runs_, poll=0.01)
    w.events.closing += guard.on_closing
    assert w.try_close() is True
    assert w.asked == [] and runs_.shut_for_good


def test_once_the_close_is_accepted_no_run_can_start(tmp_path):
    """A /send still in flight when the window closes (the key unlock takes a
    moment) is refused: its backend closed, nothing sent."""
    rm = RunManager(synchronous=True)
    w = FakeWindow("Kesa", "u")
    guard = desktop.CloseGuard(w, rm, poll=0.01)
    w.events.closing += guard.on_closing
    assert w.try_close() is True
    backend = FakeBackend()
    rows = [PayoutRow(address="a@blink.sv", amount_sats=21, memo="", row_id="x-1")]
    assert rm.start(rows, backend, tmp_path / "r.results.csv",
                    fee_buffer=0, input_name="t.csv") is False
    assert backend.closed and backend.pay_calls == []
    assert not (tmp_path / "r.results.csv").exists()


def test_a_busy_run_lock_delays_the_close_without_asking():
    w = FakeWindow("Kesa", "u")
    runs_ = _Runs(False, busy=True)
    guard = desktop.CloseGuard(w, runs_, poll=0.01)
    w.events.closing += guard.on_closing
    assert w.try_close() is False
    runs_.busy = False
    assert w.destroyed.wait(5)
    assert w.asked == [] and w.try_close() is True and runs_.shut_for_good


def test_a_run_started_while_closing_is_asked_about_again():
    w = FakeWindow("Kesa", "u")
    runs_ = _Runs(True)
    guard = desktop.CloseGuard(w, runs_, poll=0.01)
    w.events.closing += guard.on_closing
    assert w.try_close() is False
    assert _wait(lambda: guard.close_when_done)
    runs_.running = False
    assert w.destroyed.wait(5)
    w.destroyed.clear()
    runs_.running = True                 # another run began before the close landed
    assert w.try_close() is False        # cancelled again
    assert _wait(lambda: len(w.asked) == 2)


def test_during_a_run_the_close_is_cancelled_and_kesa_closes_when_it_ends():
    w = FakeWindow("Kesa", "u")
    runs = _Runs(True)
    guard = desktop.CloseGuard(w, runs, poll=0.01)
    w.events.closing += guard.on_closing
    assert w.try_close() is False                            # cancelled
    assert _wait(lambda: guard.close_when_done)
    assert w.asked == [(desktop.ASK_CLOSE_TITLE, desktop.ASK_CLOSE_TEXT)]
    assert w.try_close() is False                            # asked once only
    assert len(w.asked) == 1
    time.sleep(0.1)
    assert not w.destroyed.is_set()                          # still sending
    runs.running = False
    assert w.destroyed.wait(5)                               # then it closes
    assert w.try_close() is True


def test_during_a_run_no_keeps_the_window_open():
    w = FakeWindow("Kesa", "u")
    w.answer = False
    runs = _Runs(True)
    guard = desktop.CloseGuard(w, runs, poll=0.01)
    w.events.closing += guard.on_closing
    assert w.try_close() is False
    assert _wait(lambda: len(w.asked) == 1 and not guard._asking)
    runs.running = False
    time.sleep(0.1)
    assert not w.destroyed.is_set() and not guard.close_when_done
    assert w.try_close() is True                             # idle: closes


def test_a_dialog_that_fails_keeps_the_window_open():
    w = FakeWindow("Kesa", "u")

    def boom(*a):
        raise RuntimeError("no dialog")
    w.create_confirmation_dialog = boom
    guard = desktop.CloseGuard(w, _Runs(True), poll=0.01)
    assert guard.on_closing() is False
    assert _wait(lambda: not guard._asking)
    assert not guard.close_when_done and not w.destroyed.is_set()


class _SlowBackend(FakeBackend):
    def pay(self, *a, **k):
        time.sleep(0.15)
        return super().pay(*a, **k)


def test_stop_server_waits_for_the_run_even_if_closing_fails():
    runs_ = _Runs(True)

    class Httpd:
        def shutdown(self):
            pass

        def server_close(self):
            raise OSError("socket trouble")

    threading.Timer(0.2, lambda: setattr(runs_, "running", False)).start()
    t0 = time.time()
    with pytest.raises(OSError):
        desktop.stop_server(Httpd(), runs_, poll=0.01)
    assert time.time() - t0 >= 0.15 and not runs_.running


def test_stopping_the_server_waits_for_a_live_run(tmp_path):
    """The window is gone but a run is still sending (one started at the last
    moment): the server stops taking requests, and the process waits for the
    run to finish rather than killing its (daemon) thread mid-send."""
    rm = RunManager()
    httpd = build_server(port=0, config_path=tmp_path / "kesa.toml", run_manager=rm)
    httpd.daemon_threads = False
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    backend = _SlowBackend()
    rows = [PayoutRow(address=f"r{i}@blink.sv", amount_sats=10 + i, memo="", row_id=f"x-{i}")
            for i in range(4)]
    assert rm.start(rows, backend, tmp_path / "run.results.csv",
                    fee_buffer=0, input_name="t.csv")
    assert rm.is_running()
    desktop.stop_server(httpd, rm, poll=0.01)
    assert not rm.is_running() and rm.state == "done"
    assert len(backend.pay_calls) == 4                       # all sent, none cut off


def test_the_ico_is_shipped():
    ico = Path(desktop.__file__).parent / "static" / "kesa.ico"
    data = ico.read_bytes()
    assert data[:4] == b"\x00\x00\x01\x00"                   # an .ico file
    count = int.from_bytes(data[4:6], "little")
    sizes = {data[6 + 16 * i] or 256 for i in range(count)}
    assert {16, 32, 48, 256} <= sizes


def test_the_png_icon_is_shipped_for_linux():
    # GTK refused the .ico ("Compressed icons are not supported"), so the
    # window never opened on Linux Mint (iMac test, 30 Nov 2026).
    png = Path(desktop.__file__).parent / "static" / "kesa.png"
    data = png.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert int.from_bytes(data[16:20], "big") == int.from_bytes(data[20:24], "big") == 256


def test_linux_without_gtk_or_qt_gets_a_message_not_a_traceback(appdata, monkeypatch):
    cfg = appdata / "kesa.toml"
    told = []
    monkeypatch.setattr(desktop, "_is_linux", lambda: True)

    # Neither binding installed (a plain pip install): told before anything starts.
    monkeypatch.setattr(desktop, "use_per_monitor_dpi", lambda: None)
    monkeypatch.setattr(desktop, "_import_webview", lambda: FakeWebview())
    monkeypatch.setattr(desktop.importlib_util, "find_spec", lambda name: None)
    assert desktop.run_app(cfg, notify=told.append) == 2
    assert told == [desktop.NO_GUI_TEXT]
    assert "gir1.2-webkit2-4.1" in desktop.NO_GUI_TEXT and "kesa serve" in desktop.NO_GUI_TEXT

    # The bindings are there but a library isn't: pywebview's own error, same
    # message, and the server and the lock are released.
    class WebViewException(Exception):
        pass

    class NoGui(FakeWebview):
        class errors:
            pass

        def start(self, **kw):
            raise WebViewException("You must have either QT or GTK")
    NoGui.errors.WebViewException = WebViewException
    told.clear()
    assert desktop.run_app(cfg, webview_module=NoGui(), notify=told.append) == 2
    assert told == [desktop.NO_GUI_TEXT]
    with results_lock(cfg.parent / "kesa-app"):
        pass


def test_the_gui_checks_are_linux_only(monkeypatch):
    monkeypatch.setattr(desktop, "_is_linux", lambda: False)
    monkeypatch.setattr(desktop.importlib_util, "find_spec", lambda name: None)
    assert desktop._linux_gui_missing() is False
    monkeypatch.setattr(desktop, "_is_linux", lambda: True)
    assert desktop._linux_gui_missing() is True
    monkeypatch.setattr(desktop.importlib_util, "find_spec",
                        lambda name: object() if name == "gi" else None)
    assert desktop._linux_gui_missing() is False


# --------------------------------------------------------------------------- #
# The command line shares the app's config (and so its runs/).                #
# --------------------------------------------------------------------------- #
def _app_config(appdata):
    cfg = app_config_path()
    assert str(cfg).startswith(str(appdata))                 # never the real folder
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('wallet_id = "w1"\n', encoding="utf-8")
    return cfg


def test_which_config_a_command_uses(appdata, monkeypatch):
    work = appdata / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    assert cli_config_path(None) is None                     # no app config yet: as before
    cfg = _app_config(appdata)
    assert cli_config_path(None) == str(cfg)                 # the app's
    assert cli_config_path("x.toml") == "x.toml"             # --config wins
    (work / "kesa.toml").write_text("", encoding="utf-8")
    assert cli_config_path(None) is None                     # a kesa.toml here wins


@pytest.mark.parametrize("argv,command", [
    (["pay", "p.csv"], "cmd_pay"),
    (["key", "set"], "cmd_key_set"),
    (["key", "rotate"], "cmd_key_rotate"),
    (["key", "remove"], "cmd_key_remove"),
    (["resolve", "r.csv", "1", "sent"], "cmd_resolve"),
    (["serve"], "cmd_serve"),
])
def test_every_command_finds_the_apps_config(appdata, monkeypatch, capsys, argv, command):
    work = appdata / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    cfg = _app_config(appdata)
    got = []
    monkeypatch.setattr(cli, command, lambda args: got.append(args.config) or 0)
    assert cli.main(argv) == 0
    assert got == [str(cfg)]
    assert f"Using the app's config: {cfg}" in capsys.readouterr().out  # never silent
    # With a kesa.toml here, unchanged: the command's own default (None).
    (work / "kesa.toml").write_text("", encoding="utf-8")
    got.clear()
    assert cli.main(argv) == 0 and got == [None]


def test_kesa_pay_without_config_shares_the_apps_runs(appdata, monkeypatch):
    """No --config and no kesa.toml here: kesa pay pays into the app's runs/,
    so running it twice (or the app's Review) never pays anyone twice."""
    work = appdata / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    cfg = _app_config(appdata)
    payout = work / "p.csv"
    payout.write_text("address,amount_sats,memo,id\n"
                      "a@blink.sv,21,one,p-20261126-1200-abcd-1\n"
                      "b@blink.sv,22,two,p-20261126-1200-abcd-2\n", encoding="utf-8")
    pays = []

    class Counting(FakeBackend):
        def pay(self, address, *a, **k):
            pays.append(address)
            return super().pay(address, *a, **k)

    stand_in_key(monkeypatch, cfg.parent)
    for _ in range(2):
        monkeypatch.setattr(cli, "build_backend", lambda config: Counting())
        assert cli.main(["pay", str(payout), "--confirm", "--no-resolve",
                         "--fee-buffer", "0"]) == 0
    assert sorted(pays) == ["a@blink.sv", "b@blink.sv"]      # once each
    assert list(runs.runs_dir(cfg).glob("*.results.csv"))     # in the app's runs/
    assert not (work / "runs").exists()
    # And the app sees them as paid.
    _, page = handle_review({"payout_csv": [payout.read_text(encoding="utf-8")]},
                            cfg, cfg.parent / "kesa.key.enc", {})
    assert "Already paid" in page


def test_a_folder_with_its_own_runs_or_key_must_say_which(appdata, monkeypatch, capsys):
    """Switching silently to the app's runs/ would lose this folder's runs (a
    resume here would pay its rows again): refused, before any command runs."""
    cfg = _app_config(appdata)
    for own in ("runs", "kesa.key.enc"):
        work = appdata / f"work-{own}"
        work.mkdir()
        (work / own).mkdir() if own == "runs" else (work / own).write_text("x")
        monkeypatch.chdir(work)
        monkeypatch.setattr(cli, "cmd_pay", lambda args: pytest.fail("must not run"))
        assert cli.main(["pay", "p.csv"]) == 2
        err = capsys.readouterr().err
        assert own in err and str(cfg) in err and "--config" in err
        # Either answer works: a kesa.toml here, or --config.
        got = []
        monkeypatch.setattr(cli, "cmd_pay", lambda args: got.append(args.config) or 0)
        assert cli.main(["pay", "p.csv", "--config", str(cfg)]) == 0
        (work / "kesa.toml").write_text("", encoding="utf-8")
        assert cli.main(["pay", "p.csv"]) == 0
        assert got == [str(cfg), None]


def test_key_set_asks_before_replacing_the_apps_key(appdata, monkeypatch, capsys):
    work = appdata / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    cfg = _app_config(appdata)
    key = cfg.parent / "kesa.key.enc"
    key.write_text("the app's key", encoding="utf-8")
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    monkeypatch.setattr(cli.getpass, "getpass",
                        lambda prompt="": pytest.fail("no key prompt after a no"))
    assert cli.main(["key", "set"]) == 2
    assert key.read_text(encoding="utf-8") == "the app's key"
    assert "Nothing changed" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform != "win32", reason="a Windows named mutex")
def test_a_live_run_holds_the_mutex_the_installer_checks(tmp_path):
    import ctypes
    from kesa.runlock import RUN_MUTEX, windows_mutex
    k32 = ctypes.WinDLL("kernel32")
    k32.OpenMutexW.restype = ctypes.c_void_p
    k32.OpenMutexW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]

    def exists():
        h = k32.OpenMutexW(0x00100000, False, RUN_MUTEX)       # SYNCHRONIZE
        if h:
            k32.CloseHandle(h)
        return bool(h)

    assert not exists()
    with windows_mutex(RUN_MUTEX):
        assert exists()
    assert not exists()
    # The app's run holds it while it sends.
    seen = []

    class Watching(FakeBackend):
        def pay(self, *a, **k):
            seen.append(exists())
            return super().pay(*a, **k)

    rm = RunManager(synchronous=True)
    rows = [PayoutRow(address="a@blink.sv", amount_sats=21, memo="", row_id="x-1")]
    assert rm.start(rows, Watching(), tmp_path / "r.results.csv",
                    fee_buffer=0, input_name="t.csv")
    assert seen == [True] and not exists()


def test_a_cancelled_shutdown_gives_the_run_lock_back(tmp_path):
    """Windows asked the window to close (shutdown / log-off), the guard took
    the run lock, then the shutdown was cancelled: the window is still there,
    so Send must work again."""
    rm = RunManager(synchronous=True)
    w = FakeWindow("Kesa", "u")
    guard = desktop.CloseGuard(w, rm, poll=0.01, reopen_after=0.1)
    w.events.closing += guard.on_closing
    w.events.closed += guard.on_closed
    assert w.try_close() is True
    assert _wait(lambda: not guard._shut)
    rows = [PayoutRow(address="a@blink.sv", amount_sats=21, memo="", row_id="x-1")]
    backend = FakeBackend()
    assert rm.start(rows, backend, tmp_path / "r.results.csv", fee_buffer=0, input_name="t.csv")
    assert len(backend.pay_calls) == 1
    # A close that really happens keeps the lock (closed fires).
    w2 = FakeWindow("Kesa", "u")
    rm2 = RunManager(synchronous=True)
    g2 = desktop.CloseGuard(w2, rm2, poll=0.01, reopen_after=0.1)
    assert g2.on_closing() is True
    g2.on_closed()
    time.sleep(0.3)
    assert g2._shut and rm2.shut() is False


def test_key_set_without_a_terminal_changes_nothing(appdata, monkeypatch):
    work = appdata / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    cfg = _app_config(appdata)
    key = cfg.parent / "kesa.key.enc"
    key.write_text("the app's key", encoding="utf-8")

    def no_stdin(prompt):
        raise EOFError
    monkeypatch.setattr("builtins.input", no_stdin)
    assert cli.main(["key", "set"]) == 2
    assert key.read_text(encoding="utf-8") == "the app's key"


@pytest.mark.parametrize("sub, command", [("rotate", "cmd_key_rotate"),
                                          ("remove", "cmd_key_remove")])
def test_key_file_given_needs_no_config_choice(appdata, monkeypatch, sub, command):
    _app_config(appdata)
    work = appdata / "work"
    (work / "runs").mkdir(parents=True)
    monkeypatch.chdir(work)
    got = []
    monkeypatch.setattr(cli, command, lambda args: got.append(args.config) or 0)
    assert cli.main(["key", sub, "--key-file", str(work / "k.enc")]) == 0
    assert got == [None]


def test_key_set_with_a_key_file_still_picks_the_config(appdata, monkeypatch):
    # key set writes the wallet ID into a config: making a kesa.toml here would
    # split this folder's runs from the app's, so the usual choice applies.
    cfg = _app_config(appdata)
    work = appdata / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    got = []
    monkeypatch.setattr(cli, "cmd_key_set", lambda args: got.append(args.config) or 0)
    assert cli.main(["key", "set", "--key-file", str(work / "k.enc")]) == 0
    assert got == [str(cfg)]
    (work / "runs").mkdir()
    assert cli.main(["key", "set", "--key-file", str(work / "k.enc")]) == 2   # say which
