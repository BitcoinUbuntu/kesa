"""Regression tests for the whole-path double-pay hunt (26 Nov 2026).

Each test pins one way Kesa could pay a row twice, pay more than a row asks,
or pay a row it shouldn't - found by the three whole-path audits, the chaos
test (``test_never_pay_twice.py``) or the earlier reproduction script - and
fails on the code before its fix. Mock backends only: no network, no key.
"""
from __future__ import annotations

import collections
import os
import time
from pathlib import Path

import pytest

from kesa import runs  # noqa: E402

import kesa.backends.base as base
from conftest import FakeBackend, reviewed, stand_in_key
from kesa import cli, runlock, runner
from kesa import serve as serve_mod
from kesa.backends.blink import BlinkBackend
from kesa.config import Config
from kesa.csv_io import CsvError, load_results, read_payouts, write_results
from kesa.models import (Outcome, PayResult, PreparedPayment, ResolveResult,
                         WalletStatus)
from kesa.runner import PreflightError
from kesa.serve import RunManager, handle_review, handle_send
from test_never_pay_twice import page_forms
from bolt11_fakes import make_invoice

IDS_ELSEWHERE_MESSAGE = "These rows are already in another run."
_PW = "a-password-1"
PREFS = {"fee_buffer": 0}
CANON = ("address,amount_sats,memo,id\r\n"
         "a@blink.sv,21,first,p-20261126-0900-abcd-1\r\n"
         "b@blink.sv,22,second,p-20261126-0900-abcd-2\r\n")
# The same payout as Excel in a comma-decimal locale saves it.
RESAVED = ("address;amount_sats;memo;id\r\n"
           "a@blink.sv;21;first;p-20261126-0900-abcd-1\r\n"
           "b@blink.sv;22;second;p-20261126-0900-abcd-2\r\n")


class Counting(FakeBackend):
    """A FakeBackend that counts every successful payment per address."""

    def __init__(self, counter, **kw):
        super().__init__(**kw)
        self.counter = counter

    def pay(self, address, amount_sats, memo="", known_tx_ids=frozenset()):
        res = super().pay(address, amount_sats, memo, known_tx_ids)
        if res.outcome is Outcome.SUCCESS:
            self.counter[address] += 1
        return res


@pytest.fixture
def app(tmp_path):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    cfg.write_text('wallet_id = "w1"\nbackend = "blink"\n', encoding="utf-8")
    kf.write_bytes(b"not used: the send backend is injected")
    return cfg, kf


def _send_page(cfg, kf, text, counter, **be_kw):
    """Review ``text``, then post the page's own send form, as a browser does."""
    _, page = handle_review({"payout_csv": [text]}, cfg, kf, PREFS)
    sends = [f for a, f in page_forms(page) if a == "/send"]
    if not sends:
        return None, page
    form = {**sends[0], "confirm": ["send"], "password": [_PW]}
    be = Counting(counter, **be_kw)
    res, out = handle_send(form, cfg, kf, PREFS, RunManager(synchronous=True),
                           backend_builder=lambda *a, **k: be)
    return res, out


# --------------------------------------------------------------------------- #
# 1. A re-saved copy of an app payout is the SAME payout (audits A1, B1).      #
# --------------------------------------------------------------------------- #
def test_resaved_copy_sent_first_then_the_original_pays_nobody_twice(app):
    cfg, kf = app
    paid = collections.Counter()
    res, _ = _send_page(cfg, kf, RESAVED, paid)
    assert res == "redirect" and paid == {"a@blink.sv": 1, "b@blink.sv": 1}
    # The draft / the original download: same results file, Already paid.
    assert runs.results_path_for_payout(cfg, CANON) == runs.results_path_for_payout(cfg, RESAVED)
    res, page = _send_page(cfg, kf, CANON, paid)
    assert res is None and "Already paid" in page
    assert paid == {"a@blink.sv": 1, "b@blink.sv": 1}


def test_reordered_and_requoted_copies_share_one_results_file(app):
    cfg, _ = app
    other = ('id,address,memo,amount_sats\n\n'
             '"p-20261126-0900-abcd-2","b@blink.sv","second","22"\n'
             ',,,\n'
             '"p-20261126-0900-abcd-1","a@blink.sv","first","21"\n\n')
    assert runs.results_path_for_payout(cfg, other) == runs.results_path_for_payout(cfg, CANON)
    # An id-less payout reordered is a different payout (keys are positions).
    a = "address,amount_sats\na@blink.sv,21\nb@blink.sv,22\n"
    b = "address,amount_sats\nb@blink.sv,22\na@blink.sv,21\n"
    assert runs.results_path_for_payout(cfg, a) != runs.results_path_for_payout(cfg, b)
    assert runs.results_path_for_payout(cfg, a) == runs.results_path_for_payout(
        cfg, "﻿address,amount_sats\r\na@blink.sv,21\r\n,\r\nb@blink.sv,22\r\n".lstrip("﻿"))


def test_an_edited_copy_of_a_sent_payout_is_refused(app):
    # Re-imported with one amount changed (its stamped ids already have a run).
    cfg, kf = app
    paid = collections.Counter()
    assert _send_page(cfg, kf, CANON, paid)[0] == "redirect"
    edited = CANON.replace("b@blink.sv,22", "b@blink.sv,23")
    res, page = _send_page(cfg, kf, edited, paid)
    assert res is None and IDS_ELSEWHERE_MESSAGE in page
    # A crafted post of it is refused at /send too, before any unlock.
    form = reviewed({"payout_csv": [edited], "confirm": ["send"], "password": [_PW]}, cfg)
    status, page = handle_send(form, cfg, kf, PREFS, RunManager(synchronous=True),
                               backend_builder=lambda *a, **k: pytest.fail("unlocked"))
    assert IDS_ELSEWHERE_MESSAGE in page and "Nothing was sent" in page
    assert paid == {"a@blink.sv": 1, "b@blink.sv": 1}


# --------------------------------------------------------------------------- #
# 2. A Review tab older than an overlapping unfinished run (audit B2).         #
# --------------------------------------------------------------------------- #
def test_stale_review_tab_without_the_unfinished_run_warning_is_refused(app):
    cfg, kf = app
    roster = "address,amount_sats\na@blink.sv,21\nb@blink.sv,22\n"
    paid = collections.Counter()
    # Tabs 1 and 3: payout X, and Z (X plus one more person), reviewed while
    # nothing overlapped them.
    x = roster
    _, page = handle_review({"payout_csv": [x]}, cfg, kf, PREFS)
    tab1 = {**[f for a, f in page_forms(page) if a == "/send"][0],
            "confirm": ["send"], "password": [_PW]}
    z = "address,amount_sats\nb@blink.sv,22\nc@blink.sv,5\n"
    _, page = handle_review({"payout_csv": [z]}, cfg, kf, PREFS)
    tab3 = {**[f for a, f in page_forms(page) if a == "/send"][0],
            "confirm": ["send"], "password": [_PW]}
    # Tab 2: the same rows as another payout, sent; b's payee fails.
    y = "address,amount_sats,memo\na@blink.sv,21,again\nb@blink.sv,22,again\n"
    res, _ = _send_page(cfg, kf, y, paid,
                        pays={"b@blink.sv": PayResult(outcome=Outcome.UNKNOWN, error="?")})
    assert res == "redirect" and paid == {"a@blink.sv": 1}
    # Tab 1 sent now would pay a again (and b, held): refused, back to Review.
    be = Counting(paid)
    res, page = handle_send(tab1, cfg, kf, PREFS, RunManager(synchronous=True),
                            backend_builder=lambda *a, **k: be)
    assert res != "redirect" and "Finish that run first" in page
    assert paid == {"a@blink.sv": 1}
    # Tab 3 holds b, whose payment that run holds: refused (audit, 17 Dec 2026).
    res, page = handle_send(tab3, cfg, kf, PREFS, RunManager(synchronous=True),
                            backend_builder=lambda *a, **k: Counting(paid))
    assert res != "redirect" and "1 has a held payment in an unfinished run" in page
    assert paid == {"a@blink.sv": 1}


# --------------------------------------------------------------------------- #
# 3. A results file used as a payout (audits A2, B4).                          #
# --------------------------------------------------------------------------- #
def test_a_results_file_is_never_read_as_a_payout(tmp_path, app):
    rows = read_payouts(_write(tmp_path / "p.csv", CANON))
    out = tmp_path / "p.results.csv"
    from kesa.csv_io import ResultRecord
    write_results(out, [ResultRecord(row=r, status="paid", tx_id="t") for r in rows])
    with pytest.raises(CsvError, match="results file, not a payout"):
        read_payouts(out)
    assert cli.main(["pay", str(out), "--confirm"]) == 2      # before any key or backend
    cfg, kf = app
    status, page = handle_review({"payout_csv": [out.read_text(encoding="utf-8")]},
                                 cfg, kf, PREFS)
    assert status == 400 and "results file, not a payout" in page


def _write(path, text):
    path.write_text(text, encoding="utf-8", newline="")
    return path


# --------------------------------------------------------------------------- #
# 4. The three older double pays (the overnight repro script), end to end.    #
# --------------------------------------------------------------------------- #
def _run_once(tmp_path, text, results, counter, **kw):
    rows = read_payouts(_write(tmp_path / "in.csv", text))
    try:
        runner.run(rows, Counting(counter, **kw), results, fee_buffer=0, confirm=True,
                   report=False)
        return "ran"
    except PreflightError as exc:
        return exc.kind


def test_paid_row_whose_payee_is_down_on_a_resume_is_not_paid_again(tmp_path):
    paid, res = collections.Counter(), tmp_path / "x.results.csv"
    text = "address,amount_sats,memo,id\na@blink.sv,21,,r1\nb@blink.sv,21,,r2\n"
    down = {"resolves": {"a@blink.sv": ResolveResult(ok=False, detail="server down")}}
    for kw in ({}, down, {}):
        _run_once(tmp_path, text, res, paid, **kw)
    assert max(paid.values()) == 1


def test_blank_line_in_an_idless_csv_does_not_shift_keys(tmp_path):
    paid, res = collections.Counter(), tmp_path / "x.results.csv"
    text = "address,amount_sats\na@blink.sv,21\n,\nb@blink.sv,21\nc@blink.sv,21\n"
    _run_once(tmp_path, text, res, paid)
    _run_once(tmp_path, text, res, paid)
    assert max(paid.values()) == 1


@pytest.mark.parametrize("second", [
    "address,amount_sats\nx@blink.sv,21\na@blink.sv,21\nb@blink.sv,21\nc@blink.sv,21\n",
    "address,amount_sats\nb@blink.sv,21\nc@blink.sv,21\n",
    # New since: a row added at the END is refused too (its file never had it).
    "address,amount_sats\na@blink.sv,21\nb@blink.sv,21\nc@blink.sv,21\nd@blink.sv,21\n",
])
def test_idless_csv_with_a_row_added_or_dropped_is_refused(tmp_path, second):
    paid, res = collections.Counter(), tmp_path / "x.results.csv"
    first = "address,amount_sats\na@blink.sv,21\nb@blink.sv,21\nc@blink.sv,21\n"
    assert _run_once(tmp_path, first, res, paid) == "ran"
    assert _run_once(tmp_path, second, res, paid) == runner.PREFLIGHT_MISMATCH
    assert _run_once(tmp_path, first, res, paid) == "ran"
    assert max(paid.values()) == 1


# --------------------------------------------------------------------------- #
# 5. A results file with short rows (audit A4).                                #
# --------------------------------------------------------------------------- #
def test_results_row_missing_its_status_cells_is_refused(tmp_path):
    paid, res = collections.Counter(), tmp_path / "x.results.csv"
    text = "address,amount_sats,memo,id\na@blink.sv,21,,r1\nb@blink.sv,21,,r2\n"
    assert _run_once(tmp_path, text, res, paid) == "ran"
    lines = res.read_text(encoding="utf-8").splitlines()
    lines[2] = "b@blink.sv,21,,r2"               # an editor dropped the result cells
    res.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    assert load_results(res)["r2"].status == ""   # it would read as never sent
    assert _run_once(tmp_path, text, res, paid) == runner.PREFLIGHT_MISMATCH
    assert paid == {"a@blink.sv": 1, "b@blink.sv": 1}


# --------------------------------------------------------------------------- #
# 6. The invoice must be for exactly the row's amount (audit C1).              #
# --------------------------------------------------------------------------- #
class _Resp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.headers = {}
        self.is_redirect = False

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Client:
    """LNURL on GET; GraphQL on POST (send answers in order, then status)."""

    def __init__(self, invoice="lnbc100n1dummy", sends=(), status=None):
        self.invoice = invoice
        self.sends = list(sends)
        self.status = status
        self.posts = []

    def request(self, method, url, **kw):
        if ".well-known/lnurlp" in url:
            return _Resp(200, {"tag": "payRequest", "callback": "https://ln.example/cb",
                               "minSendable": 1000, "maxSendable": 10 ** 11})
        return _Resp(200, {"pr": self.invoice})

    def post(self, url, json=None, headers=None, timeout=None):
        q = (json or {}).get("query", "")
        self.posts.append(q)
        if "lnInvoicePaymentSend" in q:
            return self.sends.pop(0)
        if "transactionsByPaymentHash" in q:
            return _Resp(200, self.status or {"data": {"me": {"defaultAccount": {
                "wallets": [{"id": "w", "walletCurrency": "BTC",
                             "transactionsByPaymentHash": []}]}}}})
        raise AssertionError(f"unexpected query {q[:30]}")

    def close(self):
        pass


def _blink(client):
    be = BlinkBackend(Config(api_key="k", wallet_id="w", api_url="http://x"), client=client)
    be._sleep = lambda _s: None
    be.reconcile = False
    be.reconcile_delay = 0
    return be


@pytest.fixture
def public_hosts(monkeypatch):
    monkeypatch.setattr(base, "_host_is_public", lambda host: True)


@pytest.mark.parametrize("invoice", [
    "lnbc10000001n1dummy",           # 1,000,000.1 sats: not a whole sat
    "lightning:lnbc5m1dummy",        # 500,000 sats behind a URI prefix
    "lnbc1dummy",                    # no amount at all
    "lnxx100n1dummy",                # a prefix the reader doesn't know
])
def test_an_invoice_whose_amount_isnt_exactly_the_row_is_never_paid(public_hosts, invoice):
    c = _Client(invoice=invoice)
    res = _blink(c).pay("x@pay.example", 10)
    assert res.outcome is Outcome.FAILURE and c.posts == []


def test_a_lightning_uri_invoice_for_the_right_amount_is_paid_without_the_prefix(public_hosts):
    ok = _Resp(200, {"data": {"lnInvoicePaymentSend": {
        "status": "SUCCESS", "errors": [], "transaction": {"id": "t1", "settlementFee": 0}}}})
    inv = make_invoice("ab" * 32, hrp="lnbc100n")
    c = _Client(invoice="lightning:" + inv, sends=[ok])
    be = _blink(c)
    prepared, why = be.prepare("x@pay.example", 10)
    assert prepared.bolt11 == inv, why
    assert be.pay_prepared(prepared, "x@pay.example", 10).outcome is Outcome.SUCCESS


# --------------------------------------------------------------------------- #
# 7. Only a Blink answer known to come before the send is a definite failure  #
#    (audits C2, C5, A5): anything else is held, never resent.                #
# --------------------------------------------------------------------------- #
def _gql(payload, status_code=200):
    return _Resp(status_code, payload)


@pytest.mark.parametrize("answer,want", [
    # top-level error raised while the mutation ran, no data: may have gone
    (_gql({"errors": [{"message": "Something broke in the resolver"}]}), Outcome.UNKNOWN),
    (_gql({"errors": [{"message": "x", "extensions": {"code": "INTERNAL_SERVER_ERROR"}}],
           "data": {"lnInvoicePaymentSend": None}}), Outcome.UNKNOWN),
    # top-level error beside a SUCCESS payload: paid
    (_gql({"errors": [{"message": "partial"}], "data": {"lnInvoicePaymentSend": {
        "status": "SUCCESS", "errors": [], "transaction": {"id": "t9"}}}}), Outcome.SUCCESS),
    # SUCCESS with an errors entry in the payload: paid
    (_gql({"data": {"lnInvoicePaymentSend": {"status": "SUCCESS",
                                              "errors": [{"message": "warn"}],
                                              "transaction": {"id": "t8"}}}}), Outcome.SUCCESS),
    # a status this code doesn't know, or none at all, with errors: unknown
    (_gql({"data": {"lnInvoicePaymentSend": {"status": "REFUNDED",
                                              "errors": [{"message": "x"}]}}}), Outcome.UNKNOWN),
    (_gql({"data": {"lnInvoicePaymentSend": {"errors": [{"message": "x"}]}}}), Outcome.UNKNOWN),
    # an HTTP answer not known to be a refusal before the send
    (_gql({}, 409), Outcome.UNKNOWN),
    (_gql({}, 408), Outcome.UNKNOWN),
    # ... and the ones that are: definite, retried next run
    (_gql({}, 400), Outcome.FAILURE),
    (_gql({}, 429), Outcome.FAILURE),
    (_gql({"errors": [{"message": "Cannot query field",
                       "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}]}), Outcome.FAILURE),
    (_gql({"errors": [{"message": "Payment amount '5' sats exceeds balance '1'"}]}),
     Outcome.FAILURE),
    (_gql({"data": {"lnInvoicePaymentSend": {"status": "FAILURE",
                                              "errors": [{"message": "no route"}]}}}),
     Outcome.FAILURE),
])
def test_blink_answers_are_classified_conservatively(answer, want):
    c = _Client(sends=[answer])
    res = _blink(c).pay_prepared(PreparedPayment(bolt11="lnbc100n1dummy"), "x@pay.example", 10)
    assert res.outcome is want, res.error


# --------------------------------------------------------------------------- #
# 8. An unknown outcome is matched by payment hash, not amount + time (C3).   #
# --------------------------------------------------------------------------- #
H = "ab" * 32


def _status_payload(txs):
    return {"data": {"me": {"defaultAccount": {"wallets": [
        {"id": "w", "walletCurrency": "BTC", "transactionsByPaymentHash": txs}]}}}}


def test_unknown_outcome_never_takes_another_payment_of_the_same_amount():
    # The history holds another payout's 10-sat send; this hash: nothing.
    c = _Client(sends=[_gql({}, 502)], status=_status_payload([]))
    be = _blink(c)
    be.reconcile = True
    res = be.pay_prepared(PreparedPayment(bolt11="lnbc100n1dummy", payment_hash=H),
                          "x@pay.example", 10)
    assert res.outcome is Outcome.UNKNOWN
    assert not any("recentSends" in q for q in c.posts)       # history never read


def test_unknown_outcome_recovered_by_its_own_payment_hash():
    c = _Client(sends=[_gql({}, 502)], status=_status_payload(
        [{"id": "tx-mine", "direction": "SEND", "status": "SUCCESS",
          "settlementAmount": -11, "settlementFee": 1, "createdAt": int(time.time())}]))
    be = _blink(c)
    be.reconcile = True
    res = be.pay_prepared(PreparedPayment(bolt11="lnbc100n1dummy", payment_hash=H),
                          "x@pay.example", 10)
    assert res.outcome is Outcome.SUCCESS and res.tx_id == "tx-mine" and res.reconciled


# --------------------------------------------------------------------------- #
# 9. Every spelling of a results file takes the same lock (audit C4).          #
# --------------------------------------------------------------------------- #
def test_the_lock_follows_the_results_file_not_its_spelling(tmp_path, monkeypatch):
    res = tmp_path / "Payout.results.csv"
    res.write_text("x", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    spellings = [res, Path("Payout.results.csv"), Path(".") / "sub" / ".." / res.name]
    if os.name == "nt":
        spellings.append(Path(str(res).upper()))
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.kernel32.GetShortPathNameW(str(res), buf, 1024):
            spellings.append(Path(buf.value))           # an 8.3 name, when the volume has them
    with runlock.results_lock(res):
        for other in spellings:
            with pytest.raises(runlock.RunLocked):
                with runlock.results_lock(other):
                    pass


# --------------------------------------------------------------------------- #
# 10. The results file's replace is the durable one, and still retried.       #
# --------------------------------------------------------------------------- #
def test_results_writes_use_the_durable_replace_and_retry_a_busy_file(tmp_path, monkeypatch):
    import kesa.csv_io as csv_io
    calls = []
    real = csv_io.replace_durably

    def flaky(src, dst):
        calls.append(dst)
        if len(calls) < 3:
            raise PermissionError("a reader holds it")
        real(src, dst)

    monkeypatch.setattr(csv_io, "replace_durably", flaky)
    rows = read_payouts(_write(tmp_path / "p.csv", CANON))
    from kesa.csv_io import ResultRecord
    write_results(tmp_path / "r.csv", [ResultRecord(row=r) for r in rows])
    assert len(calls) == 3 and len(load_results(tmp_path / "r.csv")) == 2
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


# --------------------------------------------------------------------------- #
# 11. The app and kesa pay share each payout's results file (audits B5, C4).   #
# --------------------------------------------------------------------------- #
def _cli_pay(monkeypatch, cfg, path, be):
    monkeypatch.setattr(cli, "build_backend", lambda config: be)
    stand_in_key(monkeypatch, Path(cfg).parent)
    return cli.main(["pay", str(path), "--confirm", "--no-resolve", "--config", str(cfg),
                     "--fee-buffer", "0"])


def test_kesa_pay_resumes_the_apps_run_of_a_payout(app, tmp_path, monkeypatch):
    cfg, kf = app
    paid = collections.Counter()
    res, _ = _send_page(cfg, kf, CANON, paid,
                        pays={"b@blink.sv": PayResult(outcome=Outcome.FAILURE, error="no route")})
    assert res == "redirect" and paid == {"a@blink.sv": 1}
    # The download (or a spreadsheet's copy of it), paid with kesa pay: the
    # same results file - a is skipped, only b is retried.
    for text in (CANON, RESAVED):
        assert _cli_pay(monkeypatch, cfg, _write(tmp_path / "download.csv", text),
                        Counting(paid)) == 0
    assert paid == {"a@blink.sv": 1, "b@blink.sv": 1}
    _, page = handle_review({"payout_csv": [CANON]}, cfg, kf, PREFS)
    assert "Already paid" in page                     # and the app sees it
    # An edited copy is refused, before any backend.
    edited = _write(tmp_path / "edited.csv", CANON.replace("b@blink.sv,22", "b@blink.sv,23"))
    assert _cli_pay(monkeypatch, cfg, edited,
                    FakeBackend(pays={}, balance_sats=None)) == 2
    assert paid == {"a@blink.sv": 1, "b@blink.sv": 1}


def test_kesa_pay_and_the_app_take_the_same_lock(app, tmp_path, monkeypatch):
    cfg, kf = app
    f = _write(tmp_path / "p.csv", CANON)
    paid = collections.Counter()
    with runlock.results_lock(runs.results_path_for_payout(cfg, CANON)):   # the app sending it
        assert _cli_pay(monkeypatch, cfg, f, Counting(paid)) == 3
    assert not paid


# --------------------------------------------------------------------------- #
# 12. From the review and security audit of the fixes.                         #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("edit", [
    lambda t: t + "c@blink.sv,5,bonus,\r\n",                 # a row added, no id
    lambda t: t + "c@blink.sv,5,bonus,bonus\r\n",            # a row added, its own id
    lambda t: t.replace(",p-20261126-0900-abcd-2", ","),     # one id cell blanked
])
def test_an_unstamped_row_does_not_turn_the_stamped_id_check_off(app, edit):
    cfg, kf = app
    paid = collections.Counter()
    assert _send_page(cfg, kf, CANON, paid)[0] == "redirect"
    res, page = _send_page(cfg, kf, edit(CANON), paid)
    assert res is None and IDS_ELSEWHERE_MESSAGE in page
    assert paid == {"a@blink.sv": 1, "b@blink.sv": 1}


def test_a_run_file_a_spreadsheet_resaved_or_holds_open_still_counts(app, monkeypatch):
    cfg, kf = app
    paid = collections.Counter()
    assert _send_page(cfg, kf, CANON, paid)[0] == "redirect"
    run = runs.results_path_for_payout(cfg, CANON)
    # Re-saved by Excel: ';', ANSI, a non-UTF-8 memo.
    text = run.read_text(encoding="utf-8").replace(",", ";").replace("first", "caf\xe9")
    run.write_bytes(text.encode("cp1252"))
    edited = CANON.replace("b@blink.sv,22", "b@blink.sv,23")
    assert _send_page(cfg, kf, edited, paid)[0] is None
    # Held open (Excel's lock on Windows): can't be read, so it counts.
    real = Path.read_bytes

    def locked(self):
        if self.name == run.name:
            raise PermissionError("in use")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", locked)
    res, page = _send_page(cfg, kf, edited, paid)
    assert res is None and "couldn" in page
    assert paid == {"a@blink.sv": 1, "b@blink.sv": 1}


def test_an_invoice_paid_before_this_send_is_not_this_rows_payment():
    old = {"id": "tx-old", "direction": "SEND", "status": "SUCCESS",
           "settlementAmount": -10, "settlementFee": 0, "createdAt": int(time.time()) - 86400}
    for status, known in ((_status_payload([old]), frozenset()),
                          (_status_payload([{**old, "createdAt": int(time.time())}]),
                           frozenset({"tx-old"}))):
        already = _gql({"data": {"lnInvoicePaymentSend": {
            "status": "ALREADY_PAID", "errors": [{"message": "already paid"}]}}})
        c = _Client(sends=[already], status=status)
        be = _blink(c)
        be.reconcile = True
        res = be.pay_prepared(PreparedPayment(bolt11="lnbc100n1dummy", payment_hash=H),
                              "x@pay.example", 10, known_tx_ids=known)
        assert res.outcome is Outcome.UNKNOWN


def test_a_held_rows_wallet_check_ignores_a_payment_older_than_its_send():
    from kesa import held
    from kesa.models import WalletStatus
    ws = WalletStatus(outcome=Outcome.SUCCESS, tx_id="t", created_at=1_700_000_000)
    assert held.wallet_verdict(ws, "", attempted_at="2026-11-26T10:00:00Z")[0] is None
    assert held.wallet_verdict(ws, "", attempted_at="2023-11-14T22:14:00Z")[0] == "sent"
    assert held.wallet_verdict(ws, "")[0] == "sent"          # no try time: as before


@pytest.mark.parametrize("answer,want", [
    # the payload says the mutation ran: a top-level error never makes it definite
    (_gql({"errors": [{"message": "x", "extensions": {"code": "FORBIDDEN"}}],
           "data": {"lnInvoicePaymentSend": {"status": "PENDING", "errors": []}}}),
     Outcome.UNKNOWN),
    (_gql({"errors": [{"message": "Payment amount '5' sats exceeds balance '1'"}],
           "data": {"lnInvoicePaymentSend": {"status": "PENDING", "errors": []}}}),
     Outcome.UNKNOWN),
    (_gql(ValueError("not json")), Outcome.UNKNOWN),          # a 200 that isn't JSON
    (_gql({"data": {"lnInvoicePaymentSend": {"status": "SUCCESS", "errors": [],
                                              "transaction": {"id": "t", "settlementFee": "?"}}}}),
     Outcome.SUCCESS),
])
def test_more_blink_answers(answer, want):
    c = _Client(sends=[answer])
    res = _blink(c).pay_prepared(PreparedPayment(bolt11="lnbc100n1dummy"), "x@pay.example", 10)
    assert res.outcome is want, res.error


def test_already_paid_is_never_credited_even_from_a_recent_payment():
    # Another payout paid this very invoice two minutes ago (its tx id is in
    # another results file): ALREADY_PAID means not this send - held.
    recent = {"id": "tx-other", "direction": "SEND", "status": "SUCCESS",
              "settlementAmount": -10, "settlementFee": 0, "createdAt": int(time.time()) - 120}
    already = _gql({"data": {"lnInvoicePaymentSend": {
        "status": "ALREADY_PAID", "errors": [{"message": "already paid"}]}}})
    c = _Client(sends=[already], status=_status_payload([recent]))
    be = _blink(c)
    be.reconcile = True
    res = be.pay_prepared(PreparedPayment(bolt11="lnbc100n1dummy", payment_hash=H),
                          "x@pay.example", 10)
    assert res.outcome is Outcome.UNKNOWN


def test_reconcile_and_the_held_check_agree_on_a_payment_with_no_date():
    from kesa import held
    from kesa.models import WalletStatus
    undated = {"id": "tx-mine", "direction": "SEND", "status": "SUCCESS",
               "settlementAmount": -10, "settlementFee": 0}
    c = _Client(sends=[_gql({}, 502)], status=_status_payload([undated]))
    be = _blink(c)
    be.reconcile = True
    res = be.pay_prepared(PreparedPayment(bolt11="lnbc100n1dummy", payment_hash=H),
                          "x@pay.example", 10)
    ws = WalletStatus(outcome=Outcome.SUCCESS, tx_id="tx-mine")
    assert res.outcome is Outcome.SUCCESS
    assert held.wallet_verdict(ws, "", attempted_at="2026-11-26T10:00:00Z")[0] == "sent"


# --------------------------------------------------------------------------- #
# 13. A row a person marked "It didn't go out": the wallet decides first.     #
# --------------------------------------------------------------------------- #
class _Wallet(FakeBackend):
    """Two-step backend whose status() answers one scripted WalletStatus."""

    def __init__(self, counter, answer, **kw):
        super().__init__(**kw)
        self.counter, self.answer, self.asked = counter, answer, []

    def prepare(self, address, amount_sats, memo=""):
        return PreparedPayment(bolt11=f"lnbc{amount_sats}0n1x", payment_hash="cd" * 32), ""

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        self.counter[address] += 1
        return PayResult(outcome=Outcome.SUCCESS, tx_id=f"tx-{address}", fee_sats=0)

    def status(self, payment_hash, amount_sats=None):
        self.asked.append(payment_hash)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _marked_not_sent(tmp_path, *, error):
    text = "address,amount_sats,memo,id\na@blink.sv,21,,r1\n"
    rows = read_payouts(_write(tmp_path / "in.csv", text))
    res = tmp_path / "in.results.csv"
    from kesa.csv_io import ResultRecord
    write_results(res, [ResultRecord(row=rows[0], status="failed", error=error,
                                     payment_hash=H, attempted_at="2026-11-26T10:00:00Z")])
    return rows, res


USER_NOT_SENT = "marked not sent after wallet check 2026-11-26 10:05 UTC (was sending)"


@pytest.mark.parametrize("answer,paid_now,status_after", [
    (WalletStatus(
        outcome=Outcome.SUCCESS, tx_id="tx-old-try"), 0, "paid"),          # it went out
    (WalletStatus(
        outcome=Outcome.UNKNOWN, detail="Still pending in Blink."), 0, "unknown"),
    (WalletStatus(
        outcome=Outcome.UNKNOWN, detail="Could not ask Blink."), 0, "unknown"),
    (RuntimeError("no answer"), 0, "unknown"),
    (WalletStatus(
        outcome=Outcome.UNKNOWN, detail="none", not_found=True), 1, "paid"),  # never left
    (WalletStatus(outcome=Outcome.FAILURE), 0, "unknown"),     # failed, invoice may live: held
])
def test_a_wrong_it_didnt_go_out_is_caught_before_the_resend(tmp_path, answer, paid_now,
                                                              status_after):
    rows, res = _marked_not_sent(tmp_path, error=USER_NOT_SENT)
    paid = collections.Counter()
    be = _Wallet(paid, answer)
    runner.run(rows, be, res, fee_buffer=0, confirm=True, report=False)
    assert be.asked == [H] and paid["a@blink.sv"] == paid_now
    rec = load_results(res)["r1"]
    assert rec.status == status_after
    if paid_now == 0 and status_after == "paid":
        assert rec.tx_id == "tx-old-try"


def test_a_wallet_failure_resends_once_its_invoice_has_expired(tmp_path):
    rows, res = _marked_not_sent(tmp_path, error=USER_NOT_SENT)
    text = res.read_text(encoding="utf-8").replace(H + ",,", H + ",2026-01-01T00:00:00Z,")
    res.write_text(text, encoding="utf-8")
    assert load_results(res)["r1"].invoice_expires_at == "2026-01-01T00:00:00Z"
    paid = collections.Counter()
    runner.run(rows, _Wallet(paid, WalletStatus(outcome=Outcome.FAILURE)), res,
               fee_buffer=0, confirm=True, report=False)
    assert paid["a@blink.sv"] == 1 and load_results(res)["r1"].status == "paid"


def test_a_row_the_wallet_itself_failed_is_resent_without_asking(tmp_path):
    rows, res = _marked_not_sent(tmp_path, error="no route")
    paid = collections.Counter()
    be = _Wallet(paid, RuntimeError("must not be asked"))
    runner.run(rows, be, res, fee_buffer=0, confirm=True, report=False)
    assert be.asked == [] and paid["a@blink.sv"] == 1


# --------------------------------------------------------------------------- #
# 14. Earlier runs: the same two rules in the app and kesa pay.                #
#     The same rows as an unfinished run: refused. Any other overlap: a line.  #
# --------------------------------------------------------------------------- #
IDLESS = "address,amount_sats\r\na@blink.sv,21\r\nb@blink.sv,22\r\n"


def test_kesa_pay_says_who_an_earlier_run_paid_then_sends(app, tmp_path, monkeypatch,
                                                         capsys):
    cfg, _kf = app
    paid = collections.Counter()
    assert _cli_pay(monkeypatch, cfg, _write(tmp_path / "nov.csv", IDLESS), Counting(paid)) == 0
    dec = _write(tmp_path / "dec.csv", IDLESS + "c@blink.sv,5\r\n")    # next month
    capsys.readouterr()
    monkeypatch.setattr(cli, "build_backend", lambda config: Counting(paid))
    assert cli.main(["pay", str(dec), "--no-resolve", "--config", str(cfg)]) == 0   # dry run
    assert "Note: 2 of these were paid in a run from" in capsys.readouterr().out
    assert paid == {"a@blink.sv": 1, "b@blink.sv": 1}
    assert _cli_pay(monkeypatch, cfg, dec, Counting(paid)) == 0                     # its send
    assert "2 of these were paid" in capsys.readouterr().out
    assert paid == {"a@blink.sv": 2, "b@blink.sv": 2, "c@blink.sv": 1}


def test_resuming_a_payout_needs_nothing_beside_older_runs(app, tmp_path, monkeypatch):
    cfg, _kf = app
    paid = collections.Counter()
    assert _cli_pay(monkeypatch, cfg, _write(tmp_path / "oct.csv", IDLESS), Counting(paid)) == 0
    nov = _write(tmp_path / "nov.csv", IDLESS + "c@blink.sv,5\r\n")   # next month's payout
    fail_b = {"b@blink.sv": PayResult(outcome=Outcome.FAILURE, error="no route")}
    assert _cli_pay(monkeypatch, cfg, nov, Counting(paid, pays=fail_b)) == 1   # b failed
    assert _cli_pay(monkeypatch, cfg, nov, Counting(paid)) == 0                # its resume
    assert paid == {"a@blink.sv": 2, "b@blink.sv": 2, "c@blink.sv": 1}


def test_the_same_rows_as_an_unfinished_run_are_refused_in_both_tools(
        app, tmp_path, monkeypatch, capsys):
    # Review H1: an id-less payout ran (a paid, b failed); the file was then
    # sorted in a spreadsheet - a new payout to Kesa, but the same rows:
    # sending it would pay a again. Refused - finish that run.
    cfg, kf = app
    paid = collections.Counter()
    f = _write(tmp_path / "p.csv", IDLESS)
    fail_b = {"b@blink.sv": PayResult(outcome=Outcome.FAILURE, error="no route")}
    assert _cli_pay(monkeypatch, cfg, f, Counting(paid, pays=fail_b)) == 1
    sorted_copy = "address,amount_sats\r\nb@blink.sv,22\r\na@blink.sv,21\r\n"
    _write(f, sorted_copy)
    capsys.readouterr()
    assert _cli_pay(monkeypatch, cfg, f, Counting(paid)) == 2
    err = capsys.readouterr().err
    assert "Finish that run first" in err and ".results.csv" in err
    res, page = _send_page(cfg, kf, sorted_copy, paid)
    assert res is None and "Unfinished run with these rows" in page
    assert "Resume that run" in page
    # A crafted send of it is refused too.
    form = reviewed({"payout_csv": [sorted_copy], "confirm": ["send"], "password": [_PW]}, cfg)
    _status, page = handle_send(form, cfg, kf, PREFS, RunManager(synchronous=True),
                                backend_builder=lambda *a, **k: pytest.fail("unlocked"))
    assert "Finish that run first" in page
    assert paid == {"a@blink.sv": 1}


def test_the_repeat_scan_fails_closed_on_a_run_file_it_cant_read(app, tmp_path, monkeypatch):
    cfg, kf = app
    paid = collections.Counter()
    assert _cli_pay(monkeypatch, cfg, _write(tmp_path / "a.csv", IDLESS), Counting(paid)) == 0
    first = runs.results_path_for_payout(cfg, IDLESS)
    real = runs.read_records

    def unreadable(path):
        if path.name == first.name:
            raise PermissionError("in use")
        return real(path)

    monkeypatch.setattr(runs, "read_records", unreadable)
    edited = IDLESS + "c@blink.sv,5\r\n"
    _, page = handle_review({"payout_csv": [edited]}, cfg, kf, PREFS)
    assert first.name in page and 'action="/send"' not in page
    assert _cli_pay(monkeypatch, cfg, _write(tmp_path / "b.csv", edited), Counting(paid)) == 2
    assert paid == {"a@blink.sv": 1, "b@blink.sv": 1}


def test_a_resume_shows_no_line_and_is_never_held_back(app, tmp_path):
    cfg, kf = app
    paid = collections.Counter()
    held_b = {"b@blink.sv": PayResult(outcome=Outcome.UNKNOWN, error="?")}
    assert _send_page(cfg, kf, IDLESS, paid, pays=held_b)[0] == "redirect"    # b held
    other = "address,amount_sats\r\nb@blink.sv,22\r\nc@blink.sv,5\r\n"
    _, page = handle_review({"payout_csv": [other]}, cfg, kf, PREFS)
    # A new payout with b, whose payment that run holds: refused (17 Dec 2026).
    assert "1 has a held payment" in page and 'action="/send"' not in page
    # A run of it made before that (b paid, c failed) still resumes with no line.
    from kesa.csv_io import ResultRecord
    rows = cli.parse_payouts(other)
    write_results(runs.results_path_for_payout(cfg, other),
                  [ResultRecord(row=rows[0], status="paid", tx_id="t"),
                   ResultRecord(row=rows[1], status="failed", error="no route")])
    _, page = handle_review({"payout_csv": [other]}, cfg, kf, PREFS)
    assert "Resuming" in page and "held payment" not in page
    assert 'action="/send"' in page


def test_a_row_held_again_by_the_wallet_check_exits_1(tmp_path, monkeypatch):
    rows, res = _marked_not_sent(tmp_path, error=USER_NOT_SENT)
    paid = collections.Counter()
    plan, summary = runner.run(rows, _Wallet(paid, WalletStatus(outcome=Outcome.UNKNOWN,
                                                                detail="pending")),
                               res, fee_buffer=0, confirm=True, report=False)
    assert summary.unknown == 1 and not paid


@pytest.mark.parametrize("answer,others", [
    # settled, but dated before the row's send: not its payment
    (WalletStatus(outcome=Outcome.SUCCESS, tx_id="t-old", created_at=1_600_000_000), []),
    # settled, but another row carries the same invoice
    (WalletStatus(outcome=Outcome.SUCCESS, tx_id="t-x"), [("c@blink.sv", 5, "r9")]),
])
def test_a_settled_answer_that_isnt_this_rows_payment_holds_it(tmp_path, answer, others):
    text = "address,amount_sats,memo,id\na@blink.sv,21,,r1\n" + "".join(
        f"{a},{n},,{i}\n" for a, n, i in others)
    rows = read_payouts(_write(tmp_path / "in.csv", text))
    res = tmp_path / "in.results.csv"
    from kesa.csv_io import ResultRecord
    recs = [ResultRecord(row=rows[0], status="failed", error=USER_NOT_SENT, payment_hash=H,
                         attempted_at="2026-11-26T10:00:00Z")]
    recs += [ResultRecord(row=r, status="paid", tx_id="t-x", payment_hash=H) for r in rows[1:]]
    write_results(res, recs)
    paid = collections.Counter()
    runner.run(rows, _Wallet(paid, answer), res, fee_buffer=0, confirm=True, report=False)
    assert not paid and load_results(res)["r1"].status == "unknown"


# --------------------------------------------------------------------------- #
# 16. From the review of the two-rules change.                                 #
# --------------------------------------------------------------------------- #
def test_a_corrected_address_rerun_from_the_cli_waits_for_the_run(app, tmp_path,
                                                                   monkeypatch, capsys):
    # Review H2: a paid, b failed on a typo; the user corrects b in the file
    # and runs the same command. A new payout to Kesa that holds everyone the
    # run paid: refused, with the exact command that resumes the run.
    cfg, kf = app
    paid = collections.Counter()
    f = _write(tmp_path / "p.csv", IDLESS)
    fail_b = {"b@blink.sv": PayResult(outcome=Outcome.FAILURE, error="no route")}
    assert _cli_pay(monkeypatch, cfg, f, Counting(paid, pays=fail_b)) == 1
    _write(f, IDLESS.replace("b@blink.sv", "bee@blink.sv"))
    capsys.readouterr()
    assert _cli_pay(monkeypatch, cfg, f, Counting(paid)) == 2
    err = capsys.readouterr().err
    run_file = runs.results_path_for_payout(cfg, IDLESS)
    assert "Finish that run first." in err and f"kesa pay {run_file} --confirm." in err
    assert paid == {"a@blink.sv": 1}
    # The run's own file resumes it (only b is retried).
    assert _cli_pay(monkeypatch, cfg, run_file, Counting(paid)) == 0
    assert paid == {"a@blink.sv": 1, "b@blink.sv": 1}
    # A copy of it kept elsewhere is not the run: refused as a results file.
    copy = _write(tmp_path / "copy.results.csv", run_file.read_text(encoding="utf-8"))
    assert _cli_pay(monkeypatch, cfg, copy, Counting(paid)) == 2
    assert "results file, not a payout" in capsys.readouterr().err


def test_a_run_with_a_moved_row_still_recognises_its_payout(app, tmp_path, monkeypatch):
    # Review H1: a paid, b held, c failed and moved (Fix failed rows); the
    # original id-less file sorted and sent as new: refused - finish that run.
    cfg, kf = app
    from kesa import held as held_mod
    paid = collections.Counter()
    three = IDLESS + "c@blink.sv,5\r\n"
    pays = {"b@blink.sv": PayResult(outcome=Outcome.UNKNOWN, error="?"),
            "c@blink.sv": PayResult(outcome=Outcome.FAILURE, error="no route")}
    assert _cli_pay(monkeypatch, cfg, _write(tmp_path / "p.csv", three),
                    Counting(paid, pays=pays)) == 1
    run_file = runs.results_path_for_payout(cfg, three)
    held_mod.move_rows(run_file, [(3, "", "c@blink.sv", 5)], payout_id="p-20261126-0900-zzzz")
    sorted_copy = "address,amount_sats\r\nc@blink.sv,5\r\nb@blink.sv,22\r\na@blink.sv,21\r\n"
    res, page = _send_page(cfg, kf, sorted_copy, paid)
    assert res is None and "Finish that run first." in page
    assert paid == {"a@blink.sv": 1}


def test_a_finished_run_with_a_moved_row_never_blocks(app, tmp_path, monkeypatch):
    # Review M1: a and b paid, c moved: that run is finished. Next month's
    # payout to a and b is a payout of its own - one line, a send form.
    cfg, kf = app
    from kesa import held as held_mod
    paid = collections.Counter()
    three = IDLESS + "c@blink.sv,5\r\n"
    pays = {"c@blink.sv": PayResult(outcome=Outcome.FAILURE, error="no route")}
    assert _cli_pay(monkeypatch, cfg, _write(tmp_path / "p.csv", three),
                    Counting(paid, pays=pays)) == 1
    held_mod.move_rows(runs.results_path_for_payout(cfg, three),
                       [(3, "", "c@blink.sv", 5)], payout_id="p-20261126-0900-zzzz")
    _, page = handle_review({"payout_csv": [IDLESS.replace("\r\n", "\n")]}, cfg, kf, PREFS)
    assert "2 of these were paid in a run from" in page and 'action="/send"' in page


def test_a_run_that_still_owes_someone_is_named_over_a_bigger_finished_one(app, tmp_path,
                                                                           monkeypatch):
    # Review M3: a big finished run must not hide a smaller one that still
    # owes someone in this payout (now refused: audit, 17 Dec 2026).
    cfg, kf = app
    paid = collections.Counter()
    big = "address,amount_sats\r\n" + "".join(f"m{i}@blink.sv,10\r\n" for i in range(5))
    assert _cli_pay(monkeypatch, cfg, _write(tmp_path / "big.csv", big), Counting(paid)) == 0
    small = "address,amount_sats\r\nm0@blink.sv,10\r\nx@blink.sv,7\r\n"
    fail_m0 = {"m0@blink.sv": PayResult(outcome=Outcome.FAILURE, error="no route")}
    assert _cli_pay(monkeypatch, cfg, _write(tmp_path / "small.csv", small),
                    Counting(paid, pays=fail_m0)) == 1
    new = big + "y@blink.sv,3\r\n"
    _, page = handle_review({"payout_csv": [new]}, cfg, kf, PREFS)
    assert "Of these, 1 is still owed in an unfinished run" in page
    assert 'action="/send"' not in page


def test_only_a_runs_own_record_resumes_it_from_the_cli(app, tmp_path, monkeypatch, capsys):
    # Re-review N1: a run file copied (renamed) inside runs/ is not that run's
    # record - resuming it would pay rows the real run then pays again.
    cfg, _kf = app
    paid = collections.Counter()
    fail_b = {"b@blink.sv": PayResult(outcome=Outcome.FAILURE, error="no route")}
    assert _cli_pay(monkeypatch, cfg, _write(tmp_path / "p.csv", IDLESS),
                    Counting(paid, pays=fail_b)) == 1
    run_file = runs.results_path_for_payout(cfg, IDLESS)
    twin = run_file.with_name("kesa-run-" + "b" * 32 + ".results.csv")
    twin.write_bytes(run_file.read_bytes())
    assert runs.run_file_in_runs(cfg, twin) is None
    assert _cli_pay(monkeypatch, cfg, twin, Counting(paid)) == 2
    assert paid == {"a@blink.sv": 1}


def test_kesa_pay_checks_stamped_ids_on_a_resume_too(app, tmp_path, monkeypatch, capsys):
    # Re-review N1: the app shows no Send for a payout whose stamped ids are
    # in another run, resume or not; kesa pay refuses it too.
    cfg, kf = app
    paid = collections.Counter()
    fail_b = {"b@blink.sv": PayResult(outcome=Outcome.FAILURE, error="no route")}
    assert _send_page(cfg, kf, CANON, paid, pays=fail_b)[0] == "redirect"
    run_file = runs.results_path_for_payout(cfg, CANON)
    other = run_file.with_name("kesa-run-" + "c" * 32 + ".results.csv")
    other.write_bytes(run_file.read_bytes())          # another run holding its ids
    _, page = handle_review({"payout_csv": [CANON]}, cfg, kf, PREFS)
    assert IDS_ELSEWHERE_MESSAGE in page and 'action="/send"' not in page
    capsys.readouterr()
    assert _cli_pay(monkeypatch, cfg, _write(tmp_path / "d.csv", CANON), Counting(paid)) == 2
    assert "already in another run" in capsys.readouterr().err
    assert paid == {"a@blink.sv": 1}
