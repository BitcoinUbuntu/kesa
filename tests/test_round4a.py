"""Round 4a: send flow and money UX (the UX review's findings 1, 3, 7, 9, 11, 14, 15).

Every test drives the app with MOCK backends only (conftest.FakeBackend and
scripted stand-ins). ZERO real sends: no real Blink call, no real key.

  1. Review keeps what the address check found, and never states more payable
     rows than the send attempts (the send excludes exactly the rows Review
     showed as won't-be-sent).
  2. A refused send comes back to Review, with the payout and one "Nothing was
     sent." - including the runner's own balance precheck after the redirect.
  3. "Fix failed rows": failed rows move to a NEW payout; every double-pay
     route is closed (the new payout sent, the original resumed, either first,
     a stale tab, two tabs, a run in flight, another process).
  4. Settling a held row: when it was tried, plain words, Check with Blink first.
  5. A new key needs a 12-character password; old keys keep working.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

from kesa import runs  # noqa: E402
from kesa import timefmt  # noqa: E402
from conftest import FakeBackend

import kesa.backends as backends
import kesa.serve as serve_mod
from kesa import held as held_mod
from kesa.csv_io import load_results, read_payouts
from kesa.drafts import load_draft
from kesa.models import (Outcome, PayResult, PreparedPayment, ResolveResult,
                         STATUS_MOVED)
from kesa.planner import build_plan, review_fingerprint
from kesa.runner import PreflightError, run as run_batch
from kesa.serve import (HOST, RunManager, build_server,
                        handle_fix, handle_fix_get, handle_review,
                        handle_send)

_KEY = "blink_secret_key_never_logged_R4A"
_PW = "a-good-long-password"
H1 = "a" * 64


def _f(**kw):
    return {k: [v] for k, v in kw.items()}


def _connect(tmp_path):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    _, res = serve_mod.handle_setup(
        {"api_key": _KEY, "wallet_id": "w1", "backend": "blink",
         "api_url": "https://api.blink.sv/graphql", "password": _PW}, cfg, kf)
    assert res["ok"] is True
    return cfg, kf


def _canon(*rows):
    """Canonical payout CSV text (as the builder writes it), from
    (address, amount, memo, id) tuples."""
    from kesa.models import PayoutRow
    return serve_mod.payout_rows_to_csv(
        [PayoutRow(address=a, amount_sats=n, memo=m, row_id=i) for a, n, m, i in rows])


_PID = "p-20261125-2100-abcd"
_PAYOUT = _canon(("a@blink.sv", 21, "first", f"{_PID}-1"),
                 ("bad@nowhere.test", 22, "second", f"{_PID}-2"),
                 ("a@blink.sv", 23, "third", f"{_PID}-3"))      # a repeated address


def _send_form_of(page, password=_PW):
    """Every field the Review page's send form posts, plus tick and password."""
    m = re.search(r'<form method="post" action="/send">(.*?)</form>', page, re.S)
    assert m, "no send form on the page"
    body, form = m.group(1), {}
    for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', body):
        form.setdefault(name, []).append(html.unescape(value))
    for name, value in re.findall(r'<textarea name="([^"]+)" hidden>(.*?)</textarea>', body, re.S):
        form.setdefault(name, []).append(html.unescape(value))
    form["confirm"] = ["send"]
    form["password"] = [password]
    return form


def _sends(page):
    m = re.search(r"Send (\d+) payments?,\s+([\d,]+) sats", page)
    return (int(m.group(1)), int(m.group(2).replace(",", ""))) if m else (0, 0)


def _tripwire(*a, **k):
    pytest.fail("no key may be unlocked here")


class Resolver(FakeBackend):
    """Resolves from a script; everything else resolves fine."""


def _checked_review(cfg, kf, payout, monkeypatch, bad=("bad@nowhere.test",)):
    """Review after "Check addresses", with ``bad`` failing the lookup."""
    be = FakeBackend(resolves={a: ResolveResult(ok=False, detail="http 404") for a in bad})
    monkeypatch.setattr(backends, "build_backend", lambda *a, **k: be)
    status, page = handle_review(_f(payout_csv=payout, resolve="1"), cfg, kf, {})
    assert status == 200 and "<h1>Review and send</h1>" in page
    return page


def _review_form_of_check(page):
    """What the checked Review's send form carries for Review itself (the
    payout, the check's verdict, the builder input) - posted to Review again
    it shows the same plan. No tick, no password, no review_state."""
    m = re.search(r'<form method="post" action="/send">(.*?)</form>', page, re.S)
    assert m, "no send form on the checked Review"
    form = {}
    for name, value in re.findall(r'<textarea name="([^"]+)" hidden>(.*?)</textarea>',
                                  m.group(1), re.S):
        form[name] = [html.unescape(value)]
    for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"',
                                  m.group(1)):
        form[name] = [html.unescape(value)]
    for drop in ("review_state", "repeat_state"):
        form.pop(drop, None)
    return form


# =========================================================================== #
# 1. Review keeps what the address check found.                               #
# =========================================================================== #
def test_review_keeps_the_address_check_and_the_repeat_line(tmp_path, monkeypatch):
    cfg, kf = _connect(tmp_path)
    checked = _checked_review(cfg, kf, _PAYOUT, monkeypatch)
    assert "1 of 3 addresses failed – 22 sats won&rsquo;t be sent." in checked
    assert _sends(checked) == (2, 44)
    form = _review_form_of_check(checked)
    assert json.loads(form["checked"][0]) == {f"{_PID}-2": "unresolvable address: http 404"}
    _, page = handle_review(form, cfg, kf, {"fee_buffer": 0})
    # The bad row is invalid with its note; only the two good rows are to pay.
    assert '<span class="st skipped"><span class="dot"></span>Skipped</span>' in page
    assert "unresolvable address: http 404" in page
    assert "1 of 3 addresses failed – 22 sats won&rsquo;t be sent." in page
    assert _sends(page) == (2, 44) and "2 to pay" in page
    assert "is on 2 rows – 44 sats in total." in page             # the repeat line


def test_send_never_pays_a_row_review_showed_as_wont_be_sent(tmp_path, monkeypatch):
    # The address server came back between the check and the send: the row
    # would resolve now, but Review said it won't be sent - so it isn't.
    cfg, kf = _connect(tmp_path)
    page = _checked_review(cfg, kf, _PAYOUT, monkeypatch)    # the send form is right here
    be = FakeBackend()                                  # everything resolves now
    r, _ = handle_send(_send_form_of(page), cfg, kf, {"fee_buffer": 0},
                       RunManager(synchronous=True), backend_builder=lambda *a, **k: be)
    assert r == "redirect"
    assert [c["address"] for c in be.pay_calls] == ["a@blink.sv", "a@blink.sv"]
    rec = load_results(runs.results_path_for_payout(cfg, _PAYOUT))[f"{_PID}-2"]
    assert rec.status == "skipped" and "http 404" in rec.error


def test_review_count_always_matches_what_the_send_attempts(tmp_path, monkeypatch):
    # Fresh, checked, and resumed payouts: "Send N payments, S sats" on Review
    # is exactly what the runner then pays (with every address resolving).
    cfg, kf = _connect(tmp_path)
    cases = [_f(payout_csv=_PAYOUT),
             _review_form_of_check(_checked_review(cfg, kf, _PAYOUT, monkeypatch))]
    for i, form in enumerate(cases):
        sub = tmp_path / f"c{i}"
        sub.mkdir()
        c2, k2 = _connect(sub)
        _, page = handle_review(form, c2, k2, {"fee_buffer": 0})
        n, sats = _sends(page)
        be = FakeBackend()
        handle_send(_send_form_of(page), c2, k2, {"fee_buffer": 0},
                    RunManager(synchronous=True), backend_builder=lambda *a, **k: be)
        assert (len(be.pay_calls), sum(c["amount"] for c in be.pay_calls)) == (n, sats)
    # A resume with paid, held, failed, moved and unsent rows.
    sub = tmp_path / "resume"
    sub.mkdir()
    c3, k3 = _connect(sub)
    payout = _canon(*[(f"{x}@blink.sv", 10 + j, "", f"{_PID}-{j}")
                      for j, x in enumerate("abcde", 1)])
    rp = runs.results_path_for_payout(c3, payout)
    rp.parent.mkdir(parents=True)
    rp.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\r\n"
                  f"a@blink.sv,11,,{_PID}-1,paid,tx,0,,\r\n"
                  f"b@blink.sv,12,,{_PID}-2,unknown,,,,timed out\r\n"
                  f"c@blink.sv,13,,{_PID}-3,failed,,,,no route\r\n"
                  f"d@blink.sv,14,,{_PID}-4,moved,,,,moved to payout p-x\r\n"
                  f"e@blink.sv,15,,{_PID}-5,,,,,\r\n", encoding="utf-8")
    _, page = handle_review(_f(payout_csv=payout), c3, k3, {"fee_buffer": 0})
    assert _sends(page) == (2, 28)
    be = FakeBackend()
    handle_send(_send_form_of(page), c3, k3, {"fee_buffer": 0},
                RunManager(synchronous=True), backend_builder=lambda *a, **k: be)
    assert sorted(c["address"] for c in be.pay_calls) == ["c@blink.sv", "e@blink.sv"]


def test_dropping_or_adding_an_exclusion_after_review_is_refused(tmp_path, monkeypatch):
    cfg, kf = _connect(tmp_path)
    form = _review_form_of_check(_checked_review(cfg, kf, _PAYOUT, monkeypatch))
    _, page = handle_review(form, cfg, kf, {"fee_buffer": 0})
    sent = _send_form_of(page)
    dropped = {k: v for k, v in sent.items() if k != "checked"}
    added = {**sent, "checked": [json.dumps({f"{_PID}-1": "x", f"{_PID}-2": "y"})]}
    for bad in (dropped, added):
        status, out = handle_send(bad, cfg, kf, {"fee_buffer": 0},
                                  RunManager(synchronous=True), backend_builder=_tripwire)
        assert status == 200 and "changed since you reviewed it" in out
        assert out.count("Nothing was sent.") == 1
    assert not runs.results_path_for_payout(cfg, _PAYOUT).exists()


def test_runner_rechecks_the_exclusions_under_the_lock(tmp_path):
    rows = read_payouts(_write(tmp_path, _PAYOUT))
    rp = tmp_path / "r.results.csv"
    state = review_fingerprint(rows, {}, {f"{_PID}-2": "bad"})
    be = FakeBackend()
    with pytest.raises(PreflightError, match="changed since you reviewed it"):
        run_batch(rows, be, rp, fee_buffer=0, confirm=True, expect_state=state)
    assert be.pay_calls == [] and not rp.exists()
    run_batch(rows, be, rp, fee_buffer=0, confirm=True, expect_state=state,
              exclude={f"{_PID}-2": "bad"})
    assert len(be.pay_calls) == 2


def test_malformed_check_field_shows_every_row_as_is(tmp_path):
    cfg, kf = _connect(tmp_path)
    for junk in ("not json", "[1,2]", json.dumps({"no-such-key": "x", f"{_PID}-2": 5})):
        _, page = handle_review(_f(payout_csv=_PAYOUT, checked=junk), cfg, kf,
                                {"fee_buffer": 0})
        assert _sends(page) == (3, 66) and "failed –" not in page


def test_nothing_payable_after_the_check_makes_edit_the_main_action(tmp_path, monkeypatch):
    cfg, kf = _connect(tmp_path)
    page = _checked_review(cfg, kf, _PAYOUT, monkeypatch,
                            bad=("a@blink.sv", "bad@nowhere.test"))
    assert 'action="/send"' not in page                     # no send form
    assert '<button class="btn" type="submit" form="edit-form">Edit</button>' in page
    ok = _checked_review(cfg, kf, _PAYOUT, monkeypatch, bad=())
    assert "All addresses valid" in ok and 'action="/send"' in ok
    assert '<button class="btn ghost" type="submit" form="edit-form">Edit</button>' in ok


def _write(tmp_path, text, name="in.csv"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


# =========================================================================== #
# 2. A refused send comes back to Review.                                     #
# =========================================================================== #
def _fresh_review(cfg, kf, payout=_PAYOUT):
    _, page = handle_review(_f(payout_csv=payout), cfg, kf, {"fee_buffer": 0})
    return page


def test_wrong_password_is_shown_on_review_with_the_payout(tmp_path):
    cfg, kf = _connect(tmp_path)
    form = _send_form_of(_fresh_review(cfg, kf), password="WRONG-password-123")
    status, page = handle_send(form, cfg, kf, {"fee_buffer": 0}, RunManager(synchronous=True))
    assert status == 200 and "<h1>Review and send</h1>" in page
    assert "Wrong password" in page and page.count("Nothing was sent.") == 1
    assert 'action="/send"' in page and _sends(page) == (3, 66)  # try again right here
    assert "WRONG-password-123" not in page and "Send not started" not in page
    assert not runs.results_path_for_payout(cfg, _PAYOUT).exists()


@pytest.mark.parametrize("drop,expect", [("confirm", "Tick the box to send."),
                                         ("password", "Enter your password.")])
def test_missing_tick_or_password_is_shown_on_review(tmp_path, drop, expect):
    cfg, kf = _connect(tmp_path)
    form = _send_form_of(_fresh_review(cfg, kf))
    form.pop(drop)
    status, page = handle_send(form, cfg, kf, {"fee_buffer": 0}, RunManager(synchronous=True),
                               backend_builder=_tripwire)
    assert status == 200 and expect in page and page.count("Nothing was sent.") == 1
    assert 'action="/send"' in page


def test_a_second_send_of_the_payout_in_flight_never_opens_its_file(tmp_path, monkeypatch):
    # Send clicked twice: the refusal shows Review, but the running payout's
    # results file is not read (a reader can break the runner's atomic replace).
    cfg, kf = _connect(tmp_path)
    form = _send_form_of(_fresh_review(cfg, kf))
    busy = runs.results_path_for_payout(cfg, _PAYOUT)
    mgr = RunManager(synchronous=True)
    mgr.state, mgr.results_path = "running", busy
    real = serve_mod.load_results

    def guarded(path):
        assert Path(path) != busy, "the in-flight run's file was opened"
        return real(path)
    monkeypatch.setattr(serve_mod, "load_results", guarded)
    status, page = handle_send(form, cfg, kf, {"fee_buffer": 0}, mgr, backend_builder=_tripwire)
    assert status == 200 and "already sending" in page and "This payout is sending now" in page
    assert page.count("Nothing was sent.") == 1


def test_refusals_link_settings(tmp_path):
    cfg, kf = _connect(tmp_path)
    form = _send_form_of(_fresh_review(cfg, kf))
    _, page = handle_send(form, cfg, kf, {"fee_buffer": "lots"}, RunManager(synchronous=True),
                          backend_builder=_tripwire)
    assert "Fix it in <a href=\"/settings\">Settings</a>." in page
    kf.unlink()
    _, page = handle_send(form, cfg, kf, {"fee_buffer": 0}, RunManager(synchronous=True))
    assert "Connect one in <a href=\"/settings\">Settings</a>." in page


class _Client:
    """A real loopback server with a synchronous RunManager (no threads in the
    run), driven like a browser: token from the page, forms posted."""

    def __init__(self, tmp_path):
        self.cfg, self.kf = _connect(tmp_path)
        self.mgr = RunManager(synchronous=True)
        self.httpd = build_server(None, port=0, config_path=self.cfg, key_file=self.kf,
                                  run_manager=self.mgr)
        self.base = f"http://{HOST}:{self.httpd.server_address[1]}"
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.t.start()
        page = self.get("/")
        self.token = re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=60) as r:
            return r.read().decode("utf-8")

    def post(self, path, form):
        data = {k: v for k, v in form.items()}
        data["csrf_token"] = [self.token]
        body = urllib.parse.urlencode(data, doseq=True).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=body, method="POST",
                                     headers={"Content-Type":
                                              "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.geturl(), r.read().decode("utf-8")

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.t.join(timeout=5)


@pytest.fixture
def client(tmp_path):
    c = _Client(tmp_path)
    yield c
    c.close()


def test_balance_shortfall_after_the_redirect_comes_back_to_review(client, monkeypatch):
    poor = FakeBackend(balance_sats=40)
    monkeypatch.setattr(serve_mod, "build_send_backend", lambda *a, **k: poor)
    _, review = client.post("/review", _f(payout_csv=_PAYOUT))
    url, page = client.post("/send", _send_form_of(review))
    assert url.endswith("/report")                       # redirected, then refused
    assert "<h1>Review and send</h1>" in page
    # 66 sats + the default fee buffer.
    assert re.search(r"Not enough in your wallet: need 9\d, you have 40\.", page)
    assert page.count("Nothing was sent.") == 1 and 'action="/send"' in page
    assert poor.pay_calls == []
    for phrase in ("fail closed", "refusing to start", "Run stopped"):
        assert phrase not in page
    # It stays until the next send (a refresh shows the same).
    assert "Not enough in your wallet" in client.get("/report")


def test_refused_key_at_the_precheck_links_settings(client, monkeypatch):
    class Refused(FakeBackend):
        last_error = ("The API key was refused (expired or revoked) – connect a new "
                      "one in Settings.")

        def balance(self):
            return None
    monkeypatch.setattr(serve_mod, "build_send_backend", lambda *a, **k: Refused())
    _, review = client.post("/review", _f(payout_csv=_PAYOUT))
    _, page = client.post("/send", _send_form_of(review))
    assert "Couldn&#x27;t read your wallet balance. The API key was refused" in page
    assert '<a href="/settings">Settings</a>' in page and page.count("Nothing was sent.") == 1


def test_an_unexpected_stop_is_one_plain_line(client, monkeypatch):
    class Boom(FakeBackend):
        def balance(self):
            raise RuntimeError("kaboom secret detail")
    monkeypatch.setattr(serve_mod, "build_send_backend", lambda *a, **k: Boom())
    _, review = client.post("/review", _f(payout_csv=_PAYOUT))
    _, page = client.post("/send", _send_form_of(review))
    assert "The run stopped unexpectedly. Check your wallet before sending again." in page
    assert "kaboom" not in page and "fail closed" not in page


def test_runner_preflight_words_are_plain():
    rows_text = _PAYOUT
    for be, kind in ((FakeBackend(balance_sats=1), "low"), (FakeBackend(balance_sats=None),
                                                           "no-balance")):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            rows = read_payouts(_write(Path(d), rows_text))
            with pytest.raises(PreflightError) as exc:
                run_batch(rows, be, Path(d) / "r.results.csv", fee_buffer=0, confirm=True)
        msg = str(exc.value)
        assert exc.value.kind == kind and "Nothing was sent" in msg
        assert "fail closed" not in msg and "refusing" not in msg


# =========================================================================== #
# 3. Failed rows: the reason on Review, Resume first, "Fix failed rows".       #
# =========================================================================== #
_RUN_PAYOUT = _canon(("a@blink.sv", 21, "first", f"{_PID}-1"),
                     ("b@blink.sv", 22, "second", f"{_PID}-2"),
                     ("typo@blinksv", 23, "third", f"{_PID}-3"),
                     ("d@blink.sv", 24, "fourth", f"{_PID}-4"),
                     ("e@blink.sv", 25, "fifth", f"{_PID}-5"),
                     ("f@blink.sv", 26, "sixth", f"{_PID}-6"))
_RUN_RESULTS = (
    "address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\r\n"
    f"a@blink.sv,21,first,{_PID}-1,paid,tx-a,0,2026-11-25T20:30:00Z,\r\n"
    f"b@blink.sv,22,second,{_PID}-2,unknown,,,,timed out\r\n"
    f"typo@blinksv,23,third,{_PID}-3,failed,,,,resolve failed: http 404\r\n"
    f"d@blink.sv,24,fourth,{_PID}-4,,,,,\r\n"
    f"e@blink.sv,25,fifth,{_PID}-5,skipped,,,,unresolvable address: no such host\r\n"
    f"f@blink.sv,26,sixth,{_PID}-6,sending,,,,\r\n")
FIX_ROWS = [(3, f"{_PID}-3", "typo@blinksv", 23), (5, f"{_PID}-5", "e@blink.sv", 25)]


def _backdate(p, seconds=3600):
    old = time.time() - seconds
    os.utime(p, (old, old))


@pytest.fixture
def failed_run(tmp_path):
    cfg, kf = _connect(tmp_path)
    rp = runs.results_path_for_payout(cfg, _RUN_PAYOUT)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_bytes(_RUN_RESULTS.encode("utf-8"))
    _backdate(rp)
    rid = rp.name[len("kesa-run-"):-len(".results.csv")]
    return cfg, kf, rp, rid


def _statuses(rp):
    return {r.row.row_id: r.status for r in load_results(rp).values()}


def _fix_form(rid, rows=FIX_ROWS):
    return {"run_id": [rid], "row": [str(r[0]) for r in rows], "row_id": [r[1] for r in rows],
            "address": [r[2] for r in rows], "amount": [str(r[3]) for r in rows]}


def _fix(cfg, rid, rows=FIX_ROWS, mgr=None):
    return handle_fix(_fix_form(rid, rows), cfg, {}, mgr or RunManager(synchronous=True))


def test_review_keeps_the_last_failure_reason_on_retry_rows(failed_run):
    cfg, kf, _, rid = failed_run
    page = _fresh_review(cfg, kf, _RUN_PAYOUT)
    assert '<span class="why">resolve failed: http 404</span>' in page
    assert '<span class="why">unresolvable address: no such host</span>' in page
    # The report's words for them (a resume sends them again).
    assert page.count('<span class="st failed"><span class="dot"></span>Failed</span>') == 1
    assert page.count('<span class="st skipped"><span class="dot"></span>Skipped</span>') == 1
    assert f'<a href="/fix/{rid}">Fix failed rows</a>' in page


def test_report_makes_resume_the_main_button_and_offers_the_fix(client):
    rp = runs.results_path_for_payout(client.cfg, _RUN_PAYOUT)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_bytes(_RUN_RESULTS.encode("utf-8"))
    rid = rp.name[len("kesa-run-"):-len(".results.csv")]
    page = client.get(f"/report/{rid}")
    acts = re.search(r'<div class="acts">(.*?)</div>', page, re.S).group(1)
    assert acts.index('class="btn" type="submit">Resume this run') < acts.index("Download")
    assert f'<a href="/fix/{rid}">Fix failed rows</a>' in acts


def test_fix_page_lists_only_definitely_unsent_rows(failed_run):
    cfg, _, _, rid = failed_run
    status, page = handle_fix_get(cfg, rid, {}, RunManager(synchronous=True))
    assert status == 200 and "<h1>Fix failed rows</h1>" in page
    assert "typo@blinksv" in page and "e@blink.sv" in page
    assert "d@blink.sv" in page                  # never attempted: movable (17 Dec 2026)
    for other in ("a@blink.sv", "b@blink.sv", "f@blink.sv"):
        assert other not in page                 # paid, held, sending: never moved
    assert "This run won&rsquo;t pay them." in page


def test_fix_moves_the_rows_and_opens_them_as_a_new_payout(failed_run):
    cfg, _, rp, rid = failed_run
    before = _statuses(rp)
    r, where = _fix(cfg, rid)
    assert r == "redirect" and where.startswith("/build?draft=p-")
    new_pid = where.split("=", 1)[1]
    after = _statuses(rp)
    assert after[f"{_PID}-3"] == after[f"{_PID}-5"] == STATUS_MOVED
    assert {k: v for k, v in after.items() if k not in (f"{_PID}-3", f"{_PID}-5")} == \
        {k: v for k, v in before.items() if k not in (f"{_PID}-3", f"{_PID}-5")}
    note = load_results(rp)[f"{_PID}-3"].error
    assert note.startswith(f"moved to payout {new_pid} ") and "was failed: resolve failed" in note
    draft = load_draft(cfg, new_pid)
    assert draft.builder["payout_id"] == new_pid
    roster = draft.builder["roster"]
    assert "typo@blinksv" in roster and "e@blink.sv" in roster
    assert "a@blink.sv" not in roster and "b@blink.sv" not in roster
    # The builder opens it with the id; building stamps exactly that id.
    page = serve_mod.render_draft_continue(cfg, new_pid, {})
    assert f'name="payout_id" value="{new_pid}"' in page and "typo@blinksv" in page
    fixed = roster.replace("typo@blinksv", "typo@blink.sv")
    lines, csv_text = serve_mod.build_payout_from_form(
        {"roster": [fixed], "mode": ["payroll"], "payout_id": [new_pid]}, {})
    assert [l.row_id for l in lines] == [f"{new_pid}-3", f"{new_pid}-5"]
    assert [l.address for l in lines] == ["typo@blink.sv", "e@blink.sv"]


def _resume(cfg, kf, payout=_RUN_PAYOUT, be=None):
    """Resume a payout through Review -> send. Returns the backend used."""
    be = be or FakeBackend()
    page = _fresh_review(cfg, kf, payout)
    if 'action="/send"' not in page:
        return be
    r, _ = handle_send(_send_form_of(page), cfg, kf, {"fee_buffer": 0},
                       RunManager(synchronous=True), backend_builder=lambda *a, **k: be)
    assert r == "redirect"
    return be


def _send_new_payout(cfg, kf, new_pid, roster):
    roster = roster.replace("typo@blinksv", "typo@blink.sv")      # the fix itself
    lines, csv_text = serve_mod.build_payout_from_form(
        {"roster": [roster], "mode": ["payroll"], "payout_id": [new_pid]}, {})
    be = FakeBackend()
    _, page = handle_review(_f(payout_csv=csv_text), cfg, kf, {"fee_buffer": 0})
    assert "Unfinished run" not in page and 'action="/send"' in page
    r, _ = handle_send(_send_form_of(page), cfg, kf, {"fee_buffer": 0},
                       RunManager(synchronous=True), backend_builder=lambda *a, **k: be)
    assert r == "redirect"
    return be


def test_double_pay_route_original_resumed_after_the_move(failed_run):
    cfg, kf, rp, rid = failed_run
    _fix(cfg, rid)
    be = _resume(cfg, kf)
    # Only the never-attempted row goes out; moved rows never; held never.
    assert [c["address"] for c in be.pay_calls] == ["d@blink.sv"]
    st = _statuses(rp)
    assert st[f"{_PID}-3"] == st[f"{_PID}-5"] == STATUS_MOVED


def test_double_pay_route_new_payout_first_then_the_original(failed_run):
    cfg, kf, rp, rid = failed_run
    _, where = _fix(cfg, rid)
    new_pid = where.split("=", 1)[1]
    roster = load_draft(cfg, new_pid).builder["roster"]
    new_be = _send_new_payout(cfg, kf, new_pid, roster)
    assert sorted(c["address"] for c in new_be.pay_calls) == ["e@blink.sv", "typo@blink.sv"]
    old_be = _resume(cfg, kf)
    assert "typo@blinksv" not in [c["address"] for c in old_be.pay_calls]
    assert [c["address"] for c in old_be.pay_calls] == ["d@blink.sv"]
    assert "e@blink.sv" not in [c["address"] for c in old_be.pay_calls]


def test_double_pay_route_original_first_then_the_new_payout(failed_run):
    cfg, kf, rp, rid = failed_run
    _, where = _fix(cfg, rid)
    new_pid = where.split("=", 1)[1]
    old_be = _resume(cfg, kf)
    assert [c["address"] for c in old_be.pay_calls] == ["d@blink.sv"]
    new_be = _send_new_payout(cfg, kf, new_pid, load_draft(cfg, new_pid).builder["roster"])
    assert sorted(c["address"] for c in new_be.pay_calls) == ["e@blink.sv", "typo@blink.sv"]


def test_double_pay_route_resume_before_the_fix_refuses_a_stale_fix_page(failed_run):
    cfg, kf, rp, rid = failed_run
    _, fix_page = handle_fix_get(cfg, rid, {}, RunManager(synchronous=True))
    _resume(cfg, kf)                                  # pays d, e and the typo row
    before = rp.read_bytes()
    _backdate(rp)
    status, page = _fix(cfg, rid)                     # the stale confirm page
    assert status == 200 and "Nothing changed" in page
    assert rp.read_bytes() == before                  # nothing moved; no new payout
    assert not (cfg.parent / "drafts").exists() or not any(
        (cfg.parent / "drafts").glob("p-*.json"))


def test_double_pay_route_stale_review_tab_of_the_original(failed_run):
    cfg, kf, rp, rid = failed_run
    stale = _send_form_of(_fresh_review(cfg, kf, _RUN_PAYOUT))   # shows 3 to pay
    _fix(cfg, rid)
    status, page = handle_send(stale, cfg, kf, {"fee_buffer": 0},
                               RunManager(synchronous=True), backend_builder=_tripwire)
    assert status == 200 and "changed since you reviewed it" in page
    assert _sends(page) == (1, 24)                    # the fresh Review: only d left
    # And the runner refuses it too, under the run lock (another tab's /send).
    rows = read_payouts(_write(rp.parent, _RUN_PAYOUT, "x.csv"))
    with pytest.raises(PreflightError):
        run_batch(rows, FakeBackend(), rp, fee_buffer=0, confirm=True,
                  expect_state=stale["review_state"][0])


def test_double_pay_route_two_tabs_fixing_the_same_rows(failed_run):
    cfg, _, rp, rid = failed_run
    r1, _ = _fix(cfg, rid)
    assert r1 == "redirect"
    after = rp.read_bytes()
    status, page = _fix(cfg, rid)
    assert status == 200 and "Nothing changed" in page and rp.read_bytes() == after


def test_fix_refuses_paid_or_held_rows_all_or_nothing(failed_run):
    # A never-attempted row is movable since 17 Dec 2026 (a stopped run's rows).
    cfg, _, rp, rid = failed_run
    before = rp.read_bytes()
    for extra in ((1, f"{_PID}-1", "a@blink.sv", 21),      # paid
                  (2, f"{_PID}-2", "b@blink.sv", 22),      # held (unknown)
                  (6, f"{_PID}-6", "f@blink.sv", 26)):     # held (sending)
        status, page = _fix(cfg, rid, FIX_ROWS + [extra])
        assert status == 200 and "Nothing changed" in page
        assert rp.read_bytes() == before
    # A row that doesn't match what was shown.
    status, page = _fix(cfg, rid, [(3, f"{_PID}-3", "other@blink.sv", 23)])
    assert "does not match" in page and rp.read_bytes() == before


def test_fix_refused_while_a_run_is_in_flight(failed_run):
    cfg, _, rp, rid = failed_run
    mgr = RunManager(synchronous=True)
    with mgr.exclusive() as free:                      # the lock a run holds
        assert free
        status, page = _fix(cfg, rid, mgr=mgr)
    assert status == 200 and "in progress" in page
    assert _statuses(rp)[f"{_PID}-3"] == "failed"


def test_refusal_pages_never_open_a_file_while_a_run_is_in_flight(failed_run, monkeypatch):
    cfg, kf, rp, rid = failed_run
    mgr = RunManager(synchronous=True)
    assert mgr._lock.acquire(blocking=False)            # as a real run holds it
    mgr.state, mgr.results_path = "running", rp
    monkeypatch.setattr(held_mod, "_read_bytes",
                        lambda p: pytest.fail("a file was read while a run is in flight"))
    status, page = _fix(cfg, rid, mgr=mgr)
    assert status == 200 and "in progress" in page
    form = {"run_id": [rid], "row": ["2"], "row_id": [f"{_PID}-2"], "address": ["b@blink.sv"],
            "amount": ["22"], "outcome": ["sent"]}                 # no tick
    status, page = serve_mod.handle_resolve(form, cfg, kf, {}, mgr)
    assert status == 200 and "Tick the box" in page


def test_runner_never_pays_or_overwrites_a_moved_row(tmp_path):
    rows = read_payouts(_write(tmp_path, _RUN_PAYOUT))
    rp = tmp_path / "r.results.csv"
    rp.write_text(_RUN_RESULTS.replace(f"{_PID}-3,failed,,,,resolve failed: http 404",
                                       f"{_PID}-3,moved,,,,moved to payout p-x"),
                  encoding="utf-8")
    # Even when the address check would call it invalid, or the review excludes it.
    be = FakeBackend(resolves={"typo@blinksv": ResolveResult(ok=False, detail="nope")})
    run_batch(rows, be, rp, fee_buffer=0, confirm=True, exclude={f"{_PID}-3": "bad"})
    assert "typo@blinksv" not in [c["address"] for c in be.pay_calls]
    rec = load_results(rp)[f"{_PID}-3"]
    assert (rec.status, rec.error) == ("moved", "moved to payout p-x")
    plan = build_plan(rows, None, prior=load_results(rp), resolve=False)
    assert len(plan.moved) == 1 and all(it.row.row_id != f"{_PID}-3" for it in plan.to_pay)


def test_a_fully_moved_run_is_finished_for_the_repeat_check(tmp_path):
    cfg, kf = _connect(tmp_path)
    payout = _canon(("x@blink.sv", 30, "", f"{_PID}-1"), ("y@blink.sv", 31, "", f"{_PID}-2"))
    rp = runs.results_path_for_payout(cfg, payout)
    rp.parent.mkdir(parents=True)
    rp.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\r\n"
                  f"x@blink.sv,30,,{_PID}-1,failed,,,,no route\r\n"
                  f"y@blink.sv,31,,{_PID}-2,failed,,,,no route\r\n", encoding="utf-8")
    _backdate(rp)
    rid = rp.name[len("kesa-run-"):-len(".results.csv")]
    _, where = handle_fix(_fix_form(rid, [(1, f"{_PID}-1", "x@blink.sv", 30),
                                          (2, f"{_PID}-2", "y@blink.sv", 31)]),
                          cfg, {}, RunManager(synchronous=True))
    new_pid = where.split("=", 1)[1]
    be = _send_new_payout(cfg, kf, new_pid, load_draft(cfg, new_pid).builder["roster"])
    assert len(be.pay_calls) == 2
    # The original: nothing to send, its rows shown as moved.
    page = _fresh_review(cfg, kf, payout)
    assert "Nothing to send." in page and "2 moved" in page and 'action="/send"' not in page


def test_report_shows_moved_rows_and_no_fix_once_none_are_left(client):
    rp = runs.results_path_for_payout(client.cfg, _RUN_PAYOUT)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_bytes(_RUN_RESULTS.encode("utf-8"))
    _backdate(rp)
    rid = rp.name[len("kesa-run-"):-len(".results.csv")]
    # The failed and skipped rows, and the one never attempted (movable since
    # 17 Dec 2026): then none is left to fix.
    url, page = client.post("/fix", _fix_form(rid, FIX_ROWS + [(4, f"{_PID}-4", "d@blink.sv", 24)]))
    assert "/build" in url and "typo@blinksv" in page        # the builder, with the rows
    report = client.get(f"/report/{rid}")
    assert report.count(">Moved</span>") == 3 and "moved to payout p-" in report
    assert "Fix failed rows" not in report


# =========================================================================== #
# 4. Settling a held row.                                                     #
# =========================================================================== #
def test_runner_records_when_each_send_started(tmp_path):
    rows = read_payouts(_write(tmp_path, _PAYOUT))
    rp = tmp_path / "r.results.csv"
    be = FakeBackend(pays={"a@blink.sv": PayResult(outcome=Outcome.UNKNOWN, error="timeout")})
    t0 = datetime.now(timezone.utc).replace(microsecond=0)
    run_batch(rows, be, rp, fee_buffer=0, confirm=True, resolve=False)
    for rec in load_results(rp).values():
        when = held_mod.parse_utc(rec.attempted_at)
        assert when is not None and t0 <= when <= datetime.now(timezone.utc)


_HELD_PAYOUT = _canon(("a@blink.sv", 21, "", f"{_PID}-1"), ("b@blink.sv", 22, "", f"{_PID}-2"))


@pytest.fixture
def held_run(tmp_path):
    cfg, kf = _connect(tmp_path)
    rp = runs.results_path_for_payout(cfg, _HELD_PAYOUT)
    rp.parent.mkdir(parents=True)
    rp.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error,"
                  "payment_hash,invoice_expires_at,attempted_at\r\n"
                  f"a@blink.sv,21,,{_PID}-1,sending,,,,,{H1},2026-11-24T18:41:00Z,"
                  "2026-11-24T18:31:00Z\r\n"
                  f"b@blink.sv,22,,{_PID}-2,unknown,,,,timed out,,,\r\n", encoding="utf-8")
    t = datetime(2026, 11, 24, 18, 32, tzinfo=timezone.utc).timestamp()
    os.utime(rp, (t, t))
    return cfg, kf, rp, rp.name[len("kesa-run-"):-len(".results.csv")]


def test_held_pages_say_when_it_was_tried_in_plain_words(held_run):
    cfg, _, _, rid = held_run
    _, page = serve_mod.handle_resolve_get(cfg, rid, "1", "sent", {}, RunManager())
    tried = "Tried " + timefmt.stamp(datetime(2026, 11, 24, 18, 31, tzinfo=timezone.utc))
    assert tried in page and "The run stopped while sending it." in page
    assert ">sending<" not in page and "&middot; sending" not in page
    _, page = serve_mod.handle_check_get(cfg, rid, "1", {}, RunManager())
    assert tried in page
    # A row from before try times were recorded: the file's last write bounds it.
    _, page = serve_mod.handle_resolve_get(cfg, rid, "2", "not-sent", {}, RunManager())
    assert "Tried before " + timefmt.stamp(datetime(2026, 11, 24, 18, 32, tzinfo=timezone.utc)) in page
    assert "No clear answer from the wallet." in page and "timed out" in page


def test_check_with_blink_leads_and_answering_by_hand_is_tucked_away(held_run):
    cfg, kf, _, rid = held_run
    with_hash = serve_mod._held_actions(rid, 1, check=True)
    assert with_hash.index("Check with Blink") < with_hash.index("<details>")
    assert "<summary>Answer yourself</summary>" in with_hash
    assert with_hash.index("<details>") < with_hash.index("It went out")
    without = serve_mod._held_actions(rid, 2, check=False)
    assert "<details>" not in without and "Checked your wallet?" in without
    page = _fresh_review(cfg, kf, _HELD_PAYOUT)
    assert "<summary>Answer yourself</summary>" in page


# =========================================================================== #
# 5. Password minimum (CLI side; the app side is in test_serve.py).           #
# =========================================================================== #
def test_cli_key_set_and_rotate_need_12_characters(tmp_path, monkeypatch, capsys):
    from kesa import cli
    kf = tmp_path / "k.enc"
    monkeypatch.chdir(tmp_path)
    answers = iter(["blink_x", "short", "short"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: next(answers))
    monkeypatch.setattr("builtins.input", lambda prompt="": "w1")      # the wallet ID
    monkeypatch.setattr(cli, "build_backend",
                        lambda c: pytest.fail("no Blink check on a short password"))
    assert cli.main(["key", "set", "--key-file", str(kf)]) == 2
    assert not kf.exists() and "12 characters" in capsys.readouterr().err
    from kesa.keystore import write_keyfile
    write_keyfile(kf, "blink_x", "old")                 # an existing short-password key
    answers = iter(["old", "tiny", "tiny"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: next(answers))
    assert cli.main(["key", "rotate", "--key-file", str(kf)]) == 2
    from kesa.keystore import read_keyfile
    assert read_keyfile(kf, "old") == "blink_x"         # unchanged, still unlocks


# =========================================================================== #
# Audit findings (round 4a security audit), each reproduced then closed.      #
# =========================================================================== #
def _three():
    from kesa.models import PayoutRow
    return [PayoutRow("a@x.test", 21, "m", f"{_PID}-1", 1),
            PayoutRow("b@x.test", 22, "m", f"{_PID}-2", 2),
            PayoutRow("c@x.test", 23, "m", f"{_PID}-3", 3)]


def test_audit_m1_a_move_during_a_run_is_refused_by_the_lock(tmp_path):
    # Another writer (here: a move) while a run holds the file is refused at
    # once; the run carries on with its own view, nothing is paid twice.
    rows, res = _three(), tmp_path / "r.results.csv"
    run_batch(rows, FakeBackend(pays={"b@x.test": PayResult(outcome=Outcome.FAILURE,
                                                             error="nope")}),
              res, fee_buffer=0, confirm=True, report=False)
    _backdate(res, 30 * 60)
    refused = []

    class Racing(FakeBackend):
        def resolve(self, address):
            if not refused:
                with pytest.raises(held_mod.HeldError, match="another Kesa"):
                    held_mod.move_rows(res, [(2, f"{_PID}-2", "b@x.test", 22)],
                                       payout_id="p-20261126-1000-wxyz")
                refused.append(1)
            return super().resolve(address)
    cli = Racing()
    run_batch(rows, cli, res, fee_buffer=0, confirm=True, report=False)
    assert refused and [c["address"] for c in cli.pay_calls] == ["b@x.test"]
    assert load_results(res)[f"{_PID}-2"].status == "paid"


def test_audit_m1_another_writer_mid_run_stops_before_the_next_send(tmp_path):
    from kesa.runner import ResultsChangedError
    rows, res = _three(), tmp_path / "r.results.csv"

    class Meddler(FakeBackend):
        def pay(self, address, amount_sats, memo="", known_tx_ids=frozenset()):
            out = super().pay(address, amount_sats, memo, known_tx_ids)
            if address == "a@x.test":              # someone else writes the file
                res.write_bytes(res.read_bytes() + b"\r\n")
            return out
    be = Meddler()
    with pytest.raises(ResultsChangedError):
        run_batch(rows, be, res, fee_buffer=0, confirm=True, report=False)
    assert [c["address"] for c in be.pay_calls] == ["a@x.test"]


def test_audit_m2_an_edited_reimport_still_warns_after_a_move(tmp_path):
    from kesa.models import PayoutRow
    cfg = tmp_path / "kesa.toml"
    p1 = serve_mod.payout_rows_to_csv([PayoutRow("a@x.test", 21, "m", f"{_PID}-1"),
                                       PayoutRow("b@x.test", 22, "m", f"{_PID}-2")])
    path = runs.results_path_for_payout(cfg, p1)
    path.parent.mkdir()
    run_batch(serve_mod._rows_from_csv_text(p1),
              FakeBackend(pays={"b@x.test": PayResult(outcome=Outcome.FAILURE)}),
              path, fee_buffer=0, confirm=True, report=False)
    pid2 = "p-20261126-0900-qrst"
    p2 = serve_mod.payout_rows_to_csv([PayoutRow("a@x.test", 21, "m", f"{pid2}-1"),
                                       PayoutRow("b2@x.test", 22, "m", f"{pid2}-2")])
    r2 = serve_mod._rows_from_csv_text(p2)
    held_mod.move_rows(path, [(2, f"{_PID}-2", "b@x.test", 22)],
                       payout_id="p-20261126-1000-wxyz")
    found = runs.find_repeat(cfg, p2, r2)
    assert found and found["kind"] == "overlap" and found["count"] == 1


def test_audit_l3_an_unrecognised_status_is_never_paid(tmp_path):
    rows, res = _three(), tmp_path / "r.results.csv"
    res.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\r\n"
                   f"a@x.test,21,m,{_PID}-1,PAID,,,,\r\n"
                   f"b@x.test,22,m,{_PID}-2,reversed,,,,\r\n"
                   f"c@x.test,23,m,{_PID}-3,,,,,\r\n", encoding="utf-8")
    plan = build_plan(rows, None, prior=load_results(res), resolve=False)
    assert [it.row.address for it in plan.to_pay] == ["c@x.test"]
    be = FakeBackend()
    run_batch(rows, be, res, fee_buffer=0, confirm=True, report=False)
    assert [c["address"] for c in be.pay_calls] == ["c@x.test"]
    st = {r.row.row_id: r.status for r in load_results(res).values()}
    assert st[f"{_PID}-1"] == "PAID" and st[f"{_PID}-2"] == "reversed"


# =========================================================================== #
# Code review findings (round 4a), each reproduced then closed.               #
# =========================================================================== #
def test_review_m1_fix_then_settle_a_held_row_needs_no_quiet_wait(tmp_path):
    # A run this process just finished: fix its failed row, then answer its held
    # row by hand at once (the natural order) - no 20-minute wait.
    cfg, kf = _connect(tmp_path)
    payout = _canon(("a@blink.sv", 21, "", f"{_PID}-1"), ("b@blink.sv", 22, "", f"{_PID}-2"))
    rp = runs.results_path_for_payout(cfg, payout)
    mgr = RunManager(synchronous=True)
    be = FakeBackend(pays={"a@blink.sv": PayResult(outcome=Outcome.FAILURE, error="404"),
                           "b@blink.sv": PayResult(outcome=Outcome.UNKNOWN, error="timeout")})
    mgr.start(serve_mod._rows_from_csv_text(payout), be, rp, fee_buffer=0, input_name="p")
    assert mgr.state == "done"
    rid = rp.name[len("kesa-run-"):-len(".results.csv")]
    r, _ = handle_fix(_fix_form(rid, [(1, f"{_PID}-1", "a@blink.sv", 21)]), cfg, {}, mgr)
    assert r == "redirect"
    form = {"run_id": [rid], "row": ["2"], "row_id": [f"{_PID}-2"], "address": ["b@blink.sv"],
            "amount": ["22"], "outcome": ["sent"], "confirm": ["checked"]}
    r, _ = serve_mod.handle_resolve(form, cfg, kf, {}, mgr)
    assert r == "redirect" and _statuses(rp)[f"{_PID}-2"] == "paid"


def test_review_m2_paid_and_moved_is_already_paid_on_review(failed_run):
    cfg, kf, rp, rid = failed_run
    rp.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\r\n"
                  + "".join(f"{a},{n},{m},{i},paid,tx{j},0,2026-11-25T20:30:00Z,\r\n"
                            for j, (a, n, m, i) in enumerate(
                                [("a@blink.sv", 21, "first", f"{_PID}-1"),
                                 ("b@blink.sv", 22, "second", f"{_PID}-2"),
                                 ("d@blink.sv", 24, "fourth", f"{_PID}-4"),
                                 ("f@blink.sv", 26, "sixth", f"{_PID}-6")]))
                  + f"typo@blinksv,23,third,{_PID}-3,moved,,,,moved to payout p-x\r\n"
                  + f"e@blink.sv,25,fifth,{_PID}-5,moved,,,,moved to payout p-x\r\n",
                  encoding="utf-8")
    page = _fresh_review(cfg, kf, _RUN_PAYOUT)
    # Nothing left to send; not offered again while a row is moved (can_pay_again).
    assert "Already paid" in page and "Pay these people again" not in page
    assert 'action="/send"' not in page


def test_review_l4_check_addresses_skips_rows_already_settled(failed_run, monkeypatch):
    # Only the held rows are open, and the paid row's address now fails the
    # lookup: the check must not count it, and Review stays reachable.
    cfg, kf, rp, rid = failed_run
    page = _checked_review(cfg, kf, _RUN_PAYOUT, monkeypatch, bad=("a@blink.sv",))
    assert "failed –" not in page and "All addresses valid" in page
    assert 'name="checked"' not in page                     # nothing excluded
    assert 'action="/send"' in page                         # the send is still offered


def test_review_l5_a_sent_payout_with_nothing_payable_says_so(tmp_path, monkeypatch):
    cfg, kf = _connect(tmp_path)
    payout = _canon(("x@blink.sv", 30, "", f"{_PID}-1"))
    rp = runs.results_path_for_payout(cfg, payout)
    rp.parent.mkdir()
    rp.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\r\n"
                  f"x@blink.sv,30,,{_PID}-1,failed,,,,no route\r\n", encoding="utf-8")
    page = _checked_review(cfg, kf, payout, monkeypatch, bad=("x@blink.sv",))
    assert 'action="/send"' not in page and "Nothing to send." in page


def test_lock_a_second_run_of_the_same_file_is_refused_mid_pay(tmp_path):
    # While this run pays row 1, another run of the same file (the CLI, a second
    # window) is refused before it reads or sends anything.
    rows, res = _three(), tmp_path / "r.results.csv"
    other, refused = FakeBackend(), []

    class Slow(FakeBackend):
        def pay(self, address, amount_sats, memo="", known_tx_ids=frozenset()):
            if address == "a@x.test":
                with pytest.raises(PreflightError, match="another Kesa") as exc:
                    run_batch(rows, other, res, fee_buffer=0, confirm=True, report=False)
                refused.append(exc.value.kind)
            return super().pay(address, amount_sats, memo, known_tx_ids)
    be = Slow()
    run_batch(rows, be, res, fee_buffer=0, confirm=True, report=False)
    assert refused == ["locked"] and other.pay_calls == []
    assert len(be.pay_calls) == 3
    assert {r.status for r in load_results(res).values()} == {"paid"}


def test_audit_recheck_an_unmatched_row_goes_to_a_side_file(tmp_path):
    from kesa.runner import ResultsChangedError
    rows, res = _three(), tmp_path / "r.results.csv"

    class Replacer(FakeBackend):
        def pay(self, address, amount_sats, memo="", known_tx_ids=frozenset()):
            res.write_text("address,amount_sats,memo,id,status\r\nz@x.test,9,,z-1,paid\r\n",
                           encoding="utf-8")            # someone replaced the file
            return super().pay(address, amount_sats, memo, known_tx_ids)
    with pytest.raises(ResultsChangedError):
        run_batch(rows, Replacer(), res, fee_buffer=0, confirm=True, report=False)
    side = load_results(res.with_name(res.name + ".unmerged.csv"))
    assert side[f"{_PID}-1"].status == "paid"          # the payment is not lost
    assert list(load_results(res)) == ["z-1"]          # the other file is untouched


def test_audit_recheck_an_unknown_status_with_changed_input_is_kept(tmp_path):
    from kesa.csv_io import ResultRecord, write_results
    from kesa.models import PayoutRow
    rows, res = _three(), tmp_path / "r.results.csv"
    recs = [ResultRecord(row=r, status="paid") for r in rows]
    recs[1].status = "archived"
    write_results(res, recs)
    changed = [rows[0], PayoutRow("b2@x.test", 22, "m", rows[1].row_id, 2), rows[2]]
    for _ in range(2):
        be = FakeBackend()
        with pytest.raises(PreflightError):          # a changed row: refused outright
            run_batch(changed, be, res, fee_buffer=0, confirm=True, report=False)
        assert be.pay_calls == []
    assert load_results(res)[f"{_PID}-2"].status == "archived"


def test_an_empty_memo_shows_a_dash_on_review(tmp_path):
    cfg, kf = _connect(tmp_path)
    page = _fresh_review(cfg, kf, _canon(("a@blink.sv", 21, "", f"{_PID}-1")))
    assert '<td class="memo muted">–</td>' in page


def test_audit_final_merge_never_overwrites_a_row_the_other_writer_recorded(tmp_path):
    # A lock-less writer (an old Kesa, a hand edit) records row 2 as paid while
    # this run fetches its invoice; this run's "failed" must not replace it. It
    # goes to the side file, which then blocks every run until dealt with.
    from kesa import runlock
    from kesa.csv_io import write_results
    from kesa.runner import ResultsChangedError
    rows, res = _three(), tmp_path / "r.results.csv"

    class Slow(FakeBackend):
        def prepare(self, address, amount, memo=""):
            if address == "b@x.test":
                recs = list(load_results(res).values())
                recs[1].status, recs[2].status = "paid", "paid"
                write_results(res, recs)                     # no lock: an old writer
                return None, "invoice fetch timed out"
            return PreparedPayment(bolt11="ln", payment_hash=address[0] * 64), ""

        def pay_prepared(self, prepared, address, amount, known_tx_ids=frozenset()):
            return PayResult(outcome=Outcome.SUCCESS, tx_id="tx-" + address, fee_sats=0)
    with pytest.raises(ResultsChangedError) as exc:
        run_batch(rows, Slow(), res, fee_buffer=0, confirm=True, report=False)
    side = runlock.unmerged_path(res)
    assert exc.value.side_file == side and str(side) in str(exc.value)
    assert load_results(res)[f"{_PID}-2"].status == "paid"           # kept
    assert load_results(side)[f"{_PID}-2"].status == "failed"         # ours, set aside
    again = FakeBackend()
    with pytest.raises(PreflightError) as refused:                    # fail closed
        run_batch(rows, again, res, fee_buffer=0, confirm=True, report=False)
    assert refused.value.kind == "unmerged" and str(side) in str(refused.value)
    assert again.pay_calls == []


def test_merge_fix_page_says_it_replaces_a_saved_payout(failed_run):
    cfg, _, _, rid = failed_run
    serve_mod.save_draft_quietly(cfg, step="builder",
                                 builder={"roster": "address,amount_sats" + chr(10) + "x@blink.sv,5" + chr(10),
                                          "mode": "payroll"})
    _, page = handle_fix_get(cfg, rid, {}, RunManager(synchronous=True))
    assert "This replaces your saved payout" in page



# =========================================================================== #
# Cross-process lock, side file, exact bytes, blank lines (coordinator audit). #
# =========================================================================== #
_HOLDER = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from kesa import runlock
with runlock.results_lock(sys.argv[2]):
    print("locked", flush=True)
    time.sleep(60)
"""


def _hold_lock_in_another_process(tmp_path, res):
    import subprocess
    script = tmp_path / "holder.py"
    script.write_text(_HOLDER, encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-I", str(script),
                             str(Path(serve_mod.__file__).parents[1]), str(res)],
                            stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "locked"
    return proc


def test_lock_another_process_holding_the_file_refuses_run_settle_and_move(tmp_path):
    import sys as _sys  # noqa: F401
    rows, res = _three(), tmp_path / "r.results.csv"
    run_batch(rows, FakeBackend(pays={"b@x.test": PayResult(outcome=Outcome.FAILURE),
                                      "c@x.test": PayResult(outcome=Outcome.UNKNOWN)}),
              res, fee_buffer=0, confirm=True, report=False)
    _backdate(res, 30 * 60)
    before = res.read_bytes()
    proc = _hold_lock_in_another_process(tmp_path, res)
    try:
        be = FakeBackend()
        with pytest.raises(PreflightError) as exc:
            run_batch(rows, be, res, fee_buffer=0, confirm=True, report=False)
        assert exc.value.kind == "locked" and be.pay_calls == []
        with pytest.raises(held_mod.HeldError, match="another Kesa"):
            held_mod.mark_held_row(res, index=3, row_id=f"{_PID}-3", address="c@x.test",
                                   amount_sats=23, outcome="not-sent")
        with pytest.raises(held_mod.HeldError, match="another Kesa"):
            held_mod.move_rows(res, [(2, f"{_PID}-2", "b@x.test", 22)],
                               payout_id="p-20261126-1000-wxyz")
        assert res.read_bytes() == before
    finally:
        proc.kill()
        proc.wait(10)
    # The holder died without unlocking: its lock file stays, the lock doesn't.
    from kesa import runlock
    assert runlock.lock_path(res).exists()
    be = FakeBackend()
    run_batch(rows, be, res, fee_buffer=0, confirm=True, report=False)
    assert [c["address"] for c in be.pay_calls] == ["b@x.test"]       # c stays held


def test_lock_a_leftover_lock_file_never_blocks(tmp_path):
    from kesa import runlock
    rows, res = _three(), tmp_path / "r.results.csv"
    runlock.lock_path(res).write_text("left by a crash", encoding="utf-8")
    be = FakeBackend()
    run_batch(rows, be, res, fee_buffer=0, confirm=True, report=False)
    assert len(be.pay_calls) == 3


def test_lock_two_live_processes_never_both_send(tmp_path):
    # Two real processes start a run of the same file together: exactly one
    # sends; the other is refused before reading or sending anything.
    import subprocess
    res = tmp_path / "r.results.csv"
    inp = tmp_path / "in.csv"
    inp.write_text(_canon(*[(f"{x}@x.test", 10, "", f"{_PID}-{j}")
                            for j, x in enumerate("abc", 1)]), encoding="utf-8")
    script = tmp_path / "racer.py"
    script.write_text(r"""
import sys, time
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/tests")
from conftest import FakeBackend
from kesa.csv_io import read_payouts
from kesa.runner import run, PreflightError
class Slow(FakeBackend):
    def pay(self, *a, **k):
        time.sleep(0.3)
        return super().pay(*a, **k)
while time.time() < float(sys.argv[4]):
    time.sleep(0.005)
be = Slow()
try:
    run(read_payouts(sys.argv[2]), be, sys.argv[3], fee_buffer=0, confirm=True, report=False)
    print("sent", len(be.pay_calls), flush=True)
except PreflightError as exc:
    print("refused", exc.kind, len(be.pay_calls), flush=True)
""", encoding="utf-8")
    go = str(time.time() + 1.5)
    repo = str(Path(serve_mod.__file__).parents[1])
    procs = [subprocess.Popen([sys.executable, "-I", str(script), repo, str(inp), str(res), go],
                              stdout=subprocess.PIPE, text=True) for _ in range(2)]
    outs = sorted(p.communicate(timeout=60)[0].strip() for p in procs)
    assert outs == ["refused locked 0", "sent 3"]
    assert {r.status for r in load_results(res).values()} == {"paid"}


def test_side_file_blocks_settle_and_move_and_is_shown_in_the_app(tmp_path):
    from kesa import runlock
    from kesa.csv_io import write_results
    rows, res = _three(), tmp_path / "r.results.csv"
    run_batch(rows, FakeBackend(pays={"b@x.test": PayResult(outcome=Outcome.FAILURE),
                                      "c@x.test": PayResult(outcome=Outcome.UNKNOWN)}),
              res, fee_buffer=0, confirm=True, report=False)
    _backdate(res, 30 * 60)
    write_results(runlock.unmerged_path(res), list(load_results(res).values())[:1])
    before = res.read_bytes()
    for call in (lambda: held_mod.mark_held_row(res, index=3, row_id=f"{_PID}-3",
                                                address="c@x.test", amount_sats=23,
                                                outcome="sent"),
                 lambda: held_mod.move_rows(res, [(2, f"{_PID}-2", "b@x.test", 22)],
                                            payout_id="p-20261126-1000-wxyz")):
        with pytest.raises(held_mod.HeldError) as exc:
            call()
        assert str(runlock.unmerged_path(res)) in str(exc.value)
    assert res.read_bytes() == before
    # In the app, a run refused for it comes back to Review naming the file.
    mgr = RunManager(synchronous=True)
    mgr.start(rows, FakeBackend(), res, fee_buffer=0, input_name="x",
              review_form={"payout_csv": ["x"]})
    assert mgr.preflight is not None and str(runlock.unmerged_path(res)) in mgr.error_message


def test_app_names_the_side_file_when_a_run_had_to_write_one(tmp_path):
    from kesa import runlock
    from kesa.csv_io import write_results
    rows, res = _three(), tmp_path / "r.results.csv"

    class Clobber(FakeBackend):
        def pay(self, address, amount_sats, memo="", known_tx_ids=frozenset()):
            recs = list(load_results(res).values())
            recs[0].status = "failed"                     # an old, lock-less writer
            write_results(res, recs)
            return super().pay(address, amount_sats, memo, known_tx_ids)
    mgr = RunManager(synchronous=True)
    mgr.start(rows, Clobber(), res, fee_buffer=0, input_name="x")
    assert mgr.state == "error" and str(runlock.unmerged_path(res)) in mgr.error_message
    assert "unexpectedly" not in mgr.error_message


def test_write_results_returns_exactly_what_it_wrote(tmp_path):
    from kesa.csv_io import results_bytes, write_results
    rows, res = _three(), tmp_path / "r.results.csv"
    run_batch(rows, FakeBackend(), res, fee_buffer=0, confirm=True, report=False)
    recs = list(load_results(res).values())
    assert write_results(res, recs) == res.read_bytes() == results_bytes(recs)


def test_a_blank_line_in_an_id_less_csv_never_pays_a_row_twice(tmp_path):
    inp = tmp_path / "in.csv"
    inp.write_text("address,amount_sats\na@x.test,10\n,\nb@x.test,20\n", encoding="utf-8")
    rows = read_payouts(inp)
    assert [r.key() for r in rows] == ["#1", "#2"]
    res = tmp_path / "in.results.csv"
    first = FakeBackend()
    run_batch(rows, first, res, fee_buffer=0, confirm=True, report=False)
    assert len(first.pay_calls) == 2
    again = FakeBackend()
    run_batch(read_payouts(inp), again, res, fee_buffer=0, confirm=True, report=False)
    assert again.pay_calls == []



# =========================================================================== #
# Final security re-audit findings.                                           #
# =========================================================================== #
NL = "\n"


def _idless(tmp_path, lines, name="in.csv"):
    p = tmp_path / name
    p.write_text(NL.join(lines) + NL, encoding="utf-8")
    return read_payouts(p)


def test_reaudit_dropping_an_id_less_row_never_pays_another_twice(tmp_path):
    res = tmp_path / "in.results.csv"
    full = ["address,amount_sats", "a@x.test,10", "b@x.test,20", "c@x.test,30"]
    run_batch(_idless(tmp_path, full),
              FakeBackend(pays={"b@x.test": PayResult(outcome=Outcome.FAILURE)}),
              res, fee_buffer=0, confirm=True, report=False)
    before = res.read_bytes()
    dropped = _idless(tmp_path, ["address,amount_sats", "a@x.test,10", "c@x.test,30"],
                      "in2.csv")
    be = FakeBackend()
    with pytest.raises(PreflightError) as exc:
        run_batch(dropped, be, res, fee_buffer=0, confirm=True, report=False)
    assert exc.value.kind == "mismatch" and be.pay_calls == [] and res.read_bytes() == before


def test_reaudit_a_blank_line_inside_a_results_file_shifts_nothing(tmp_path):
    rows = _idless(tmp_path, ["address,amount_sats", "a@x.test,10", "b@x.test,20"])
    res = tmp_path / "in.results.csv"
    run_batch(rows, FakeBackend(), res, fee_buffer=0, confirm=True, report=False)
    lines = res.read_text(encoding="utf-8").splitlines()
    res.write_text("\r\n".join(lines[:2] + ["," * lines[0].count(",")] + lines[2:]) + "\r\n",
                   encoding="utf-8")                  # a hand edit left a blank row
    assert [r.row.key() for r in load_results(res).values()] == ["#1", "#2"]
    assert [r.index for r in held_mod.all_rows(res)] == [1, 2]
    be = FakeBackend()
    run_batch(rows, be, res, fee_buffer=0, confirm=True, report=False)
    assert be.pay_calls == []


def test_reaudit_an_id_that_looks_like_a_row_number_is_refused(tmp_path):
    from kesa.csv_io import CsvError
    with pytest.raises(CsvError) as exc:
        _idless(tmp_path, ["address,amount_sats,id", "a@x.test,10,", "b@x.test,20,#1"])
    text = str(exc.value) + " ".join(getattr(exc.value, "problems", None) or [])
    assert "looks like a row number" in text


def test_reaudit_a_merge_into_an_unreadable_file_goes_to_the_side_file(tmp_path):
    from kesa import runlock
    from kesa.runner import ResultsChangedError
    rows, res = _three(), tmp_path / "r.results.csv"

    class Excel(FakeBackend):
        def pay(self, address, amount_sats, memo="", known_tx_ids=frozenset()):
            res.write_bytes(res.read_bytes().replace(b",m,", b",caf\xe9,"))   # cp1252
            return super().pay(address, amount_sats, memo, known_tx_ids)
    with pytest.raises(ResultsChangedError) as exc:
        run_batch(rows, Excel(), res, fee_buffer=0, confirm=True, report=False)
    side = runlock.unmerged_path(res)
    assert exc.value.side_file == side and load_results(side)[f"{_PID}-1"].status == "paid"


def test_reaudit_review_shows_a_side_file_before_the_password(tmp_path):
    from kesa import runlock
    from kesa.csv_io import write_results
    cfg, kf = _connect(tmp_path)
    payout = _canon(("a@blink.sv", 21, "", f"{_PID}-1"))
    rp = runs.results_path_for_payout(cfg, payout)
    rp.parent.mkdir()
    rp.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\r\n"
                  f"a@blink.sv,21,,{_PID}-1,failed,,,,x\r\n", encoding="utf-8")
    write_results(runlock.unmerged_path(rp), list(load_results(rp).values()))
    page = _fresh_review(cfg, kf, payout)
    assert str(runlock.unmerged_path(rp)) in html.unescape(page)
    assert 'action="/send"' not in page
