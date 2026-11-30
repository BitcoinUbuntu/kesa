"""A live run keeps the computer awake (never the screen) until it ends.

The OS calls are faked: ``_win_set_state`` records its flags and thread, and
``_spawn`` (the macOS / Linux helper) records its command line.
"""

from __future__ import annotations

import sys
import threading
import time

import pytest
from conftest import FakeBackend, stand_in_key
from test_provider_breaker import Provider, _payout

import kesa.cli as cli
from kesa import keepawake
from kesa import runs as runs_mod
from kesa import serve
from kesa.keepawake import ES_CONTINUOUS, ES_SYSTEM_REQUIRED, keep_awake

_REAL_WIN_SET_STATE = keepawake._win_set_state   # before the suite's fake
_REAL_SPAWN = keepawake._spawn
HOLD = ES_CONTINUOUS | ES_SYSTEM_REQUIRED
CLEAR = ES_CONTINUOUS
ES_DISPLAY_REQUIRED = 0x00000002


class WinCalls(list):
    """Each SetThreadExecutionState call: (flags, thread)."""

    def held(self, thread=None):
        """Is the request on now (for ``thread``, default: any)?"""
        state = {}
        for flags, t in self:
            state[t] = flags == HOLD
        return state.get(thread, False) if thread else any(state.values())


@pytest.fixture
def win(monkeypatch):
    calls = WinCalls()
    monkeypatch.setattr(keepawake, "_platform", lambda: "win32")
    monkeypatch.setattr(keepawake, "_win_set_state",
                        lambda flags: calls.append((flags, threading.get_ident())) or 1)
    return calls


# --------------------------------------------------------------------------- #
# The context manager                                                         #
# --------------------------------------------------------------------------- #
def test_windows_holds_sleep_off_for_the_block_and_clears_it_after(win):
    with keep_awake():
        assert win == [(HOLD, threading.get_ident())]
    assert win == [(HOLD, threading.get_ident()), (CLEAR, threading.get_ident())]


def test_it_never_asks_to_keep_the_screen_on(win):
    with keep_awake():
        pass
    assert not any(flags & ES_DISPLAY_REQUIRED for flags, _ in win)


def test_released_when_the_block_raises_and_the_error_passes_through(win):
    with pytest.raises(ValueError):
        with keep_awake():
            raise ValueError("the run's own error")
    assert [f for f, _ in win] == [HOLD, CLEAR]


def test_nested_blocks_hold_once_and_clear_only_at_the_outermost(win):
    with keep_awake():
        with keep_awake():
            pass
        assert win.held()                        # the inner exit didn't clear it
    assert [f for f, _ in win] == [HOLD, CLEAR]


def test_two_threads_each_hold_and_clear_their_own(win):
    inside, done = threading.Event(), threading.Event()

    def other():
        with keep_awake():
            inside.set()
            done.wait(5)
    t = threading.Thread(target=other)
    with keep_awake():
        t.start()
        assert inside.wait(5)
    # This thread's block ended; the other thread's request is still on.
    assert not win.held(threading.get_ident()) and win.held(t.ident)
    done.set()
    t.join(5)
    assert not win.held()
    assert sorted(f for f, _ in win) == sorted([HOLD, HOLD, CLEAR, CLEAR])


def test_never_raises_when_the_os_call_fails(monkeypatch):
    monkeypatch.setattr(keepawake, "_platform", lambda: "win32")

    def broken(_flags):
        raise OSError("no kernel32")
    monkeypatch.setattr(keepawake, "_win_set_state", broken)
    with keep_awake():
        pass
    assert getattr(keepawake._local, "depth", 0) == 0     # still balanced


def test_a_failed_request_still_lets_the_next_run_ask_again(win, monkeypatch):
    def flaky(flags):
        win.append((flags, threading.get_ident()))
        if len(win) == 1:
            raise OSError("the first request fails")
        return 1
    monkeypatch.setattr(keepawake, "_win_set_state", flaky)
    with keep_awake():
        pass
    with keep_awake():
        pass
    assert [f for f, _ in win] == [HOLD, CLEAR, HOLD, CLEAR]


def test_never_raises_when_the_platform_check_fails(monkeypatch):
    def broken():
        raise RuntimeError("odd platform")
    monkeypatch.setattr(keepawake, "_platform", broken)
    with keep_awake():
        pass


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_never_raises_when_the_helper_cant_start(monkeypatch, platform):
    monkeypatch.setattr(keepawake, "_platform", lambda: platform)
    monkeypatch.setattr(keepawake, "_helper_argv", lambda _p, _pid: ["x"])

    def broken(_argv):
        raise OSError("not found")
    monkeypatch.setattr(keepawake, "_spawn", broken)
    with keep_awake():
        pass


class FakeProc:
    def __init__(self, argv):
        self.argv, self.pid, self.ended = argv, 4242, False

    def poll(self):
        return 0 if self.ended else None

    def terminate(self):
        self.ended = True

    def kill(self):
        self.ended = True

    def wait(self, timeout=None):
        return 0


@pytest.fixture
def helper(monkeypatch):
    procs = []

    def spawn(argv):
        procs.append(FakeProc(argv))
        return procs[-1]
    monkeypatch.setattr(keepawake, "_spawn", spawn)
    monkeypatch.setattr(keepawake.os, "killpg",
                        lambda pid, sig: [p.terminate() for p in procs if p.pid == pid],
                        raising=False)
    return procs


def test_macos_runs_caffeinate_for_idle_sleep_only_and_stops_it_after(monkeypatch, helper):
    monkeypatch.setattr(keepawake, "_platform", lambda: "darwin")
    monkeypatch.setattr(keepawake.shutil, "which", lambda name: f"/usr/bin/{name}")
    with keep_awake():
        assert len(helper) == 1 and not helper[0].ended
        argv = helper[0].argv
    assert argv[:3] == ["caffeinate", "-i", "-w"] and argv[3] == str(keepawake.os.getpid())
    assert "-d" not in argv                        # the screen may still turn off
    assert helper[0].ended


def test_linux_uses_systemd_inhibit_for_sleep_and_stops_it_after(monkeypatch, helper):
    monkeypatch.setattr(keepawake, "_platform", lambda: "linux")
    monkeypatch.setattr(keepawake.shutil, "which", lambda name: f"/usr/bin/{name}")
    with keep_awake():
        argv = helper[0].argv
    assert argv[0] == "systemd-inhibit" and "--what=sleep" in argv and "--mode=block" in argv
    assert f"--pid={keepawake.os.getpid()}" in argv  # quits by itself if Kesa does
    assert helper[0].ended


@pytest.mark.parametrize("platform", ["darwin", "linux", "freebsd14"])
def test_no_helper_on_the_path_means_nothing_is_started(monkeypatch, helper, platform):
    monkeypatch.setattr(keepawake, "_platform", lambda: platform)
    monkeypatch.setattr(keepawake.shutil, "which", lambda name: None)
    with keep_awake():
        pass
    assert helper == []


def test_a_helper_that_already_quit_is_left_alone():
    proc = FakeProc([])
    proc.ended = True
    keepawake._end(proc)                         # no signal, no error


def test_a_release_on_a_thread_that_never_asked_changes_nothing(win):
    keepawake._release(("win", None))
    assert win == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_the_real_helper_spawn_is_ended_with_its_children(monkeypatch):
    # The real _spawn / killpg path, with a harmless stand-in for the helper:
    # a shell whose child sleeps. Both are gone after the block.
    monkeypatch.setattr(keepawake, "_platform", lambda: "linux")
    monkeypatch.setattr(keepawake, "_helper_argv",
                        lambda _p, _pid: ["sh", "-c", "sleep 60 & wait"])
    seen = []

    def spawn(argv):
        seen.append(_REAL_SPAWN(argv))
        return seen[-1]
    monkeypatch.setattr(keepawake, "_spawn", spawn)
    with keep_awake():
        assert seen[0].poll() is None
    assert seen[0].poll() is not None
    deadline = time.monotonic() + 5                  # the orphaned child: reaped soon
    while time.monotonic() < deadline:
        try:
            keepawake.os.killpg(seen[0].pid, 0)
        except ProcessLookupError:
            return                                   # the whole group has gone
        time.sleep(0.05)
    pytest.fail("the helper's child outlived the block")


@pytest.mark.skipif(sys.platform != "win32", reason="the real Windows call")
def test_the_real_windows_call_is_accepted():
    try:
        assert _REAL_WIN_SET_STATE(HOLD) != 0
    finally:
        assert _REAL_WIN_SET_STATE(CLEAR) != 0


# --------------------------------------------------------------------------- #
# The app's runs                                                              #
# --------------------------------------------------------------------------- #
ADDRS = [f"u{i}@x.com" for i in range(3)]


class Watching(Provider):
    """Notes, at each payment, whether the sending thread holds sleep off."""

    def __init__(self, win, **kw):
        super().__init__(**kw)
        self.win = win
        self.held_at_pay = []

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        self.held_at_pay.append(self.win.held(threading.get_ident()))
        return super().pay_prepared(prepared, address, amount_sats, known_tx_ids)


def _app_run(tmp_path, mgr, be, **kw):
    rows = _payout(tmp_path, ADDRS)
    out = runs_mod.results_path_for_payout(tmp_path / "kesa.toml",
                                           serve.payout_rows_to_csv(rows))
    out.parent.mkdir(parents=True, exist_ok=True)
    assert mgr.start(rows, be, out, fee_buffer=0, input_name="x", **kw)


def test_an_app_run_holds_sleep_off_while_it_sends_then_lets_go(tmp_path, win):
    mgr = serve.RunManager(synchronous=True)
    be = Watching(win)
    _app_run(tmp_path, mgr, be)
    assert mgr.state == "done" and be.held_at_pay == [True, True, True]
    assert [f for f, _ in win] == [HOLD, CLEAR]


def test_an_app_run_in_its_own_thread_holds_and_clears_on_that_thread(tmp_path, win):
    mgr = serve.RunManager()
    be = Watching(win)
    _app_run(tmp_path, mgr, be)
    mgr._thread.join(10)
    assert mgr.state == "done" and be.held_at_pay == [True, True, True]
    (f1, t1), (f2, t2) = win
    assert (f1, f2) == (HOLD, CLEAR) and t1 == t2 == mgr._thread.ident
    assert t1 != threading.get_ident()


def test_an_app_run_the_preflight_refuses_lets_go(tmp_path, win):
    mgr = serve.RunManager(synchronous=True)
    _app_run(tmp_path, mgr, Watching(win, balance_sats=0))     # too little
    assert mgr.state == "error" and mgr.preflight is not None
    assert [f for f, _ in win] == [HOLD, CLEAR]


def test_an_app_run_that_stops_unexpectedly_lets_go(tmp_path, win, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(serve, "run_batch", boom)
    mgr = serve.RunManager(synchronous=True)
    _app_run(tmp_path, mgr, Watching(win))
    assert mgr.state == "error"
    assert [f for f, _ in win] == [HOLD, CLEAR]


def test_an_app_run_stopped_with_the_stop_button_lets_go(tmp_path, win):
    mgr = serve.RunManager(synchronous=True)

    class StopsAtFirst(Watching):
        def pay_prepared(self, prepared, address, *a, **k):
            mgr.request_stop()
            return super().pay_prepared(prepared, address, *a, **k)
    be = StopsAtFirst(win)
    _app_run(tmp_path, mgr, be)
    assert mgr.state == "done" and mgr.summary.stopped_unsent == 2
    assert [f for f, _ in win] == [HOLD, CLEAR]


def test_a_refused_start_never_asks(tmp_path, win):
    mgr = serve.RunManager(synchronous=True)
    with mgr.exclusive():                        # another run has the lock
        rows = _payout(tmp_path, ADDRS)
        assert not mgr.start(rows, FakeBackend(), tmp_path / "r.csv",
                             fee_buffer=0, input_name="x")
    assert win == []


# --------------------------------------------------------------------------- #
# kesa pay                                                                    #
# --------------------------------------------------------------------------- #
def _cli_pay(tmp_path, monkeypatch, be, *extra):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text('wallet_id = "w1"\n', encoding="utf-8")
    p = tmp_path / "in.csv"
    p.write_text("address,amount_sats,memo,id\n"
                 + "".join(f"{a},21,,r{i}\n" for i, a in enumerate(ADDRS, 1)),
                 encoding="utf-8")
    monkeypatch.setattr(cli, "build_backend", lambda _c: be)
    stand_in_key(monkeypatch, tmp_path)
    return cli.main(["pay", str(p), "--no-resolve", "--config", str(cfg),
                     "--fee-buffer", "0", *extra])


class WatchingFake(FakeBackend):
    def __init__(self, win, **kw):
        super().__init__(**kw)
        self.win = win
        self.held_at_pay = []

    def pay(self, *a, **k):
        self.held_at_pay.append(self.win.held(threading.get_ident()))
        return super().pay(*a, **k)


def test_kesa_pay_confirm_holds_sleep_off_while_it_sends_then_lets_go(tmp_path, monkeypatch, win):
    be = WatchingFake(win)
    assert _cli_pay(tmp_path, monkeypatch, be, "--confirm") == 0
    assert be.held_at_pay == [True, True, True]
    assert [f for f, _ in win] == [HOLD, CLEAR]


def test_kesa_pay_refused_by_the_preflight_lets_go(tmp_path, monkeypatch, win, capsys):
    assert _cli_pay(tmp_path, monkeypatch, WatchingFake(win, balance_sats=0), "--confirm") == 3
    assert "NOT STARTED" in capsys.readouterr().err
    assert [f for f, _ in win] == [HOLD, CLEAR]


def test_kesa_pay_lets_go_when_the_run_raises(tmp_path, monkeypatch, win):
    def boom(*a, **k):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(cli, "run", boom)
    with pytest.raises(RuntimeError):
        _cli_pay(tmp_path, monkeypatch, WatchingFake(win), "--confirm")
    assert [f for f, _ in win] == [HOLD, CLEAR]


def test_a_dry_run_never_asks(tmp_path, monkeypatch, win):
    assert _cli_pay(tmp_path, monkeypatch, WatchingFake(win)) == 0
    assert win == []
