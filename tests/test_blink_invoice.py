"""The LNURL -> bolt11 resolve path and the invoice-amount guard. No network:
_host_is_public is patched True and a fake client serves canned LNURL + GraphQL.
"""
from __future__ import annotations

import pytest

import kesa.backends.base as base
from kesa.backends.base import bolt11_amount_sats
from kesa.backends.blink import BlinkBackend
from kesa.config import Config
from kesa.models import Outcome

from bolt11_fakes import make_invoice

# bolt11 strings: lnbc<amount><mult>1<data>. 50n = 5 sats, 100n = 10 sats.
INV_5 = make_invoice("55" * 32, hrp="lnbc50n")
INV_10 = make_invoice("aa" * 32, hrp="lnbc100n")


class FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = {}
        self.is_redirect = False

    def json(self):
        return self._payload


class FakeClient:
    """Serves LNURL metadata + invoice on GET (request), GraphQL on POST."""

    def __init__(self, *, metadata=None, invoice=INV_5, invoice_payload=None,
                 invoice_response=None):
        self.metadata = metadata or {
            "tag": "payRequest",
            "callback": "https://lnurl.example.com/cb",
            "minSendable": 1000, "maxSendable": 100000000000,
            "commentAllowed": 100,
        }
        self.invoice_payload = invoice_payload or (
            {"pr": invoice} if invoice else {"status": "ERROR", "reason": "no invoice"})
        self.invoice_response = invoice_response
        self.gets = []
        self.posts = []

    def request(self, method, url, **kwargs):
        self.gets.append({"url": url, "params": kwargs.get("params")})
        if ".well-known/lnurlp" in url:
            return FakeResp(200, self.metadata)
        return FakeResp(200, self.invoice_payload)  # the callback

    def post(self, url, json=None, headers=None, timeout=None):
        q = (json or {}).get("query", "")
        self.posts.append({"query": q, "variables": (json or {}).get("variables")})
        if "lnInvoicePaymentSend" in q:
            return FakeResp(200, self.invoice_response or {})
        raise AssertionError(f"unexpected query: {q[:40]}")

    def close(self):
        pass


def make_backend(client, **kw):
    cfg = Config(api_key="k", wallet_id="w", api_url="http://x")
    be = BlinkBackend(cfg, client=client)
    be._sleep = lambda _s: None
    be.reconcile = False
    be.reconcile_delay = 0
    for k, v in kw.items():
        setattr(be, k, v)
    return be


def _ok_invoice_send():
    return {"data": {"lnInvoicePaymentSend": {
        "status": "SUCCESS", "errors": [],
        "transaction": {"id": "txINV", "settlementAmount": -5, "settlementFee": 0}}}}


@pytest.fixture(autouse=True)
def _public_hosts(monkeypatch):
    monkeypatch.setattr(base, "_host_is_public", lambda host: True)


# -- bolt11 parsing ------------------------------------------------------
def test_bolt11_amount_nano():
    assert bolt11_amount_sats("lnbc50n1xxx") == 5
    assert bolt11_amount_sats("lnbc100n1xxx") == 10


def test_bolt11_amount_micro_and_milli():
    assert bolt11_amount_sats("lnbc1u1xxx") == 100          # 1 micro-BTC = 100 sats
    assert bolt11_amount_sats("lnbc1m1xxx") == 100_000      # 1 milli-BTC = 100k sats


def test_bolt11_no_amount_or_garbage_returns_none():
    assert bolt11_amount_sats("lnbc1xxx") is None           # no amount digits
    assert bolt11_amount_sats("not-an-invoice") is None
    assert bolt11_amount_sats("") is None


# -- resolve -> bolt11 -> pay --------------------------------------------
def test_invoice_path_success():
    c = FakeClient(invoice=INV_5, invoice_response=_ok_invoice_send())
    be = make_backend(c)
    res = be.pay("x@blink.sv", 5, memo="kesa test")
    assert res.outcome is Outcome.SUCCESS
    assert res.tx_id == "txINV"
    # resolve GET + callback GET both happened; a comment was attached.
    assert len(c.gets) == 2
    assert c.gets[1]["url"] == "https://lnurl.example.com/cb?amount=5000&comment=kesa+test"
    assert c.gets[1]["params"] is None      # all of it is in the address itself
    # paid the invoice, not an address
    assert any("lnInvoicePaymentSend" in p["query"] for p in c.posts)


def test_invoice_amount_mismatch_refuses_to_pay():
    # callback returns an invoice for 10 sats but we asked for 5 → FAILURE, no send.
    c = FakeClient(invoice=INV_10, invoice_response=_ok_invoice_send())
    res = make_backend(c).pay("x@blink.sv", 5)
    assert res.outcome is Outcome.FAILURE
    assert "not the requested 5" in res.error
    assert c.posts == []  # never attempted the payment


def test_invoice_fetch_error_is_failure():
    c = FakeClient(invoice=None)  # callback returns {status: ERROR}
    res = make_backend(c).pay("x@blink.sv", 5)
    assert res.outcome is Outcome.FAILURE
    assert "invoice fetch failed" in res.error
    assert c.posts == []


def test_amount_below_min_is_failure():
    meta = {"tag": "payRequest", "callback": "https://lnurl.example.com/cb",
            "minSendable": 100000, "maxSendable": 100000000, "commentAllowed": 0}
    c = FakeClient(metadata=meta)
    res = make_backend(c).pay("x@blink.sv", 5)
    assert res.outcome is Outcome.FAILURE
    assert "below min" in res.error
    assert c.posts == []


def test_unresolvable_address_is_failure():
    meta = {"status": "ERROR", "reason": "no such user"}  # not a payRequest
    c = FakeClient(metadata=meta)
    res = make_backend(c).pay("ghost@blink.sv", 5)
    assert res.outcome is Outcome.FAILURE
    assert "resolve failed" in res.error
    assert c.posts == []


# -- odd answers from Blink after a send: never a crash ------------------------
def test_a_success_with_an_odd_transaction_is_still_paid():
    odd = {"data": {"lnInvoicePaymentSend": {"status": "SUCCESS", "errors": "x",
                                              "transaction": "not an object"}}}
    res = make_backend(FakeClient(invoice=INV_5, invoice_response=odd)).pay("x@blink.sv", 5)
    assert res.outcome is Outcome.SUCCESS and res.tx_id == "unknown"


@pytest.mark.parametrize("errors", [["plain text"], "a string", [5]])
def test_odd_errors_are_read_not_crashed_on(errors):
    odd = {"data": {"lnInvoicePaymentSend": {"status": "PENDING", "errors": errors}}}
    res = make_backend(FakeClient(invoice=INV_5, invoice_response=odd)).pay("x@blink.sv", 5)
    assert res.outcome is Outcome.UNKNOWN           # PENDING: held, never resent


def test_odd_top_level_errors_are_held():
    odd = {"errors": "boom", "data": {"lnInvoicePaymentSend": {"status": "PENDING"}}}
    res = make_backend(FakeClient(invoice=INV_5, invoice_response=odd)).pay("x@blink.sv", 5)
    assert res.outcome is Outcome.UNKNOWN
