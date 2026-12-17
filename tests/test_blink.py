"""Three-outcome classification + wallet reconcile for the Blink send loop.

These drive `_pay_bolt11` directly (the invoice send + classification), so no
LNURL resolution is needed — the resolve->bolt11 step is tested in
test_blink_invoice.py. No network.
"""
from __future__ import annotations

import httpx
import pytest

from kesa.backends.blink import (BlinkBackend, is_retryable_error,
                                  is_unknown_outcome_error)
from kesa.config import Config
from kesa.models import Outcome

PR = "lnbc210n1dummyinvoice"  # the bolt11 we hand _pay_bolt11 (content irrelevant here)


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class FakeClient:
    """Routes POSTs to a handler(query:str, variables:dict) -> FakeResponse|raises."""

    def __init__(self, handler):
        self.handler = handler
        self.posts = []

    def post(self, url, json=None, headers=None, timeout=None):
        q = (json or {}).get("query", "")
        v = (json or {}).get("variables", {})
        self.posts.append({"query": q, "variables": v})
        return self.handler(q, v)

    def close(self):
        pass


def make_backend(handler, **kw):
    cfg = Config(api_key="k", wallet_id="w", api_url="http://x")
    be = BlinkBackend(cfg, client=FakeClient(handler))
    be._sleep = lambda _s: None
    be.reconcile_delay = 0
    for k, val in kw.items():
        setattr(be, k, val)
    return be


def send(be, amount=21, known=frozenset()):
    """Pay a bolt11 directly — exercises the send loop + classification."""
    return be._pay_bolt11(PR, "x@blink.sv", amount, known)


def _pay_ok(tx="tx123", fee=0):
    return {"data": {"lnInvoicePaymentSend": {
        "status": "SUCCESS", "errors": [],
        "transaction": {"id": tx, "status": "SUCCESS",
                        "settlementAmount": -21, "settlementFee": fee}}}}


def _pay_status(status, errors=None, tx=None):
    txn = {"id": tx} if tx else {}
    return {"data": {"lnInvoicePaymentSend": {
        "status": status, "errors": errors or [], "transaction": txn}}}


# -- classification helpers ---------------------------------------------
def test_unknown_outcome_classifier():
    assert is_unknown_outcome_error("ResourceAttemptsRedlockServiceError")
    assert is_unknown_outcome_error("request timed out")
    assert is_unknown_outcome_error("Unexpected error occurred")
    assert not is_unknown_outcome_error("no route to recipient")


def test_retryable_classifier():
    assert is_retryable_error("connection reset by peer")
    assert is_retryable_error("HTTP 503 service unavailable")
    assert not is_retryable_error("invalid lightning address")


# -- pay outcomes --------------------------------------------------------
def test_success():
    be = make_backend(lambda q, v: FakeResponse(200, _pay_ok("txABC", fee=3)))
    res = send(be)
    assert res.outcome is Outcome.SUCCESS
    assert res.tx_id == "txABC"
    assert res.fee_sats == 3
    assert res.settled_at


def test_definite_failure_with_reason():
    be = make_backend(lambda q, v: FakeResponse(
        200, _pay_status("FAILURE", errors=[{"message": "no route for payment"}])))
    res = send(be)
    assert res.outcome is Outcome.FAILURE
    assert "no route" in res.error


def test_pending_is_unknown_when_reconcile_off():
    be = make_backend(
        lambda q, v: FakeResponse(200, _pay_status("PENDING", tx="txP")),
        reconcile=False)
    res = send(be)
    assert res.outcome is Outcome.UNKNOWN
    assert res.first_sent_at is not None


def test_non_success_no_error_is_unknown():
    be = make_backend(
        lambda q, v: FakeResponse(200, _pay_status("FAILURE", errors=[])),
        reconcile=False)
    res = send(be)
    assert res.outcome is Outcome.UNKNOWN


def _history(edges):
    return {"data": {"me": {"defaultAccount": {"wallets": [
        {"id": "w", "walletCurrency": "BTC",
         "transactions": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                          "edges": edges}}]}}}}


def _send_node(tid, amt=-21, fee=0):
    return {"node": {
        "id": tid, "direction": "SEND", "status": "SUCCESS",
        "settlementAmount": amt, "settlementFee": fee, "createdAt": 9999999999,
        "initiationVia": {"__typename": "InitiationViaLn"},
        "settlementVia": {"__typename": "SettlementViaLn"}}}


def test_http_500_reconciles_to_unknown_when_clean():
    def handler(q, v):
        if "lnInvoicePaymentSend" in q:
            return FakeResponse(500, {})
        return FakeResponse(200, _history([]))
    res = send(make_backend(handler))
    assert res.outcome is Outcome.UNKNOWN


def test_redlock_graphql_error_reconciles_and_recovers():
    def handler(q, v):
        if "lnInvoicePaymentSend" in q:
            return FakeResponse(200, {"errors": [{"message": "ResourceAttemptsRedlockServiceError"}]})
        return FakeResponse(200, _history([_send_node("txRECOVER", amt=-22, fee=1)]))
    res = send(make_backend(handler))
    assert res.outcome is Outcome.SUCCESS
    assert res.tx_id == "txRECOVER"
    assert res.reconciled is True
    assert res.fee_sats == 1


def test_reconcile_excludes_already_known_tx():
    def handler(q, v):
        if "lnInvoicePaymentSend" in q:
            return FakeResponse(200, {"errors": [{"message": "redlock"}]})
        return FakeResponse(200, _history([_send_node("txOLD")]))
    res = send(make_backend(handler), known=frozenset({"txOLD"}))
    assert res.outcome is Outcome.UNKNOWN


def test_connect_error_is_definite_failure():
    def handler(q, v):
        raise httpx.ConnectError("refused")
    res = send(make_backend(handler, max_retries=1))
    assert res.outcome is Outcome.FAILURE


def test_read_timeout_reconciles_to_unknown():
    def handler(q, v):
        if "lnInvoicePaymentSend" in q:
            raise httpx.ReadTimeout("read timed out")
        return FakeResponse(200, _history([]))
    res = send(make_backend(handler))
    assert res.outcome is Outcome.UNKNOWN


def test_ambiguous_history_is_unknown():
    def handler(q, v):
        if "lnInvoicePaymentSend" in q:
            return FakeResponse(200, {"errors": [{"message": "redlock"}]})
        return FakeResponse(200, _history([_send_node("t1"), _send_node("t2")]))
    res = send(make_backend(handler))
    assert res.outcome is Outcome.UNKNOWN


# -- balance -------------------------------------------------------------
def test_balance_reads_btc_wallet():
    def handler(q, v):
        return FakeResponse(200, {"data": {"me": {"defaultAccount": {"wallets": [
            {"id": "w", "walletCurrency": "BTC", "balance": 123456},
            {"id": "u", "walletCurrency": "USD", "balance": 9}]}}}})
    assert make_backend(handler).balance() == 123456


def test_balance_none_on_http_error():
    assert make_backend(lambda q, v: FakeResponse(500, {})).balance() is None


def test_balance_none_on_graphql_error():
    be = make_backend(lambda q, v: FakeResponse(200, {"errors": [{"message": "bad"}]}))
    assert be.balance() is None


# -- a wallet ID that isn't on this key's account (audit, 17 Dec 2026) ------
# The configured ID used to fall back to the account's BTC wallet when it wasn't
# found. A key from another Blink account with the old ID kept (or a mistyped
# ID) then read another wallet: the wrong balance passed the connection check,
# and that wallet's "no payment with this hash" released a held row for resending.
def _other_account(**btc):
    return {"data": {"me": {"defaultAccount": {"wallets": [
        {"id": "other-btc", "walletCurrency": "BTC", **btc},
        {"id": "other-usd", "walletCurrency": "USD", "balance": 9}]}}}}


def test_balance_refuses_a_wallet_id_not_on_the_account():
    from kesa.backends.blink import WALLET_NOT_FOUND
    be = make_backend(lambda q, v: FakeResponse(200, _other_account(balance=123456)))
    assert be.balance() is None
    assert be.last_error == WALLET_NOT_FOUND


def test_status_never_reads_not_found_from_another_wallet():
    hash_ = "a" * 64
    be = make_backend(lambda q, v: FakeResponse(200, _other_account(transactionsByPaymentHash=[])))
    ws = be.status(hash_, 21)
    assert ws.outcome is Outcome.UNKNOWN
    assert not ws.not_found                    # a held row stays held


def test_history_never_reads_another_wallet():
    # The no-hash reconcile looks for an unrecorded send of this amount in the
    # wallet's history; another wallet's matching send must not count as ours.
    def handler(q, v):
        return FakeResponse(200, _other_account(transactions={
            "pageInfo": {"hasNextPage": False, "endCursor": None}, "edges": [_send_node("t1")]}))
    res = make_backend(handler)._find_unrecorded_payment("a@b.c", 21, 9999999990, frozenset())
    assert res["status"] == "error"


def test_a_malformed_wallet_list_does_not_blame_the_wallet_id():
    # Only a real list of wallets without ours means a wrong ID; an empty or
    # malformed answer gives no balance and no wallet-ID message.
    for wallets in ([], ["x", 5]):
        be = make_backend(lambda q, v, w=wallets: FakeResponse(
            200, {"data": {"me": {"defaultAccount": {"wallets": w}}}}))
        assert be.balance() is None
        assert be.last_error == ""


def test_a_usd_wallet_id_is_refused():
    # A USD wallet's balance is in cents (read as sats, the pre-run balance check
    # was wrong) and Blink pays from it by converting dollars. Kesa pays from the
    # BTC wallet only; a USD wallet ID is refused with its own message.
    from kesa.backends.blink import WALLET_NOT_BTC
    answer = {"data": {"me": {"defaultAccount": {"wallets": [
        {"id": "b", "walletCurrency": "BTC", "balance": 123456,
         "transactionsByPaymentHash": []},
        {"id": "w", "walletCurrency": "USD", "balance": 5000,
         "transactionsByPaymentHash": []}]}}}}
    be = make_backend(lambda q, v: FakeResponse(200, answer))
    assert be.balance() is None
    assert be.last_error == WALLET_NOT_BTC
    ws = be.status("a" * 64, 21)
    assert ws.outcome is Outcome.UNKNOWN and not ws.not_found
