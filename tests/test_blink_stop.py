"""A Blink run stops sending after Blink definitely refuses a payment for a
reason that would refuse every later one too (not enough balance, the API
key's spending limit, the wallet's 24-hour limit, a key without the Write
scope, a refused key) - the way an NWC run already does.

The refused row keeps its own plain message. Every later row is recorded
``failed`` ("Not sent: ...") without any payee's server being asked for an
invoice, and a resume sends them. A per-payment failure (no route, the payee's
invoice) or a single unknown outcome never stops the run (two in a row do:
tests/test_wallet_silent_stop.py).

No network: a real BlinkBackend over a fake client (payee servers on GET,
Blink's GraphQL on POST). ZERO real sends.
"""
from __future__ import annotations

import hashlib
import time

import httpx
import pytest
from bolt11_fakes import make_invoice

import kesa.backends.base as base
from kesa.backends.blink import KEY_REFUSED, BlinkBackend
from kesa.config import Config
from kesa.csv_io import load_results, read_payouts
from kesa.models import Outcome
from kesa.report import render_report
from kesa.runner import run

AMOUNT = 5                                       # sats per row
STOP_NOTE = "Not sent: the wallet refused an earlier payment in this run. "


@pytest.fixture(autouse=True)
def _public_hosts(monkeypatch):
    monkeypatch.setattr(base, "_host_is_public", lambda host: True)


class _Resp:
    def __init__(self, code=200, payload=None):
        self.status_code, self._p = code, payload or {}
        self.headers, self.is_redirect = {}, False

    def json(self):
        return self._p


def _sent():
    return _Resp(200, {"data": {"lnInvoicePaymentSend": {
        "status": "SUCCESS", "errors": [],
        "transaction": {"id": "tx", "settlementAmount": -AMOUNT, "settlementFee": 0}}}})


def _mut_fail(message, code="TRANSACTION_RESTRICTED"):
    return _Resp(200, {"data": {"lnInvoicePaymentSend": {
        "status": "FAILURE", "errors": [{"message": message, "code": code}],
        "transaction": None}}})


def _top_error(message):
    return _Resp(200, {"errors": [{"message": message}]})


class Payees:
    """Every payee's server (GET) hands out a fresh invoice per request;
    Blink (POST) answers each send from a script, then pays."""

    def __init__(self, *sends, refuse_invoice_for=()):
        self.sends = list(sends)
        self.refuse_invoice_for = set(refuse_invoice_for)
        self.invoice_asks: list = []             # the address of each invoice request
        self.lookups: list = []
        self.posts = 0
        self._n = 0

    def request(self, method, url, **kw):
        # The callback is asked with its query in the address (?amount=...).
        user = url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        if ".well-known/lnurlp" in url:
            self.lookups.append(user)
            return _Resp(200, {"tag": "payRequest",
                               "callback": f"https://pay.example.com/cb/{user}",
                               "minSendable": 1000, "maxSendable": 10**11})
        self.invoice_asks.append(user)
        if user in self.refuse_invoice_for:
            return _Resp(200, {"status": "ERROR", "reason": "no invoice"})
        self._n += 1
        h = hashlib.sha256(f"{user}-{self._n}".encode()).hexdigest()
        return _Resp(200, {"pr": make_invoice(h, timestamp=int(time.time()), expiry=600,
                                              hrp=f"lnbc{AMOUNT * 10}n")})

    def post(self, url, json=None, headers=None, timeout=None):
        assert "lnInvoicePaymentSend" in (json or {}).get("query", "")
        self.posts += 1
        r = self.sends.pop(0) if self.sends else _sent()
        if isinstance(r, Exception):
            raise r
        return r

    def close(self):
        pass


def _backend(client):
    be = BlinkBackend(Config(api_key="k", wallet_id="w1",
                             api_url="https://api.blink.sv/graphql"), client=client)
    be._sleep = lambda _s: None
    be.reconcile = False                         # an unknown stays unknown, offline
    be.reconcile_delay = 0
    be.balance = lambda: 10_000_000              # the precheck passes
    return be


def _payout(tmp_path, n=5):
    p = tmp_path / "in.csv"
    p.write_text("address,amount_sats,memo,id\n" + "".join(
        f"u{i}@pay.example.com,{AMOUNT},m,r{i}\n" for i in range(n)), encoding="utf-8")
    return read_payouts(p)


def _rows(out):
    return [load_results(out)[f"r{i}"] for i in range(len(load_results(out)))]


# Each refusal Blink gives before sending anything, that every later payment
# in the run would get too: (what Blink answers, the row's message).
RUN_WIDE = [
    (_mut_fail("Payment amount '5' sats exceeds balance '3'", "INSUFFICIENT_BALANCE"),
     "Not enough balance – top up and resume."),
    (_mut_fail("Payment amount '5' sats exceeds balance '3'", ""),
     "Not enough balance – top up and resume."),
    (_mut_fail("9 FAILED_PRECONDITION: ApplicationError - LimitError: daily spending limit "
               "exceeded"),
     "The API key's daily spending limit was reached."),
    (_mut_fail("annual spending limit exceeded"),
     "The API key's annual spending limit was reached."),
    (_mut_fail("Cannot transfer more than $1000.00 in 24 hours"),
     "The wallet's 24-hour limit was reached."),
    (_top_error("Unexpected error occurred, please try again or contact support if it "
                "persists (code: AuthorizationError: not authorized to execute mutations)"),
     "The API key can't send payments – it needs the Write scope."),
    (_Resp(401), KEY_REFUSED),
    # Not enough balance as a top-level error with no payload.
    (_top_error("Payment amount '5' sats exceeds balance '3'"),
     "Not enough balance – top up and resume."),
]


@pytest.mark.parametrize("refusal,plain", RUN_WIDE)
def test_a_run_wide_refusal_stops_the_run(tmp_path, refusal, plain):
    rows, out = _payout(tmp_path), tmp_path / "res.csv"
    client = Payees(_sent(), refusal)
    be = _backend(client)
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    recs = _rows(out)
    assert recs[0].status == "paid"
    # The refused row keeps today's outcome and message.
    assert (recs[1].status, recs[1].error) == ("failed", plain)
    # The rest: failed, nothing sent, no payee's server asked for an invoice.
    for rec in recs[2:]:
        assert (rec.status, rec.error) == ("failed", STOP_NOTE + plain)
        assert rec.payment_hash == "" and rec.tx_id == ""
    assert client.invoice_asks == ["u0", "u1"]
    assert client.posts == 2
    assert be.stopped_reason == plain
    assert (s.paid, s.failed, s.unknown, s.held) == (1, 4, 0, 0)


@pytest.mark.parametrize("refusal,plain", RUN_WIDE[:1] + RUN_WIDE[-2:])
def test_a_resume_after_the_fix_sends_the_rest(tmp_path, refusal, plain):
    rows, out = _payout(tmp_path), tmp_path / "res.csv"
    run(rows, _backend(Payees(_sent(), refusal)), out, fee_buffer=0, confirm=True)
    client = Payees()                            # topped up / a new key: a fresh backend
    _, s = run(rows, _backend(client), out, fee_buffer=0, confirm=True)
    assert [r.status for r in _rows(out)] == ["paid"] * 5
    assert client.invoice_asks == ["u1", "u2", "u3", "u4"]     # u0 never again
    assert client.posts == 4 and s.paid == 4 and s.failed == 0


def test_the_first_refusal_in_a_run_stops_it_too(tmp_path):
    rows, out = _payout(tmp_path, 3), tmp_path / "res.csv"
    client = Payees(RUN_WIDE[0][0])
    run(rows, _backend(client), out, fee_buffer=0, confirm=True)
    assert [r.status for r in _rows(out)] == ["failed"] * 3
    assert client.invoice_asks == ["u0"] and client.posts == 1


# Failures that are about one payment (or whose outcome is unknown): the run
# goes on and every later row is sent, exactly as before.
@pytest.mark.parametrize("answer,status,error", [
    (_mut_fail("Unable to find a route for payment.", "ROUTE_FINDING_ERROR"),
     "failed", "Unable to find a route for payment."),
    (_mut_fail("Invoice is already paid", "INVOICE_ALREADY_PAID"),
     "failed", "Invoice is already paid"),
    (_Resp(400), "failed", "HTTP 400"),
    (_Resp(429), "failed", "HTTP 429"),
    (_Resp(403), "failed", "HTTP 403"),
    # Refused before any resolver ran (nothing sent), but not known to be run-wide.
    (_Resp(200, {"errors": [{"message": "not allowed",
                             "extensions": {"code": "FORBIDDEN"}}]}),
     "failed", "not allowed"),
    (_top_error("Unknown GraphQL thing"), "unknown", "Unknown GraphQL thing"),
    (_Resp(500), "unknown", "HTTP 500"),
    (_Resp(200, {"data": {"lnInvoicePaymentSend": {"status": "PENDING", "errors": [],
                                                   "transaction": None}}}),
     "unknown", ""),
    (httpx.ReadTimeout("read timed out"), "unknown", "ReadTimeout"),
    # A refusal message inside a PENDING answer is never read as a refusal.
    (_Resp(200, {"data": {"lnInvoicePaymentSend": {
        "status": "PENDING", "errors": [{"message": "exceeds balance payment amount",
                                         "code": "INSUFFICIENT_BALANCE"}],
        "transaction": None}}}), "unknown", ""),
])
def test_a_per_payment_failure_or_unknown_never_stops_the_run(tmp_path, answer, status,
                                                              error):
    rows, out = _payout(tmp_path), tmp_path / "res.csv"
    client = Payees(_sent(), answer)
    be = _backend(client)
    run(rows, be, out, fee_buffer=0, confirm=True)
    recs = _rows(out)
    assert recs[1].status == status and error in recs[1].error
    assert STOP_NOTE not in recs[1].error
    assert [r.status for r in recs[2:]] == ["paid"] * 3
    assert client.invoice_asks == ["u0", "u1", "u2", "u3", "u4"]
    assert not be.stopped_reason


def test_a_payee_without_an_invoice_never_stops_the_run(tmp_path):
    rows, out = _payout(tmp_path), tmp_path / "res.csv"
    client = Payees(refuse_invoice_for={"u1"})
    be = _backend(client)
    run(rows, be, out, fee_buffer=0, confirm=True)
    assert [r.status for r in _rows(out)] == ["paid", "failed", "paid", "paid", "paid"]
    assert client.posts == 4 and not be.stopped_reason


def test_a_retried_transient_failure_never_stops_the_run(tmp_path):
    rows, out = _payout(tmp_path, 3), tmp_path / "res.csv"
    client = Payees(_mut_fail("503 service unavailable", "UNKNOWN"))
    be = _backend(client)
    run(rows, be, out, fee_buffer=0, confirm=True)
    assert [r.status for r in _rows(out)] == ["paid"] * 3       # retried, then paid
    assert not be.stopped_reason


@pytest.mark.parametrize("refusal,plain", [RUN_WIDE[0], RUN_WIDE[6]])
def test_a_refusal_after_a_retried_transient_failure_still_stops(tmp_path, refusal, plain):
    rows, out = _payout(tmp_path, 3), tmp_path / "res.csv"
    client = Payees(_mut_fail("503 service unavailable", "UNKNOWN"), refusal)
    be = _backend(client)
    run(rows, be, out, fee_buffer=0, confirm=True)
    recs = _rows(out)
    assert (recs[0].status, recs[0].error) == ("failed", plain)
    assert [r.error for r in recs[1:]] == [STOP_NOTE + plain] * 2
    assert client.posts == 2 and client.invoice_asks == ["u0"]


def test_a_stopped_backend_sends_nothing_even_if_asked():
    client = Payees(RUN_WIDE[0][0])
    be = _backend(client)
    first = be.pay("u0@pay.example.com", AMOUNT)
    assert first.outcome is Outcome.FAILURE and be.stopped_reason
    prepared, _ = be.prepare("u1@pay.example.com", AMOUNT)
    res = be.pay_prepared(prepared, "u1@pay.example.com", AMOUNT)
    assert res.outcome is Outcome.FAILURE and res.error.startswith(STOP_NOTE)
    assert client.posts == 1                     # Blink was not asked again


def test_the_report_says_it_once_and_the_rest_not_sent(tmp_path):
    rows, out = _payout(tmp_path), tmp_path / "res.csv"
    run(rows, _backend(Payees(_sent(), RUN_WIDE[0][0])), out, fee_buffer=0, confirm=True)
    recs = _rows(out)
    html = render_report(recs, input_name="in.csv", live=True, running=False)
    assert html.count("Not sent: the wallet refused an earlier payment in this run.") == 3
    # The plain reason: once on the refused row, and inside each "Not sent" note.
    assert html.count("Not enough balance – top up and resume.") == 4


def test_held_and_paid_rows_after_the_stop_stay_exactly_as_they_were(tmp_path):
    from kesa.csv_io import ResultRecord, write_results
    rows, out = _payout(tmp_path), tmp_path / "res.csv"
    seeded = {"u2@pay.example.com": ("unknown", "timeout", ""),
              "u3@pay.example.com": ("sending", "", ""),
              "u4@pay.example.com": ("paid", "", "")}
    recs = []
    for row in rows:
        rec = ResultRecord(row=row)
        rec.status, rec.error = seeded.get(row.address, ("", ""))[:2]
        if rec.status == "paid":
            rec.tx_id = "txOLD"
        recs.append(rec)
    write_results(out, recs)
    before = {r.row.address: r.to_dict() for r in load_results(out).values()}
    client = Payees(RUN_WIDE[0][0])
    run(rows, _backend(client), out, fee_buffer=0, confirm=True)
    after = {r.row.address: r.to_dict() for r in load_results(out).values()}
    for a in seeded:
        assert after[a] == before[a]                 # never touched, never asked
    assert after["u1@pay.example.com"]["error"].startswith(STOP_NOTE)
    assert client.invoice_asks == ["u0"] and client.posts == 1
