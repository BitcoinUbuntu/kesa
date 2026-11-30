"""G2 tests: the live SEND flow (review -> confirm -> password -> run -> results).

Every test here drives the send path with a MOCK backend - conftest.FakeBackend
or a tripwire. There is ZERO real sending: no real Blink call is ever made and no
real API key is used. The audited core (kesa.runner.run) does the actual sending;
these tests prove the GUI wiring preserves every safety guard:

  * the explicit confirm gate is required (no confirm -> no decrypt, no backend);
  * a wrong password fails closed (SendError, NO backend built, nothing sent);
  * the balance precheck fails closed (nothing sent);
  * an unknown outcome is HELD and never auto-resent;
  * a definite failure is recorded and the batch continues;
  * the annotated results CSV is written and a re-run is idempotent (paid rows
    are skipped);
  * the live report reflects the run (and auto-refreshes while it is running);
  * POST /send (the ONE money route) enforces the session token / Origin / Host;
  * no secret (key or password) is logged or echoed.
"""

from __future__ import annotations

import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from kesa import runs  # noqa: E402
from conftest import FakeBackend, app_cookie, reviewed

import kesa.serve as serve_mod
from kesa.serve import (HOST, RunManager, SendError, build_send_backend, build_server, handle_review,
                        handle_send)
from kesa.csv_io import load_results
from kesa.models import Outcome, PayResult
from kesa.report import report_path_for

# A payout that never changes, so its stable results path is predictable.
_PAYOUT = (
    "address,amount_sats,memo,id\n"
    "a@blink.sv,21,first,r1\n"
    "b@blink.sv,50,second,r2\n"
    "c@blink.sv,100,third,r3\n"   # grand total 171 sats
)

# A fake API key. It is a stand-in; no real key or wallet is ever touched.
_KEY = "blink_secret_key_never_logged_ABC123"


def _form(**kw):
    return {k: [v] for k, v in kw.items()}


def _sync_mgr():
    """A RunManager that executes inline, so the results CSV is fully written by
    the time start() returns - deterministic, no threads, no sleeps."""
    return RunManager(synchronous=True)


def _connect(tmp_path, password="pw"):
    """Set up a connected wallet (encrypted key + config) via the real setup
    handler, so build_send_backend has a real key file to unlock."""
    cfg = tmp_path / "kesa.toml"
    kf = tmp_path / "kesa.key.enc"
    status, res = serve_mod.handle_setup(
        {"api_key": _KEY, "wallet_id": "w1", "backend": "blink",
         "api_url": "https://api.blink.sv/graphql", "password": password}, cfg, kf)
    assert res["ok"] is True
    return cfg, kf


def _run_send(form, cfg, kf, mgr, *, prefs=None, backend_builder=None):
    return handle_send(reviewed(form, cfg), cfg, kf, prefs or {"fee_buffer": 0}, mgr,
                       backend_builder=backend_builder)


# --------------------------------------------------------------------------- #
# 1. The confirm gate: no confirm -> no decrypt, no backend, no send.         #
# --------------------------------------------------------------------------- #
def test_send_requires_confirm_and_builds_no_backend(tmp_path):
    mgr = _sync_mgr()

    def tripwire_builder(*a, **k):
        raise AssertionError("must NOT build a backend without an explicit confirm")

    result, page = _run_send(
        _form(payout_csv=_PAYOUT, password="pw"),   # no confirm field at all
        tmp_path / "kesa.toml", tmp_path / "kesa.key.enc", mgr,
        backend_builder=tripwire_builder)
    assert result == 200
    assert "Nothing was sent" in page
    assert mgr.state == "idle"                       # no run ever started
    assert not runs.results_path_for_payout(tmp_path / "kesa.toml", _PAYOUT).exists()


def test_send_rejects_wrong_confirm_value(tmp_path):
    mgr = _sync_mgr()

    def tripwire_builder(*a, **k):
        raise AssertionError("a bogus confirm value must not unlock the key")

    result, page = _run_send(
        _form(payout_csv=_PAYOUT, password="pw", confirm="yes-please"),
        tmp_path / "kesa.toml", tmp_path / "kesa.key.enc", mgr,
        backend_builder=tripwire_builder)
    assert result == 200
    assert "Nothing was sent" in page
    assert mgr.state == "idle"


# --------------------------------------------------------------------------- #
# 2. A wrong password fails closed: SendError, NO backend built, nothing sent. #
# --------------------------------------------------------------------------- #
def test_build_send_backend_wrong_password_builds_no_backend(tmp_path, monkeypatch):
    import kesa.backends as backends
    monkeypatch.setattr(backends, "build_backend",
                        lambda *a, **k: pytest.fail("no backend may be built on a wrong password"))
    cfg, kf = _connect(tmp_path)
    with pytest.raises(SendError):
        build_send_backend("the-wrong-password", cfg, kf)


def test_build_send_backend_no_key_fails_closed(tmp_path, monkeypatch):
    import kesa.backends as backends
    monkeypatch.setattr(backends, "build_backend",
                        lambda *a, **k: pytest.fail("no backend without a key file"))
    with pytest.raises(SendError):
        build_send_backend("pw", tmp_path / "none.toml", tmp_path / "none.key.enc")


def test_send_wrong_password_fails_closed_no_send(tmp_path, monkeypatch):
    import kesa.backends as backends
    monkeypatch.setattr(backends, "build_backend",
                        lambda *a, **k: pytest.fail("wrong password must never reach a backend"))
    cfg, kf = _connect(tmp_path)
    mgr = _sync_mgr()
    result, page = _run_send(
        _form(payout_csv=_PAYOUT, password="WRONG", confirm="send"), cfg, kf, mgr)
    assert result == 200
    assert "Nothing was sent" in page
    assert mgr.state == "idle"
    assert not runs.results_path_for_payout(cfg, _PAYOUT).exists()


# --------------------------------------------------------------------------- #
# 3. The balance precheck fails closed (unreadable or insufficient).          #
# --------------------------------------------------------------------------- #
def test_send_balance_unreadable_fails_closed(tmp_path):
    be = FakeBackend(balance_sats=None)              # wallet balance cannot be read
    mgr = _sync_mgr()
    result, _ = _run_send(
        _form(payout_csv=_PAYOUT, password="pw", confirm="send"),
        tmp_path / "kesa.toml", tmp_path / "kesa.key.enc", mgr,
        backend_builder=lambda *a, **k: be)
    assert result == "redirect"                      # browser is sent to the report
    assert mgr.state == "error"                      # ...which shows the refusal
    assert be.pay_calls == []                        # NOTHING was sent
    assert be.closed is True                         # backend was closed after
    assert not runs.results_path_for_payout(tmp_path / "kesa.toml", _PAYOUT).exists()


def test_send_insufficient_balance_fails_closed(tmp_path):
    be = FakeBackend(balance_sats=50)                # total is 171 sats
    mgr = _sync_mgr()
    result, _ = _run_send(
        _form(payout_csv=_PAYOUT, password="pw", confirm="send"),
        tmp_path / "kesa.toml", tmp_path / "kesa.key.enc", mgr,
        backend_builder=lambda *a, **k: be)
    assert mgr.state == "error"
    assert be.pay_calls == []
    assert "not enough in your wallet" in mgr.error_message.lower()


def test_send_fee_buffer_counts_in_precheck(tmp_path):
    be = FakeBackend(balance_sats=200)               # total 171, buffer 100 -> need 271
    mgr = _sync_mgr()
    _run_send(_form(payout_csv=_PAYOUT, password="pw", confirm="send"),
              tmp_path / "kesa.toml", tmp_path / "kesa.key.enc", mgr,
              prefs={"fee_buffer": 100}, backend_builder=lambda *a, **k: be)
    assert mgr.state == "error"
    assert be.pay_calls == []


# --------------------------------------------------------------------------- #
# 4. An unknown outcome is HELD and never auto-resent.                        #
# --------------------------------------------------------------------------- #
def test_unknown_outcome_is_held_not_retried(tmp_path):
    cfg = tmp_path / "kesa.toml"
    kf = tmp_path / "kesa.key.enc"
    # Run 1: b@ returns UNKNOWN (the money MAY have moved).
    be1 = FakeBackend(pays={"b@blink.sv":
                            PayResult(outcome=Outcome.UNKNOWN, error="timeout")})
    _run_send(_form(payout_csv=_PAYOUT, password="pw", confirm="send"),
              cfg, kf, _sync_mgr(), backend_builder=lambda *a, **k: be1)
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    assert load_results(rp)["r2"].status == "unknown"

    # Run 2 (same payout -> same results file): the unknown row is HELD, never
    # auto-resent, even though a human has not resolved it.
    be2 = FakeBackend()
    mgr2 = _sync_mgr()
    _run_send(_form(payout_csv=_PAYOUT, password="pw", confirm="send"),
              cfg, kf, mgr2, backend_builder=lambda *a, **k: be2)
    assert all(c["address"] != "b@blink.sv" for c in be2.pay_calls)
    assert mgr2.summary.held >= 1


# --------------------------------------------------------------------------- #
# 5. A definite failure is recorded and the batch continues.                  #
# --------------------------------------------------------------------------- #
def test_failure_recorded_and_batch_continues(tmp_path):
    cfg = tmp_path / "kesa.toml"
    kf = tmp_path / "kesa.key.enc"
    be = FakeBackend(pays={"b@blink.sv":
                           PayResult(outcome=Outcome.FAILURE, error="no route")})
    mgr = _sync_mgr()
    _run_send(_form(payout_csv=_PAYOUT, password="pw", confirm="send"),
              cfg, kf, mgr, backend_builder=lambda *a, **k: be)
    assert len(be.pay_calls) == 3                     # all three were attempted
    loaded = load_results(runs.results_path_for_payout(cfg, _PAYOUT))
    assert loaded["r1"].status == "paid"
    assert loaded["r2"].status == "failed"
    assert loaded["r3"].status == "paid"
    assert mgr.summary.paid == 2 and mgr.summary.failed == 1


def test_failed_row_is_resent_on_rerun(tmp_path):
    cfg = tmp_path / "kesa.toml"
    kf = tmp_path / "kesa.key.enc"
    be1 = FakeBackend(pays={"b@blink.sv":
                            PayResult(outcome=Outcome.FAILURE, error="no route")})
    _run_send(_form(payout_csv=_PAYOUT, password="pw", confirm="send"),
              cfg, kf, _sync_mgr(), backend_builder=lambda *a, **k: be1)
    # Re-run: only the failed row is eligible (paid rows are skipped).
    be2 = FakeBackend()
    mgr2 = _sync_mgr()
    _run_send(_form(payout_csv=_PAYOUT, password="pw", confirm="send"),
              cfg, kf, mgr2, backend_builder=lambda *a, **k: be2)
    assert [c["address"] for c in be2.pay_calls] == ["b@blink.sv"]
    assert load_results(runs.results_path_for_payout(cfg, _PAYOUT))["r2"].status == "paid"


# --------------------------------------------------------------------------- #
# 6. The results CSV is written and a re-run is idempotent.                   #
# --------------------------------------------------------------------------- #
def test_results_written_and_rerun_is_idempotent(tmp_path):
    cfg = tmp_path / "kesa.toml"
    kf = tmp_path / "kesa.key.enc"
    be1 = FakeBackend()
    _run_send(_form(payout_csv=_PAYOUT, password="pw", confirm="send"),
              cfg, kf, _sync_mgr(), backend_builder=lambda *a, **k: be1)
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    assert rp.exists()
    assert len(be1.pay_calls) == 3
    assert all(r.status == "paid" for r in load_results(rp).values())

    # Second identical send: every row already paid -> nothing is paid again.
    be2 = FakeBackend()
    mgr2 = _sync_mgr()
    _run_send(_form(payout_csv=_PAYOUT, password="pw", confirm="send"),
              cfg, kf, mgr2, backend_builder=lambda *a, **k: be2)
    assert be2.pay_calls == []
    assert mgr2.summary.already_paid == 3
    assert mgr2.summary.paid == 0


# --------------------------------------------------------------------------- #
# 7. The live report reflects the run (and auto-refreshes while running).     #
# --------------------------------------------------------------------------- #
def test_report_file_reflects_completed_run(tmp_path):
    cfg = tmp_path / "kesa.toml"
    kf = tmp_path / "kesa.key.enc"
    be = FakeBackend()
    _run_send(_form(payout_csv=_PAYOUT, password="pw", confirm="send"),
              cfg, kf, _sync_mgr(), backend_builder=lambda *a, **k: be)
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    report = report_path_for(rp).read_text(encoding="utf-8")
    assert "a@blink.sv" in report and "Paid" in report
    # What /report renders (regenerated from the CSV) shows every row too.
    page = serve_mod.render_report_page(rp)
    assert "b@blink.sv" in page and "c@blink.sv" in page


def test_report_autorefreshes_while_running_then_stops(tmp_path):
    rp = tmp_path / "x.results.csv"
    # A run in progress (one row still 'sending') must auto-refresh so the page
    # updates itself as the batch fills in.
    rp.write_text(
        "address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
        "a@blink.sv,21,first,r1,paid,tx1,0,,\n"
        "b@blink.sv,50,second,r2,sending,,,,\n", encoding="utf-8")
    assert 'http-equiv="refresh"' in serve_mod.render_report_page(rp)
    # Once complete, the refresh stops.
    rp.write_text(
        "address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
        "a@blink.sv,21,first,r1,paid,tx1,0,,\n"
        "b@blink.sv,50,second,r2,paid,tx2,0,,\n", encoding="utf-8")
    assert 'http-equiv="refresh"' not in serve_mod.render_report_page(rp)


# --------------------------------------------------------------------------- #
# 8. No secret (key or password) is logged or echoed.                         #
# --------------------------------------------------------------------------- #
def test_no_secret_in_results_or_report(tmp_path, monkeypatch):
    import kesa.backends as backends
    # The REAL unlock runs (so the real key is decrypted in memory), but the
    # backend it would build is a mock that ignores the key.
    monkeypatch.setattr(backends, "build_backend", lambda *a, **k: FakeBackend())
    cfg, kf = _connect(tmp_path)
    mgr = _sync_mgr()
    result, _ = handle_send(
        reviewed(_form(payout_csv=_PAYOUT, password="pw", confirm="send"), cfg),
        cfg, kf, {"fee_buffer": 0}, mgr)             # real build_send_backend
    assert result == "redirect" and mgr.state == "done"
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    assert _KEY not in rp.read_text(encoding="utf-8")
    assert _KEY not in report_path_for(rp).read_text(encoding="utf-8")
    assert _KEY not in serve_mod.render_report_page(rp)
    # And the saved config never holds the plaintext key either.
    assert _KEY not in cfg.read_text(encoding="utf-8")


def test_wrong_password_error_does_not_echo_the_password(tmp_path, monkeypatch):
    import kesa.backends as backends
    monkeypatch.setattr(backends, "build_backend",
                        lambda *a, **k: pytest.fail("wrong password must not build a backend"))
    cfg, kf = _connect(tmp_path, password="pw")
    secret_typo = "my-secret-mistyped-password"
    _, page = handle_send(
        reviewed(_form(payout_csv=_PAYOUT, password=secret_typo, confirm="send"), cfg),
        cfg, kf, {"fee_buffer": 0}, _sync_mgr())
    assert secret_typo not in page                   # the password is never echoed


# --------------------------------------------------------------------------- #
# 9. The review-and-confirm screen.                                           #
# --------------------------------------------------------------------------- #
def test_review_shows_plan_totals_and_confirm_form(tmp_path):
    cfg, kf = _connect(tmp_path)
    status, page = handle_review(_form(payout_csv=_PAYOUT), cfg, kf,
                                 {"fee_buffer": 1000})
    assert status == 200
    assert "Review and send" in page
    assert "171 sats" in page                        # grand total
    assert "Fee buffer" in page and "Needed" in page  # fee buffer surfaced
    assert 'name="confirm"' in page                  # explicit confirm control
    assert 'action="/send"' in page                  # posts to the ONE money route
    assert 'type="password"' in page                 # password unlock on the form


def test_review_without_wallet_offers_no_send(tmp_path):
    status, page = handle_review(
        _form(payout_csv=_PAYOUT), tmp_path / "none.toml", tmp_path / "none.key.enc", {})
    assert status == 200
    assert "Connect a wallet</a> to send" in page
    assert 'action="/send"' not in page              # no confirm form without a wallet


def test_review_reflects_prior_run_for_resume(tmp_path):
    cfg, kf = _connect(tmp_path)
    # A prior partial run already paid r1.
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    rp.parent.mkdir(exist_ok=True)                   # runs/ beside the config
    rp.write_text(
        "address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
        "a@blink.sv,21,first,r1,paid,tx1,0,,\n", encoding="utf-8")
    _, page = handle_review(_form(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0})
    assert "already paid" in page.lower()            # resume is shown honestly


def test_review_escapes_csv_derived_content(tmp_path):
    cfg, kf = _connect(tmp_path)
    nasty = ("address,amount_sats,memo\n"
             "a@blink.sv,21,<script>alert(1)</script>\n")
    status, page = handle_review(_form(payout_csv=nasty), cfg, kf, {})
    assert status == 200
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page


# --------------------------------------------------------------------------- #
# 11. Concurrency: the single-run lock forbids two sends at once (async path). #
# --------------------------------------------------------------------------- #
def _rows_for(csv_text):
    import os
    import tempfile
    from kesa.csv_io import read_payouts
    fd, tmp = tempfile.mkstemp(suffix=".csv")
    os.write(fd, csv_text.encode("utf-8"))
    os.close(fd)
    try:
        return read_payouts(tmp)
    finally:
        os.unlink(tmp)


def test_async_lock_refuses_a_second_concurrent_run(tmp_path):
    # Drive the REAL (background-threaded) RunManager, not the synchronous test
    # one, so the single-run lock itself is exercised. A blocking backend holds
    # the first run (and thus the lock) until we release it.
    mgr = RunManager()                         # async: a real background thread
    gate = threading.Event()
    in_flight = threading.Event()

    class BlockingBackend(FakeBackend):
        def balance(self):
            in_flight.set()
            assert gate.wait(5), "run was never released"
            return 10_000_000

    be1 = BlockingBackend()
    rows = _rows_for(_PAYOUT)
    assert mgr.start(rows, be1, tmp_path / "run1.results.csv",
                     fee_buffer=0, input_name="run1") is True
    assert in_flight.wait(5)                   # run 1 is executing, lock held
    assert mgr.is_running()

    # A second start MUST be refused while the first holds the lock. Its backend
    # must be closed (not left live with a decrypted key) and never used to pay.
    be2 = FakeBackend()
    assert mgr.start(rows, be2, tmp_path / "run2.results.csv",
                     fee_buffer=0, input_name="run2") is False
    assert be2.closed is True
    assert be2.pay_calls == []

    gate.set()                                 # release run 1
    deadline = time.time() + 5
    while mgr.is_running() and time.time() < deadline:
        time.sleep(0.01)
    assert mgr.state == "done"
    assert len(be1.pay_calls) == 3             # the first (and only) run paid


def test_second_send_is_refused_while_a_run_is_in_flight(tmp_path):
    # The same guarantee at the handle_send level: a second POST /send while a
    # run is in flight is refused with "already in progress", builds NO second
    # backend, and runs NO second batch.
    mgr = RunManager()                         # async
    gate = threading.Event()
    in_flight = threading.Event()

    class BlockingBackend(FakeBackend):
        def balance(self):
            in_flight.set()
            assert gate.wait(5), "run was never released"
            return 10_000_000

    be1 = BlockingBackend()
    cfg = tmp_path / "kesa.toml"
    kf = tmp_path / "kesa.key.enc"
    r1, _ = handle_send(reviewed(_form(payout_csv=_PAYOUT, password="pw", confirm="send"), cfg),
                        cfg, kf, {"fee_buffer": 0}, mgr,
                        backend_builder=lambda *a, **k: be1)
    assert r1 == "redirect"
    assert in_flight.wait(5)
    assert mgr.is_running()

    built = []

    def builder2(*a, **k):
        built.append(1)
        return FakeBackend()

    r2, page = handle_send(_form(payout_csv=_PAYOUT, password="pw", confirm="send"),
                           cfg, kf, {"fee_buffer": 0}, mgr, backend_builder=builder2)
    assert r2 == 200
    assert "already sending" in page.lower() and "Nothing was sent" in page
    assert built == []                         # no second backend was even built

    gate.set()
    deadline = time.time() + 5
    while mgr.is_running() and time.time() < deadline:
        time.sleep(0.01)
    assert mgr.state == "done"
    assert len(be1.pay_calls) == 3


# --------------------------------------------------------------------------- #
# 10. POST /send over a real loopback server: guards + a full happy path.      #
# --------------------------------------------------------------------------- #
def _get(url):
    with urllib.request.urlopen(url, timeout=60) as r:
        return r.status, r.read().decode("utf-8")


def _csrf_token(base):
    _, body = _get(base + "/")
    m = re.search(r'name="csrf-token" content="([^"]+)"', body)
    assert m, "served page is missing the CSRF token meta tag"
    return m.group(1)


def _raw(host, port, method, path, headers, body=b""):
    """Hand-rolled HTTP request so we control Host / Origin."""
    s = socket.create_connection((host, port), timeout=5)
    cookie = app_cookie(port)
    if cookie and not any(k.lower() == 'cookie' for k in headers):
        headers = {**headers, 'Cookie': cookie}
    try:
        lines = [f"{method} {path} HTTP/1.1"]
        for k, v in headers.items():
            lines.append(f"{k}: {v}")
        lines.append(f"Content-Length: {len(body)}")
        lines.append("Connection: close")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body
        s.sendall(raw)
        buf = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    return int(buf.split(b"\r\n", 1)[0].split(b" ")[1]), buf


@pytest.fixture
def send_server(tmp_path, monkeypatch):
    # A connected wallet + a mock backend so a real POST /send never touches the
    # network. The monkeypatch targets the module global the handler calls.
    import kesa.backends as backends
    monkeypatch.setattr(backends, "build_backend", lambda *a, **k: FakeBackend())
    cfg = tmp_path / "kesa.toml"
    kf = tmp_path / "kesa.key.enc"
    serve_mod.handle_setup(
        {"api_key": _KEY, "wallet_id": "w1", "backend": "blink",
         "api_url": "https://api.blink.sv/graphql", "password": "pw"}, cfg, kf)
    # A synchronous RunManager makes POST /send run the batch inline, so the
    # results CSV is fully written before the response returns - deterministic,
    # no polling. Production uses the default background-threaded manager.
    httpd = build_server(None, port=0, config_path=cfg, key_file=kf,
                         run_manager=RunManager(synchronous=True))
    assert httpd.server_address[0] == HOST           # loopback ONLY
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield (HOST, port, cfg)
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


def test_send_without_token_is_rejected(send_server):
    host, port, _ = send_server
    base = f"http://{host}:{port}"
    body = urllib.parse.urlencode(
        {"payout_csv": _PAYOUT, "confirm": "send", "password": "pw"}).encode("utf-8")
    req = urllib.request.Request(
        base + "/send", data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=60)
    exc.value.close()       # never left for the garbage collector to close later
    assert exc.value.code == 403


def test_send_with_foreign_origin_is_rejected(send_server):
    host, port, cfg = send_server
    token = _csrf_token(f"http://{host}:{port}")
    body = urllib.parse.urlencode(
        {"payout_csv": _PAYOUT, "confirm": "send", "password": "pw",
         "review_state": reviewed(_form(payout_csv=_PAYOUT), cfg)["review_state"][0],
         "csrf_token": token}).encode("utf-8")
    status, _ = _raw(host, port, "POST", "/send",
                     {"Host": f"127.0.0.1:{port}",
                      "Origin": "http://evil.example.com",
                      "Content-Type": "application/x-www-form-urlencoded"}, body)
    assert status == 403


def test_send_with_bad_host_is_rejected(send_server):
    host, port, _ = send_server
    status, _ = _raw(host, port, "POST", "/send",
                     {"Host": "evil.example.com",
                      "Content-Type": "application/x-www-form-urlencoded"}, b"")
    assert status == 403


def test_send_with_matching_origin_is_accepted(send_server):
    # A PRESENT, same-origin Origin header on POST /send must be accepted (the
    # foreign-Origin and Origin-absent branches are covered elsewhere). The
    # server runs the batch synchronously, so a 303 means the send was accepted.
    host, port, cfg = send_server
    token = _csrf_token(f"http://{host}:{port}")
    body = urllib.parse.urlencode(
        {"payout_csv": _PAYOUT, "confirm": "send", "password": "pw",
         "review_state": reviewed(_form(payout_csv=_PAYOUT), cfg)["review_state"][0],
         "csrf_token": token}).encode("utf-8")
    status, _ = _raw(host, port, "POST", "/send",
                     {"Host": f"127.0.0.1:{port}",
                      "Origin": f"http://127.0.0.1:{port}",
                      "Content-Type": "application/x-www-form-urlencoded"}, body)
    assert status == 303                       # accepted -> redirect to /report
    assert runs.results_path_for_payout(cfg, _PAYOUT).exists()


def test_send_over_server_confirm_gate(send_server):
    # A valid, authenticated POST that OMITS the confirm flag still sends nothing.
    host, port, cfg = send_server
    base = f"http://{host}:{port}"
    token = _csrf_token(base)
    body = urllib.parse.urlencode(
        {"payout_csv": _PAYOUT, "password": "pw", "csrf_token": token}).encode("utf-8")
    req = urllib.request.Request(
        base + "/send", data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        page = r.read().decode("utf-8")
    assert "Nothing was sent" in page
    assert not runs.results_path_for_payout(cfg, _PAYOUT).exists()


def test_full_send_flow_over_server(send_server):
    host, port, cfg = send_server
    base = f"http://{host}:{port}"
    token = _csrf_token(base)
    body = urllib.parse.urlencode(
        {"payout_csv": _PAYOUT, "confirm": "send", "password": "pw",
         "review_state": reviewed(_form(payout_csv=_PAYOUT), cfg)["review_state"][0],
         "csrf_token": token}).encode("utf-8")
    req = urllib.request.Request(
        base + "/send", data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    # The server runs the batch synchronously (injected RunManager), so by the
    # time urllib follows the 303 to /report the run is already complete.
    with urllib.request.urlopen(req, timeout=60) as r:
        assert r.status == 200

    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    loaded = load_results(rp)
    assert loaded and all(v.status == "paid" for v in loaded.values())

    # /report now follows the live run and shows the completed batch, no secret.
    _, report = _get(base + "/report")
    assert "a@blink.sv" in report
    assert _KEY not in report

    # The annotated results CSV is downloadable.
    status, csv_text = _get(base + "/results.csv")
    assert status == 200
    assert "status" in csv_text.splitlines()[0]
    assert _KEY not in csv_text


# --------------------------------------------------------------------------- #
# 11. The send redirect lands on /report BEFORE the results file exists.       #
# --------------------------------------------------------------------------- #
def test_report_polls_while_run_starts_then_shows_live_report(tmp_path):
    # Regression (GUI dogfood, 25 Nov 2026): POST /send redirects to /report at
    # once, but the runner's balance precheck runs before the results file is
    # written. /report then said "No run loaded" - a page that never refreshed -
    # while the batch paid in the background, so the user never saw it send.
    # Drive the REAL background RunManager with a balance call held open.
    mgr = RunManager()
    gate = threading.Event()
    in_flight = threading.Event()

    class SlowBalanceBackend(FakeBackend):
        def balance(self):
            in_flight.set()
            assert gate.wait(5), "run was never released"
            return 10_000_000

    httpd = build_server(None, port=0, config_path=tmp_path / "kesa.toml",
                         key_file=tmp_path / "kesa.key.enc", run_manager=mgr)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://{HOST}:{port}"
    try:
        results = tmp_path / "run.results.csv"
        be = SlowBalanceBackend()
        assert mgr.start(_rows_for(_PAYOUT), be, results,
                         fee_buffer=0, input_name="payout") is True
        assert in_flight.wait(5)
        assert not results.exists()            # the window the bug lived in

        _, page = _get(base + "/report")
        assert "No run loaded" not in page
        # The payout, every row pending, and what the run is doing now.
        assert "Reading your wallet balance" in page and "STARTING" in page
        assert page.count('<span class="dot"></span>Pending') == 3
        assert 'http-equiv="refresh"' in page  # keeps polling until rows exist

        gate.set()
        deadline = time.time() + 5
        while mgr.is_running() and time.time() < deadline:
            time.sleep(0.01)
        assert mgr.state == "done"

        _, page = _get(base + "/report")
        assert "Reading your wallet balance" not in page and "STARTING" not in page
        assert "No run loaded" not in page
        assert 'http-equiv="refresh"' not in page   # complete: polling stops
        assert len(be.pay_calls) == 3
    finally:
        gate.set()
        if mgr._thread is not None:
            mgr._thread.join(5)
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


def test_report_empty_state_points_to_the_gui_not_the_cli(tmp_path):
    httpd = build_server(None, port=0, config_path=tmp_path / "kesa.toml",
                         key_file=tmp_path / "kesa.key.enc", run_manager=RunManager())
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        _, page = _get(f"http://{HOST}:{port}/report")
        assert "No run loaded" in page
        assert "kesa pay" not in page
        assert 'href="/build"' in page
        assert 'http-equiv="refresh"' not in page   # idle: nothing to poll for
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


def test_report_stays_live_while_resume_retries_a_failed_row(tmp_path):
    # Review follow-up: resuming a payout re-uses its EXISTING results file, whose
    # rows read as finished (paid/failed). The file alone would render a dead,
    # complete-looking page while the failed row is being retried; the in-process
    # run state must keep it refreshing, then stop once the run ends.
    cfg = tmp_path / "kesa.toml"
    kf = tmp_path / "kesa.key.enc"
    be1 = FakeBackend(pays={"b@blink.sv":
                            PayResult(outcome=Outcome.FAILURE, error="no route")})
    _run_send(_form(payout_csv=_PAYOUT, password="pw", confirm="send"),
              cfg, kf, _sync_mgr(), backend_builder=lambda *a, **k: be1)
    results = runs.results_path_for_payout(cfg, _PAYOUT)
    assert results.exists()
    # File-only reading calls this finished: the very trap being fixed.
    assert 'http-equiv="refresh"' not in serve_mod.render_report_page(results)

    mgr = RunManager()
    gate = threading.Event()
    in_flight = threading.Event()

    class SlowBalanceBackend(FakeBackend):
        def balance(self):
            in_flight.set()
            assert gate.wait(5), "run was never released"
            return 10_000_000

    httpd = build_server(None, port=0, config_path=cfg, key_file=kf, run_manager=mgr)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://{HOST}:{port}"
    be2 = SlowBalanceBackend()
    try:
        r, _ = handle_send(reviewed(_form(payout_csv=_PAYOUT, password="pw", confirm="send"), cfg),
                           cfg, kf, {"fee_buffer": 0}, mgr,
                           backend_builder=lambda *a, **k: be2)
        assert r == "redirect"
        assert in_flight.wait(5)
        _, page = _get(base + "/report")
        assert 'http-equiv="refresh"' in page       # live while the retry runs

        gate.set()
        deadline = time.time() + 5
        while mgr.is_running() and time.time() < deadline:
            time.sleep(0.01)
        assert mgr.state == "done"
        _, page = _get(base + "/report")
        assert 'http-equiv="refresh"' not in page   # finished: polling stops
        assert [c["address"] for c in be2.pay_calls] == ["b@blink.sv"]
    finally:
        gate.set()
        if mgr._thread is not None:
            mgr._thread.join(5)
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


# --------------------------------------------------------------------------- #
# 12. Review and send, minimal-copy pass: the send form itself is unchanged.   #
# --------------------------------------------------------------------------- #
def _send_form_fields(page):
    m = re.search(r'<form method="post" action="/send">(.*?)</form>', page, re.S)
    assert m, "no send form"
    return sorted(set(re.findall(r'name="([a-z_]+)"', m.group(1))))


def test_review_send_form_fields_are_unchanged(tmp_path):
    cfg, kf = _connect(tmp_path)
    _, page = handle_review(_form(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0})
    # Exactly the fields handle_send reads (plus the CSRF token added at serve time).
    assert _send_form_fields(page) == ["confirm", "password", "payout_csv", "repeat_state", "review_state"]
    send = re.search(r'<form method="post" action="/send">(.*?)</form>', page, re.S).group(1)
    assert re.search(r'name="confirm" value="send" required', send)   # the explicit tick
    assert 'name="b_' not in send                            # carried state never reaches /send
    flat = " ".join(page.split())
    assert "Send 171 sats" in flat and "Send 3 payments, 171 sats." in flat


def test_review_offers_edit_only_while_nothing_was_sent(tmp_path):
    cfg, kf = _connect(tmp_path)
    _, fresh = handle_review(_form(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0})
    assert 'form="edit-form"' in fresh and 'id="edit-form"' in fresh
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    rp.parent.mkdir(exist_ok=True)
    rp.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
                  "a@blink.sv,21,first,r1,paid,tx1,0,,\n", encoding="utf-8")
    _, resume = handle_review(_form(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0})
    assert "Resuming" in resume
    assert 'form="edit-form"' not in resume and 'id="edit-form"' not in resume
    assert 'action="/send"' in resume                         # resume-only, still sendable


def test_review_edit_keeps_the_builder_state(tmp_path):
    cfg, kf = _connect(tmp_path)
    form = _form(payout_csv=_PAYOUT, b_roster="address\na@blink.sv\n", b_mode="even",
                 b_pot="100", b_memo_template="")
    _, page = handle_review(form, cfg, kf, {"fee_buffer": 0})
    edit = page.split('id="edit-form"', 1)[1]
    assert 'name="mode" value="even"' in edit and 'name="pot" value="100"' in edit


def test_review_hides_edit_while_a_run_is_in_flight(tmp_path):
    from kesa.planner import build_plan
    rows = serve_mod._rows_from_csv_text(_PAYOUT)
    plan = build_plan(rows, backend=None, prior=None, resolve=False)
    page = serve_mod.render_review_page(_PAYOUT, plan, fee_buffer=0, key_exists=True,
                                        run_in_flight=True)
    assert 'action="/send"' not in page and 'form="edit-form"' not in page
    assert "A run is in progress" in page


def test_review_escapes_the_carried_builder_state(tmp_path):
    cfg, kf = _connect(tmp_path)
    nasty = '"><script>alert(1)</script>'
    _, page = handle_review(_form(payout_csv=_PAYOUT, b_roster="address\na@blink.sv\n",
                                  b_mode="even", b_pot=nasty, b_memo_template=nasty),
                            cfg, kf, {"fee_buffer": 0})
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;" in page


def test_fee_buffer_is_explained_on_review(tmp_path):
    cfg, kf = _connect(tmp_path)
    _, page = handle_review(_form(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 500})
    assert "routing fees" in page and 'href="/settings"' in page
