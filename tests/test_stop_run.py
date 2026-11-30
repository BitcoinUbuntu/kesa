"""Stop after this payment: the app's Stop button and a first Ctrl-C in
``kesa pay``. The run stops BETWEEN rows (never between marking a row
``sending`` and recording its outcome), ends a wait at once, and leaves the
rows it didn't reach unsent; Resume carries on. No network.
"""
from __future__ import annotations

import signal
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter

import pytest
from conftest import FakeBackend, stand_in_key
from test_provider_breaker import Provider, _payout

import kesa.cli as cli
import kesa.runner as runner_mod
from kesa import runs as runs_mod
from kesa import serve
from kesa.csv_io import load_results
from kesa.report import render_report
from kesa.runner import PREFLIGHT_STOPPED, PreflightError

ADDRS = [f"u{i}@x.com" for i in range(5)]


class StopsAt(Provider):
    """Asks for a stop while paying ``at`` (or while fetching its invoice,
    ``during="prepare"``): the request lands mid-payment."""

    def __init__(self, stop, at, during="pay", **kw):
        super().__init__(**kw)
        self.stop, self.at, self.during = stop, at, during

    def prepare(self, address, amount_sats, memo=""):
        if self.during == "prepare" and address == self.at:
            self.stop.set()
        return super().prepare(address, amount_sats, memo)

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        if self.during == "pay" and address == self.at:
            self.stop.set()
        return super().pay_prepared(prepared, address, amount_sats, known_tx_ids)


def _statuses(out):
    return {r.row.address: r.status for r in load_results(out).values()}


# --------------------------------------------------------------------------- #
# The runner                                                                  #
# --------------------------------------------------------------------------- #
def test_a_stop_mid_payment_finishes_that_payment_and_leaves_no_held_row(tmp_path):
    stop = threading.Event()
    be = StopsAt(stop, "u1@x.com")
    out = tmp_path / "r.csv"
    _, s = run_batch(tmp_path, be, out, stop)
    assert be.pays == ["u0@x.com", "u1@x.com"]
    st = _statuses(out)
    assert st == {"u0@x.com": "paid", "u1@x.com": "paid", "u2@x.com": "",
                  "u3@x.com": "", "u4@x.com": ""}
    assert "sending" not in st.values() and "unknown" not in st.values()
    assert s.paid == 2 and s.stopped_unsent == 3 and s.failed == 0
    assert any("stopped" in line and "3 not sent" in line for line in s.as_lines())


def test_a_stop_while_fetching_an_invoice_still_pays_that_row(tmp_path):
    stop = threading.Event()
    be = StopsAt(stop, "u2@x.com", during="prepare")
    out = tmp_path / "r.csv"
    _, s = run_batch(tmp_path, be, out, stop)
    assert be.prepares == ["u0@x.com", "u1@x.com", "u2@x.com"]   # u3 never asked
    assert be.pays == ["u0@x.com", "u1@x.com", "u2@x.com"]
    assert s.stopped_unsent == 2


def test_a_stop_before_the_first_row_sends_nothing(tmp_path):
    stop = threading.Event()
    stop.set()
    be = Provider()
    out = tmp_path / "r.csv"
    with pytest.raises(PreflightError) as err:
        run_batch(tmp_path, be, out, stop)
    assert err.value.kind == PREFLIGHT_STOPPED and str(err.value) == "Stopped. Nothing was sent."
    assert be.prepares == [] and be.pays == [] and not out.exists()


def test_a_stop_during_a_rows_lookup_asks_nothing_more(tmp_path):
    # Each address is looked up just before its own invoice. A Stop pressed
    # while row 2 is looked up: row 2's invoice is never asked for, nothing
    # is marked, and no later row is looked up.
    stop = threading.Event()

    class Lookups(Provider):
        def __init__(self):
            super().__init__()
            self.looked = []

        def resolve(self, address):
            self.looked.append(address)
            if address == "u1@x.com":
                stop.set()                       # Stop pressed mid-lookup
            return super().resolve(address)
    be = Lookups()
    out = tmp_path / "r.csv"
    _, s = run_batch(tmp_path, be, out, stop)
    assert be.looked == ["u0@x.com", "u1@x.com"]  # the rest never looked up
    assert be.prepares == ["u0@x.com"] and be.pays == ["u0@x.com"]
    assert _statuses(out) == {"u0@x.com": "paid", "u1@x.com": "", "u2@x.com": "",
                              "u3@x.com": "", "u4@x.com": ""}
    assert s.paid == 1 and s.stopped_unsent == 4


def test_a_stop_during_the_balance_read_sends_nothing(tmp_path):
    # Starting is only the balance read now: a Stop then is "Stopped.
    # Nothing was sent.", with no address looked up and nothing written.
    stop = threading.Event()

    class SlowBalance(Provider):
        def __init__(self):
            super().__init__()
            self.looked = []

        def resolve(self, address):
            self.looked.append(address)
            return super().resolve(address)

        def balance(self):
            stop.set()
            return super().balance()
    be = SlowBalance()
    out = tmp_path / "r.csv"
    with pytest.raises(PreflightError) as err:
        run_batch(tmp_path, be, out, stop)
    assert err.value.kind == PREFLIGHT_STOPPED and str(err.value) == "Stopped. Nothing was sent."
    assert be.looked == [] and be.prepares == [] and not out.exists()


def test_a_stop_counts_like_the_rest_of_the_run(tmp_path):
    # After the stop, paid / held / invalid rows are still counted as usual,
    # and failed rows from before count as not sent (a resume sends them).
    from kesa.csv_io import ResultRecord, write_results
    addrs = ADDRS + ["p@x.com", "h@x.com", "f@x.com"]
    rows = _payout(tmp_path, addrs)
    out = tmp_path / "r.csv"
    write_results(out, [ResultRecord(row=r) for r in rows[:5]]
                  + [ResultRecord(row=rows[5], status="paid", tx_id="t1"),
                     ResultRecord(row=rows[6], status="unknown", error="timeout"),
                     ResultRecord(row=rows[7], status="failed", error="no route")])
    stop = threading.Event()
    _, s = run_mod_run(rows, StopsAt(stop, "u1@x.com"), out, stop)
    assert s.paid == 2 and s.stopped_unsent == 4          # u2, u3, u4 and f
    assert s.already_paid == 1 and s.held == 1
    page = (out.parent / (out.stem.replace(".results", "") + ".report.html"))
    from kesa.report import report_path_for
    html = report_path_for(out).read_text(encoding="utf-8")
    assert "STOPPED &middot; 4 NOT SENT" in html and "4 not sent" in html


def test_stopped_with_only_failed_rows_left_still_says_stopped(tmp_path):
    from kesa.csv_io import ResultRecord, write_results
    rows = _payout(tmp_path, ADDRS[:3])
    out = tmp_path / "r.csv"
    write_results(out, [ResultRecord(row=r, status="failed", error="no route")
                        for r in rows])
    stop = threading.Event()
    _, s = run_mod_run(rows, StopsAt(stop, "u0@x.com"), out, stop)
    assert s.stopped_unsent == 2
    from kesa.report import report_path_for
    html = report_path_for(out).read_text(encoding="utf-8")
    assert "STOPPED &middot; 2 NOT SENT" in html and "FINISHED" not in html


def test_a_stop_during_a_wait_returns_promptly(tmp_path, monkeypatch):
    # The real wait (the autouse fixture replaces it): 30 s, cut short.
    monkeypatch.setattr(runner_mod, "_sleep", _REAL_SLEEP)
    stop = threading.Event()
    be = Provider()
    out = tmp_path / "r.csv"

    def wait(seconds, ev):                      # Stop pressed once the wait began
        threading.Timer(0.3, stop.set).start()
        _REAL_SLEEP(seconds, ev)
    monkeypatch.setattr(runner_mod, "_sleep", wait)
    t0 = time.monotonic()
    _, s = run_batch(tmp_path, be, out, stop, wait_seconds=30)
    assert time.monotonic() - t0 < 5
    assert be.prepares == ["u0@x.com"] and be.pays == ["u0@x.com"]
    assert s.stopped_unsent == 4


def test_the_real_wait_still_waits_when_not_stopped(monkeypatch):
    stop = threading.Event()
    t0 = time.monotonic()
    _REAL_SLEEP(0.3, stop)
    assert 0.25 <= time.monotonic() - t0 < 2


def test_the_wait_never_takes_the_events_lock():
    # The CLI's Ctrl-C handler sets the event on the main thread; a wait that
    # held the event's lock (Event.wait) could then freeze. Only is_set is used.
    class OnlyIsSet:
        n = 0

        def is_set(self):
            self.n += 1
            return self.n > 2
    _REAL_SLEEP(30, OnlyIsSet())                 # returns once it reads "set"


def test_resume_after_a_stop_pays_only_the_unsent_rows(tmp_path):
    stop = threading.Event()
    paid = Counter()
    out = tmp_path / "r.csv"
    be = StopsAt(stop, "u1@x.com")
    run_batch(tmp_path, be, out, stop)
    paid.update(be.pays)
    be2 = Provider()
    _, s = run_batch(tmp_path, be2, out, threading.Event())   # Resume: a fresh stop
    paid.update(be2.pays)
    assert be2.pays == ["u2@x.com", "u3@x.com", "u4@x.com"]
    assert paid == Counter(ADDRS)                                # each exactly once
    assert s.stopped_unsent is None and s.already_paid == 2
    assert set(_statuses(out).values()) == {"paid"}


def test_a_stopped_rows_held_and_failed_records_are_kept(tmp_path):
    # Rows not reached keep their record exactly: a held row stays held.
    from kesa.csv_io import ResultRecord, write_results
    rows = _payout(tmp_path, ADDRS)
    out = tmp_path / "r.csv"
    write_results(out, [ResultRecord(row=r) for r in rows[:3]]
                  + [ResultRecord(row=rows[3], status="unknown", error="timeout"),
                     ResultRecord(row=rows[4], status="failed", error="no route")])
    stop = threading.Event()
    run_mod_run(rows, StopsAt(stop, "u0@x.com"), out, stop)
    st = {r.row.address: (r.status, r.error) for r in load_results(out).values()}
    assert st["u3@x.com"] == ("unknown", "timeout")
    assert st["u4@x.com"] == ("failed", "no route")
    assert st["u1@x.com"] == ("", "")


def test_the_report_says_stopped_and_how_many_not_sent(tmp_path):
    stop = threading.Event()
    out = tmp_path / "r.csv"
    run_batch(tmp_path, StopsAt(stop, "u1@x.com"), out, stop)
    page = render_report(list(load_results(out).values()), input_name="x", live=True,
                         running=False)
    assert "STOPPED &middot; 3 NOT SENT" in page and "Run stopped" in page


def test_the_summary_says_nothing_when_nothing_was_left():
    from kesa.runner import RunSummary
    assert not any("stopped" in line for line in RunSummary(stopped_unsent=0).as_lines())


# --------------------------------------------------------------------------- #
# The app                                                                     #
# --------------------------------------------------------------------------- #
def test_stop_does_nothing_without_a_run():
    mgr = serve.RunManager()
    assert mgr.request_stop() is False and not mgr.stopping


class _AppStop(Provider):
    """Presses the app's Stop (``mgr.request_stop``) while paying ``at``."""

    def __init__(self, mgr, at, run_no=None, **kw):
        super().__init__(**kw)
        self.mgr, self.at, self.run_no = mgr, at, run_no
        self.stopped = None

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        if address == self.at:
            no = self.mgr.run_no if self.run_no is None else self.run_no
            self.stopped = self.mgr.request_stop(no)
        return super().pay_prepared(prepared, address, amount_sats, known_tx_ids)


def test_the_stop_flag_resets_for_the_next_run(tmp_path):
    mgr = serve.RunManager(synchronous=True)
    cfg = tmp_path / "kesa.toml"
    rows = _payout(tmp_path, ADDRS)
    out = runs_mod.results_path_for_payout(cfg, serve.payout_rows_to_csv(rows))
    out.parent.mkdir(parents=True, exist_ok=True)
    be = _AppStop(mgr, "u1@x.com")
    assert mgr.start(rows, be, out, fee_buffer=0, input_name="x")
    assert be.stopped is True
    assert mgr.state == "done" and mgr.summary.stopped_unsent == 3
    be2 = Provider()
    assert mgr.start(rows, be2, out, fee_buffer=0, input_name="x")   # Resume
    assert mgr.state == "done" and be2.pays == ADDRS[2:]
    assert mgr.summary.stopped_unsent is None


def test_a_stop_form_from_an_earlier_run_never_stops_this_one(tmp_path):
    mgr = serve.RunManager(synchronous=True)
    cfg = tmp_path / "kesa.toml"
    rows = _payout(tmp_path, ADDRS)
    out = runs_mod.results_path_for_payout(cfg, serve.payout_rows_to_csv(rows))
    out.parent.mkdir(parents=True, exist_ok=True)
    assert mgr.start(rows, Provider(refusing={"x.com"}), out, fee_buffer=0, input_name="x")
    old = mgr.run_no
    be = _AppStop(mgr, "u1@x.com", run_no=old)        # the earlier run's form
    assert mgr.start(rows, be, out, fee_buffer=0, input_name="x")
    assert be.stopped is False and be.pays == ADDRS   # ran to the end
    assert mgr.run_no == old + 1


class _Gate(Provider):
    """Blocks inside ``at``'s payment until released (a slow payment)."""

    def __init__(self, at, **kw):
        super().__init__(**kw)
        self.at = at
        self.inside = threading.Event()
        self.release = threading.Event()

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        if address == self.at:
            self.inside.set()
            assert self.release.wait(10), "never released"
        return super().pay_prepared(prepared, address, amount_sats, known_tx_ids)


@pytest.fixture
def app(tmp_path):
    mgr = serve.RunManager()
    cfg = tmp_path / "kesa.toml"
    httpd = serve.build_server(None, port=0, config_path=cfg,
                               key_file=tmp_path / "kesa.key.enc", run_manager=mgr)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        yield mgr, cfg, f"http://127.0.0.1:{port}"
    finally:
        if mgr._thread is not None:
            mgr._thread.join(10)
        httpd.shutdown()
        httpd.server_close()
        th.join(timeout=5)


def _get(url):
    with urllib.request.urlopen(url, timeout=60) as r:
        return r.read().decode("utf-8")


def _post_stop(base, token, run=None):
    import re
    if run is None:
        run = re.search(r'name="run" value="(\d+)"', _get(base + "/report")).group(1)
    body = urllib.parse.urlencode({"csrf_token": token, "run": run}).encode()
    req = urllib.request.Request(base + "/stop", data=body, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status, r.read().decode("utf-8")


def _token(page):
    import re
    return re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)


def test_the_stop_button_over_the_app(app, tmp_path):
    mgr, cfg, base = app
    rows = _payout(tmp_path, ADDRS)
    out = runs_mod.results_path_for_payout(cfg, serve.payout_rows_to_csv(rows))
    out.parent.mkdir(parents=True, exist_ok=True)
    be = _Gate("u1@x.com")
    try:
        assert mgr.start(rows, be, out, fee_buffer=0, input_name="x")
        assert be.inside.wait(10)
        page = _get(base + "/report")
        assert 'action="/stop"' in page and ">Stop</button>" in page
        status, page = _post_stop(base, _token(page))         # follows the redirect
        assert status == 200 and "Stopping after this payment" in page
        assert 'action="/stop"' not in page
        assert mgr.stopping
    finally:
        be.release.set()
    mgr._thread.join(10)
    assert mgr.state == "done" and not mgr.stopping
    assert be.pays == ["u0@x.com", "u1@x.com"]
    page = _get(base + "/report")
    assert "STOPPED &middot; 3 NOT SENT" in page and "Resume this run" in page
    assert 'action="/stop"' not in page and "Stopping after" not in page
    assert "sending" not in _statuses(out).values()


def test_stop_without_the_token_is_refused(app, tmp_path):
    mgr, cfg, base = app
    rows = _payout(tmp_path, ADDRS)
    out = runs_mod.results_path_for_payout(cfg, serve.payout_rows_to_csv(rows))
    out.parent.mkdir(parents=True, exist_ok=True)
    be = _Gate("u1@x.com")
    try:
        assert mgr.start(rows, be, out, fee_buffer=0, input_name="x")
        assert be.inside.wait(10)
        with pytest.raises(urllib.error.HTTPError) as err:
            _post_stop(base, "not-the-token")
        err.value.close()       # never left for the garbage collector to close later
        assert err.value.code == 403 and not mgr.stopping
    finally:
        be.release.set()
    mgr._thread.join(10)
    assert be.pays == ADDRS                                    # it ran to the end


def test_the_starting_page_has_the_stop_button():
    page = serve.render_starting_page([], None, app_actions="<b>STOPCTL</b>")
    assert "STOPCTL" in page


# --------------------------------------------------------------------------- #
# The command line                                                            #
# --------------------------------------------------------------------------- #
def test_first_ctrl_c_stops_second_quits_and_the_handler_is_put_back():
    before = signal.getsignal(signal.SIGINT)
    stop = threading.Event()
    with cli._first_ctrl_c_stops(stop):
        handler = signal.getsignal(signal.SIGINT)
        assert handler is not before
        handler(signal.SIGINT, None)                          # first Ctrl-C
        assert stop.is_set()
        with pytest.raises(KeyboardInterrupt):
            handler(signal.SIGINT, None)                      # second: quit now
    assert signal.getsignal(signal.SIGINT) is before


def test_first_ctrl_c_never_raises_even_if_stderr_fails(monkeypatch):
    class Broken:
        def write(self, _t):
            raise RuntimeError("reentrant call")

        def flush(self):
            raise RuntimeError("reentrant call")
    stop = threading.Event()
    with cli._first_ctrl_c_stops(stop):
        handler = signal.getsignal(signal.SIGINT)
        monkeypatch.setattr(cli.sys, "stderr", Broken())
        handler(signal.SIGINT, None)
    assert stop.is_set()


def test_cli_ctrl_c_mid_payment_stops_cleanly(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text('wallet_id = "w1"\n', encoding="utf-8")
    p = tmp_path / "in.csv"
    p.write_text("address,amount_sats,memo,id\n"
                 + "".join(f"{a},21,,r{i}\n" for i, a in enumerate(ADDRS, 1)),
                 encoding="utf-8")

    class CtrlC(FakeBackend):
        def pay(self, address, *a, **k):
            if address == "u1@x.com":                        # Ctrl-C mid-payment
                signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            return super().pay(address, *a, **k)
    be = CtrlC()
    monkeypatch.setattr(cli, "build_backend", lambda _c: be)
    stand_in_key(monkeypatch, tmp_path)
    rc = cli.main(["pay", str(p), "--confirm", "--no-resolve", "--config", str(cfg),
                   "--fee-buffer", "0"])
    assert rc == 1                                            # unfinished: resume it
    assert [c["address"] for c in be.pay_calls] == ["u0@x.com", "u1@x.com"]
    err = capsys.readouterr()
    assert "Stopping after this payment" in err.err and "3 not sent" in err.out
    res = next(runs_mod.runs_dir(str(cfg)).glob("*.results.csv"))
    assert "sending" not in _statuses(res).values()


# --------------------------------------------------------------------------- #
_REAL_SLEEP = runner_mod._sleep


def run_mod_run(rows, be, out, stop, **kw):
    return runner_mod.run(rows, be, out, fee_buffer=0, confirm=True, stop=stop, **kw)


def run_batch(tmp_path, be, out, stop, **kw):
    rows = _payout(tmp_path, ADDRS)
    return run_mod_run(rows, be, out, stop, **kw)


def test_stop_while_starting_goes_back_to_review_with_nothing_sent(app, tmp_path):
    mgr, cfg, base = app
    rows = _payout(tmp_path, ADDRS)
    csv_text = serve.payout_rows_to_csv(rows)
    out = runs_mod.results_path_for_payout(cfg, csv_text)
    out.parent.mkdir(parents=True, exist_ok=True)
    halfway, gate = threading.Event(), threading.Event()

    class SlowBalance(Provider):
        def balance(self):
            halfway.set()
            assert gate.wait(10), "never released"
            return super().balance()
    be = SlowBalance()
    try:
        assert mgr.start(rows, be, out, fee_buffer=0, input_name="x",
                         review_form={"payout_csv": [csv_text]})
        assert halfway.wait(10)
        page = _get(base + "/report")
        assert "STARTING" in page and 'action="/stop"' in page
        status, page = _post_stop(base, _token(page))
        assert "Stopping&hellip;" in page and "after this payment" not in page
    finally:
        gate.set()
    mgr._thread.join(10)
    assert mgr.state == "error" and mgr.preflight.kind == PREFLIGHT_STOPPED
    assert be.prepares == [] and be.pays == [] and not out.exists()
    page = _get(base + "/report")
    assert "Stopped." in page and "Nothing was sent" in page


def test_a_stopped_footer_never_counts_a_failed_row_twice(tmp_path):
    from kesa.csv_io import ResultRecord, write_results
    from kesa.report import report_path_for
    rows = _payout(tmp_path, ADDRS[:2])
    out = tmp_path / "r.csv"
    write_results(out, [ResultRecord(row=rows[0]),
                        ResultRecord(row=rows[1], status="failed", error="no route")])
    stop = threading.Event()
    run_mod_run(rows, StopsAt(stop, "u0@x.com"), out, stop)
    html = report_path_for(out).read_text(encoding="utf-8")
    assert "Run stopped &middot; 1 not sent</div>" in html
