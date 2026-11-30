"""Round 1 after the GUI dogfood: four fixes on and around the money path.

  1. The invoice is fetched FIRST and its payment hash written with the
     ``sending`` mark, before any pay call; held rows with a hash are asked
     about (Blink ``transactionsByPaymentHash``) on resume and via "Check with
     Blink"; rows without a hash behave exactly as before.
  2. /send refuses a payout that changed since Review (``review_state``).
  3. Plain messages for Blink refusals (API key spending limit / refused key /
     scope / wallet limit), all definite failures; the quiet-window refusal
     says when to try again.
  4. A payout with the same payout id and rows as an existing run goes
     straight to that run's resume view on Review.

Mock backends and fake HTTP clients only: ZERO real sends, no real Blink call.
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from kesa import runs  # noqa: E402
from kesa import timefmt  # noqa: E402
from conftest import FakeBackend, reviewed, stand_in_key

import kesa.serve as serve_mod
from kesa import held
from kesa.backends.base import bolt11_fields
from kesa.backends.blink import KEY_REFUSED, BlinkBackend, friendly_error
from kesa.config import Config
from kesa.csv_io import load_results, read_payouts, write_results
from kesa.models import Outcome, PayResult, PreparedPayment, WalletStatus
from kesa.planner import review_fingerprint
from kesa.runner import PreflightError, run
from kesa.serve import (RunManager, SendError, handle_check,
                        handle_check_get, handle_review, handle_send)

from bolt11_fakes import make_invoice  # noqa: E402


H1 = "11" * 32
H2 = "22" * 32
H3 = "33" * 32
SPEC = ("lnbc1pvjluezsp5zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zygspp5qqqsyqcyq5rqwz"
        "qfqqqsyqcyq5rqwzqfqqqsyqcyq5rqwzqfqypqdpl2pkx2ctnv5sxxmmwwd5kgetjypeh2ursdae8g6twv"
        "us8g6rfwvs8qun0dfjkxaq9qrsgq357wnc5r2ueh7ck6q93dj32dlqnls087fxdwk8qakdyafkq3yap9u"
        "s6v52vjjsrvywa6rt52cm9r9zqt8r2t7mlcwspyetp5h2tztugp9lfyql")


def test_bolt11_spec_vector_payment_hash():
    f = bolt11_fields(SPEC)
    assert f["payment_hash"] == "0001020304050607080900010203040506070809000102030405060708090102"
    assert f["expires_at"] == 1496314658 + 3600          # no x field: 1 hour


def test_bolt11_expiry_field_and_case_and_prefix():
    inv = make_invoice(H1, timestamp=1_700_000_000, expiry=600)
    f = bolt11_fields(inv)
    assert f == {"payment_hash": H1, "expires_at": 1_700_000_600}
    assert bolt11_fields(inv.upper()) == f
    assert bolt11_fields("lightning:" + inv) == f


def test_bolt11_rejects_bad_invoices():
    inv = make_invoice(H1)
    bad = inv[:-1] + ("q" if inv[-1] != "q" else "p")
    assert bolt11_fields(bad) is None                       # checksum
    assert bolt11_fields(inv[:10] + inv[10:].upper()) is None  # mixed case
    assert bolt11_fields(make_invoice("")) is None          # no payment hash
    assert bolt11_fields(make_invoice(H1, extra_hash=H2)) is None  # two hashes
    assert bolt11_fields("") is None and bolt11_fields("not an invoice") is None


# --------------------------------------------------------------------------- #
# 1a. The order change: invoice fetched first, hash recorded before any pay.  #
# --------------------------------------------------------------------------- #
class TwoStepBackend(FakeBackend):
    """prepare / pay_prepared / status, scripted. Every pay_prepared asserts the
    results file ALREADY holds the row as ``sending`` with this invoice's hash."""

    name = "blink"

    def __init__(self, results_path=None, *, hashes=None, fail_prepare=(),
                 raise_prepare=(), statuses=None, expiry=None, **kw):
        super().__init__(**kw)
        self.results_path = results_path
        self.hashes = dict(hashes or {})
        self.fail_prepare = set(fail_prepare)
        self.raise_prepare = set(raise_prepare)
        self.statuses = dict(statuses or {})
        self.expiry = expiry
        self.events = []
        self.status_calls = []

    def prepare(self, address, amount_sats, memo=""):
        self.events.append(("prepare", address))
        if self.results_path is not None and Path(self.results_path).exists():
            rec = next(r for r in load_results(self.results_path).values()
                       if r.row.address == address)
            assert rec.status != "sending"       # not marked before the invoice
        if address in self.raise_prepare:
            raise RuntimeError("boom")
        if address in self.fail_prepare:
            return None, "resolve failed: http 404"
        h = self.hashes.get(address, H1)
        exp = self.expiry if self.expiry is not None else int(time.time()) + 600
        return PreparedPayment(bolt11=f"lnbc-{address}", payment_hash=h,
                               expires_at=exp if h else None), ""

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        self.events.append(("pay", address))
        if self.results_path is not None:
            rec = next(r for r in load_results(self.results_path).values()
                       if r.row.address == address)
            assert rec.status == "sending"
            assert rec.payment_hash == prepared.payment_hash
        return FakeBackend.pay(self, address, amount_sats, "", known_tx_ids)

    def pay(self, *a, **k):                      # the runner must not use it
        raise AssertionError("runner must call prepare + pay_prepared")

    def status(self, payment_hash, amount_sats=None):
        self.status_calls.append(payment_hash)
        res = self.statuses.get(payment_hash)
        if isinstance(res, Exception):
            raise res
        return res or WalletStatus(outcome=Outcome.UNKNOWN, detail="Still pending in Blink.")


def _csv(tmp_path, text=None):
    p = tmp_path / "in.csv"
    p.write_text(text or ("address,amount_sats,memo,id\n"
                          "a@blink.sv,21,first,r1\n"
                          "b@blink.sv,50,second,r2\n"), encoding="utf-8")
    return read_payouts(p)


def test_hash_recorded_with_sending_before_any_pay(tmp_path):
    rows = _csv(tmp_path)
    out = tmp_path / "res.csv"
    be = TwoStepBackend(out, hashes={"a@blink.sv": H1, "b@blink.sv": H2})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert s.paid == 2
    assert be.events == [("prepare", "a@blink.sv"), ("pay", "a@blink.sv"),
                         ("prepare", "b@blink.sv"), ("pay", "b@blink.sv")]
    res = load_results(out)
    assert res["r1"].payment_hash == H1 and res["r2"].payment_hash == H2
    assert res["r1"].invoice_expires_at.endswith("Z")


def test_invoice_failure_is_a_definite_failure_never_marked_sending(tmp_path):
    rows = _csv(tmp_path)
    out = tmp_path / "res.csv"
    be = TwoStepBackend(out, fail_prepare={"a@blink.sv"}, raise_prepare={"b@blink.sv"})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert s.failed == 2 and [e for e in be.events if e[0] == "pay"] == []
    res = load_results(out)
    assert res["r1"].status == res["r2"].status == "failed"
    assert "resolve failed" in res["r1"].error and "invoice" in res["r2"].error
    assert res["r1"].payment_hash == ""


def test_retry_never_carries_an_old_hash(tmp_path):
    # A failed row with an old hash, retried by a one-step backend (no prepare):
    # its sending mark must NOT keep the old hash (a later check would look up
    # the wrong payment).
    rows = _csv(tmp_path)
    out = tmp_path / "res.csv"
    write_results(out, [])
    out.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error,"
                   "payment_hash,invoice_expires_at\n"
                   "a@blink.sv,21,first,r1,paid,tx1,0,,,,\n"
                   f"b@blink.sv,50,second,r2,failed,,,,no route,{H1},2026-01-01T00:00:00Z\n",
                   encoding="utf-8")
    seen = {}

    class OneStep(FakeBackend):
        def pay(self, address, amount_sats, memo="", known_tx_ids=frozenset()):
            seen["hash"] = load_results(out)["r2"].payment_hash
            seen["status"] = load_results(out)["r2"].status
            return super().pay(address, amount_sats, memo, known_tx_ids)

    run(rows, OneStep(), out, fee_buffer=0, confirm=True)
    assert seen == {"hash": "", "status": "sending"}
    assert load_results(out)["r2"].payment_hash == ""


def test_old_results_file_without_hash_columns_resumes_unchanged(tmp_path):
    rows = _csv(tmp_path)
    out = tmp_path / "res.csv"
    out.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
                   "a@blink.sv,21,first,r1,paid,tx1,0,,\n"
                   "b@blink.sv,50,second,r2,sending,,,,\n", encoding="utf-8")
    be = TwoStepBackend(out)
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert be.events == [] and be.status_calls == []      # nothing paid, nobody asked
    assert s.held == 1 and s.already_paid == 1
    res = load_results(out)
    assert res["r2"].status == "sending" and res["r1"].tx_id == "tx1"


# --------------------------------------------------------------------------- #
# 1b. Resume asks the wallet about held rows that carry a hash.               #
# --------------------------------------------------------------------------- #
def _held_file(out, status="sending", expires="2026-01-01T00:00:00Z", attempted=""):
    out.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error,"
                   "payment_hash,invoice_expires_at,attempted_at\n"
                   "a@blink.sv,21,first,r1,,,,,,,,\n"
                   f"b@blink.sv,50,second,r2,{status},,,,,{H2},{expires},{attempted}\n",
                   encoding="utf-8")


def test_resume_held_row_settled_in_wallet_becomes_paid(tmp_path):
    rows, out = _csv(tmp_path), tmp_path / "res.csv"
    _held_file(out)
    be = TwoStepBackend(out, statuses={H2: WalletStatus(
        outcome=Outcome.SUCCESS, tx_id="txB", fee_sats=1)})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert [e for e in be.events if e[0] == "pay"] == [("pay", "a@blink.sv")]
    r2 = load_results(out)["r2"]
    assert (r2.status, r2.tx_id, r2.fee_sats) == ("paid", "txB", "1")
    assert "paid per Blink" in r2.error and s.wallet_paid == 1 and s.held == 0
    # And never paid again.
    be2 = TwoStepBackend(out)
    run(rows, be2, out, fee_buffer=0, confirm=True)
    assert be2.events == [] and be2.status_calls == []


def test_resume_failed_and_expired_becomes_failed_but_is_not_paid_this_run(tmp_path):
    rows, out = _csv(tmp_path), tmp_path / "res.csv"
    _held_file(out, status="unknown", expires="2026-01-01T00:00:00Z",   # long expired
               attempted="2025-12-31T23:00:00Z")
    be = TwoStepBackend(out, statuses={H2: WalletStatus(outcome=Outcome.FAILURE)})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert ("pay", "b@blink.sv") not in be.events          # never in the same run
    assert load_results(out)["r2"].status == "failed" and s.wallet_failed == 1
    be2 = TwoStepBackend(out, hashes={"b@blink.sv": H3})
    run(rows, be2, out, fee_buffer=0, confirm=True)       # next run: retried
    assert ("pay", "b@blink.sv") in be2.events
    assert load_results(out)["r2"].payment_hash == H3     # a NEW invoice


@pytest.mark.parametrize("ws", [
    WalletStatus(outcome=Outcome.FAILURE),                      # not expired yet
    WalletStatus(outcome=Outcome.UNKNOWN, detail="Still pending in Blink."),
    WalletStatus(outcome=Outcome.UNKNOWN, detail="Blink has no payment with this hash."),
    RuntimeError("network"),
])
def test_resume_never_resends_pending_unknown_or_unexpired(tmp_path, ws):
    rows, out = _csv(tmp_path), tmp_path / "res.csv"
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _held_file(out, expires=future)
    be = TwoStepBackend(out, statuses={H2: ws})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert be.status_calls == [H2]
    assert ("pay", "b@blink.sv") not in be.events
    assert load_results(out)["r2"].status == "sending" and s.held == 1


def test_wallet_verdict_rules():
    now = datetime(2026, 11, 25, 21, 0, tzinfo=timezone.utc)
    ok = WalletStatus(outcome=Outcome.SUCCESS)
    bad = WalletStatus(outcome=Outcome.FAILURE)
    assert held.wallet_verdict(ok, "", now=now)[0] == held.OUTCOME_SENT
    sent = "2026-11-24T19:00:00Z"                     # over a day ago: the expiry decides
    assert held.wallet_verdict(bad, "2026-11-25T20:00:00Z", now=now,
                               attempted_at=sent)[0] == held.OUTCOME_NOT_SENT
    assert held.wallet_verdict(bad, "2026-11-25T20:00:00Z", now=now)[0] is None  # no send time
    out, msg = held.wallet_verdict(bad, "2026-11-25T20:59:00Z", now=now,
                                   attempted_at=sent)                      # within slack
    assert out is None
    assert "Check again after " + timefmt.stamp(datetime(2026, 11, 25, 21, 1, tzinfo=timezone.utc)) in msg
    assert held.wallet_verdict(bad, "", now=now)[0] is None               # no expiry known
    out, msg = held.wallet_verdict(WalletStatus(outcome=Outcome.UNKNOWN, detail="Still pending in Blink."),
                                   "2026-01-01T00:00:00Z", now=now)
    assert out is None and msg == "Still pending in Blink."             # pending: never final


# --------------------------------------------------------------------------- #
# 1c. Blink status(): transactionsByPaymentHash mapping (fake client).        #
# --------------------------------------------------------------------------- #
class _Resp:
    def __init__(self, code=200, payload=None):
        self.status_code, self._p = code, payload or {}
        self.headers, self.is_redirect = {}, False

    def json(self):
        return self._p


class _Client:
    def __init__(self, *responses):
        self.responses, self.posts = list(responses), []

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append(json)
        assert "lnInvoicePaymentSend" not in (json or {}).get("query", "")
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def close(self):
        pass


def _blink(client):
    be = BlinkBackend(Config(api_key="k", wallet_id="w1", api_url="https://api.blink.sv/graphql"),
                      client=client)
    be._sleep = lambda _s: None
    return be


def _txs(*txs):
    return _Resp(200, {"data": {"me": {"defaultAccount": {"wallets": [
        {"id": "w0", "walletCurrency": "USD", "transactionsByPaymentHash": [
            {"id": "usd", "direction": "SEND", "status": "SUCCESS",
             "settlementAmount": -1, "settlementFee": 0}]},
        {"id": "w1", "walletCurrency": "BTC", "transactionsByPaymentHash": list(txs)}]}}}})


def _tx(direction="SEND", status="SUCCESS", amount=-52, fee=2, tid="tx9"):
    return {"id": tid, "direction": direction, "status": status,
            "settlementAmount": amount, "settlementFee": fee}


@pytest.mark.parametrize("resp,outcome,detail", [
    (_txs(_tx()), Outcome.SUCCESS, "Paid."),
    (_txs(_tx(status="PENDING")), Outcome.UNKNOWN, "pending"),
    (_txs(_tx(status="FAILURE"), _tx("RECEIVE", "FAILURE", 52)), Outcome.FAILURE, "Failed"),
    (_txs(), Outcome.UNKNOWN, "no payment"),
    (_txs(_tx(amount=-40)), Outcome.UNKNOWN, "not 50"),
    (_txs(_tx(), _tx(tid="tx10")), Outcome.UNKNOWN, "unclear"),
    # The same invoice retried after a transient failure, then settled.
    (_txs(_tx(status="FAILURE", tid="tx8"), _tx("RECEIVE", "FAILURE", 52), _tx()),
     Outcome.SUCCESS, "Paid."),
    (_txs(_tx(status="SUCCESS"), _tx("RECEIVE", "FAILURE", 52)), Outcome.UNKNOWN, "unclear"),
    (_txs(_tx(status="SUCCESS"), _tx("RECEIVE", "SUCCESS", 2)), Outcome.UNKNOWN, "unclear"),
    (_txs(_tx(status="FAILURE"), _tx(status="PENDING", tid="t2")), Outcome.UNKNOWN, "pending"),
    (_txs(_tx("RECEIVE", "FAILURE", 52)), Outcome.UNKNOWN, "unclear"),
    (_Resp(401), Outcome.UNKNOWN, "refused"),
    (_Resp(500), Outcome.UNKNOWN, "HTTP 500"),
    (_Resp(200, {"errors": [{"message": "x"}]}), Outcome.UNKNOWN, "could not"),
])
def test_blink_status_mapping(resp, outcome, detail):
    client = _Client(resp)
    ws = _blink(client).status(H1, 50)
    assert ws.outcome is outcome and detail.lower() in ws.detail.lower()
    assert client.posts[0]["variables"] == {"hash": H1}
    assert "transactionsByPaymentHash" in client.posts[0]["query"]
    if outcome is Outcome.SUCCESS:
        assert (ws.tx_id, ws.fee_sats) == ("tx9", 2)       # the BTC wallet, not USD


def test_blink_status_bad_hash_or_network_never_raises():
    client = _Client()
    assert _blink(client).status("not-a-hash").outcome is Outcome.UNKNOWN
    assert client.posts == []                              # nothing asked
    import httpx
    assert _blink(_Client(httpx.ReadTimeout("t"))).status(H1).outcome is Outcome.UNKNOWN


# --------------------------------------------------------------------------- #
# 3. Plain messages for Blink refusals; definite failures, retried on resume.  #
# --------------------------------------------------------------------------- #
class _PayClient:
    """LNURL GETs (request) + one GraphQL send (post)."""

    def __init__(self, send_resp):
        self.send_resp, self.sends = send_resp, 0

    def request(self, method, url, **kw):
        if ".well-known/lnurlp" in url:
            return _Resp(200, {"tag": "payRequest", "callback": "https://ln.example.com/cb",
                               "minSendable": 1000, "maxSendable": 10**11})
        return _Resp(200, {"pr": make_invoice(H1, hrp="lnbc500n")})

    def post(self, url, json=None, headers=None, timeout=None):
        assert "lnInvoicePaymentSend" in json["query"]
        self.sends += 1
        return self.send_resp

    def close(self):
        pass


def _mut_fail(message, code="TRANSACTION_RESTRICTED"):
    return _Resp(200, {"data": {"lnInvoicePaymentSend": {
        "status": "FAILURE", "errors": [{"message": message, "code": code}],
        "transaction": None}}})


@pytest.mark.parametrize("resp,expect", [
    (_mut_fail("9 FAILED_PRECONDITION: ApplicationError - LimitError: daily spending limit exceeded"),
     "The API key's daily spending limit was reached."),
    (_mut_fail("weekly spending limit exceeded"), "The API key's weekly spending limit was reached."),
    (_mut_fail("Cannot transfer more than $1000.00 in 24 hours"),
     "The wallet's 24-hour limit was reached."),
    (_mut_fail("Payment amount '52' sats exceeds balance '40'", "INSUFFICIENT_BALANCE"),
     "Not enough balance – top up and resume."),
    # "500" in the amounts must not read as a transient 5xx (no retry loop).
    (_mut_fail("Payment amount '500' sats exceeds balance '20'", ""),
     "Not enough balance – top up and resume."),
    (_Resp(401), KEY_REFUSED),
    (_Resp(200, {"errors": [{"message": "Unexpected error occurred, please try again or contact "
                             "support if it persists (code: AuthorizationError: not authorized "
                             "to execute mutations)"}]}),
     "The API key can't send payments – it needs the Write scope."),
])
def test_blink_refusals_are_plain_definite_failures(monkeypatch, resp, expect):
    import kesa.backends.base as base
    monkeypatch.setattr(base, "_host_is_public", lambda h: True)
    client = _PayClient(resp)
    be = _blink(client)
    be.reconcile = False
    res = be.pay("bob@ln.example.com", 50)
    assert res.outcome is Outcome.FAILURE and res.error == expect
    assert client.sends == 1                              # one call, no retry loop


def test_friendly_error_leaves_other_messages_alone():
    assert friendly_error("Unable to find a route for payment.") is None
    assert friendly_error("") is None
    assert "—" not in KEY_REFUSED and " – " in KEY_REFUSED   # en dash, never em


def test_refused_key_explains_the_failed_balance_precheck(tmp_path):
    be = _blink(_Client(_Resp(401), _Resp(401)))
    assert be.balance() is None and be.last_error == KEY_REFUSED
    with pytest.raises(PreflightError, match="connect a new one in Settings"):
        run(_csv(tmp_path), be, tmp_path / "r.csv", fee_buffer=0, confirm=True,
            resolve=False)


# --------------------------------------------------------------------------- #
# 2. /send refuses a payout that changed since Review.                        #
# --------------------------------------------------------------------------- #
_KEY = "blink_secret_key_never_logged_R1"
_PW = "pw"


def _connect(tmp_path):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    _, res = serve_mod.handle_setup(
        {"api_key": _KEY, "wallet_id": "w1", "backend": "blink",
         "api_url": "https://api.blink.sv/graphql", "password": _PW}, cfg, kf)
    assert res["ok"] is True
    return cfg, kf


_PAYOUT = ("address,amount_sats,memo,id\r\n"
           "a@blink.sv,21,first,p-20261125-2100-abcd-1\r\n"
           "b@blink.sv,22,second,p-20261125-2100-abcd-2\r\n")


def _f(**kw):
    return {k: [v] for k, v in kw.items()}


def _send_form_of(page):
    m = re.search(r'<form method="post" action="/send">(.*?)</form>', page, re.S)
    assert m, "no send form"
    body = m.group(1)
    state = re.search(r'name="review_state" value="([0-9a-f]+)"', body).group(1)
    csv_text = re.search(r'<textarea name="payout_csv" hidden>(.*?)</textarea>', body, re.S).group(1)
    import html as _h
    return {"payout_csv": [_h.unescape(csv_text)], "review_state": [state],
            "confirm": ["send"], "password": [_PW]}


def _tripwire(*a, **k):
    pytest.fail("no key may be unlocked for a stale review")


def test_stale_review_is_refused_before_any_unlock(tmp_path):
    cfg, kf = _connect(tmp_path)
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\r\n"
                  "a@blink.sv,21,first,p-20261125-2100-abcd-1,paid,tx,0,,\r\n"
                  "b@blink.sv,22,second,p-20261125-2100-abcd-2,sending,,,,\r\n",
                  encoding="utf-8")
    _, page = handle_review(_f(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0})
    assert 'action="/send"' not in page                      # nothing to send yet
    # "It didn't go out" in another tab: row 2 becomes failed -> to pay.
    old = review_fingerprint(read_payouts_text(_PAYOUT), load_results(rp))
    text = rp.read_text(encoding="utf-8").replace(",sending,,,,", ",failed,,,,marked not sent")
    rp.write_text(text, encoding="utf-8")
    form = {"payout_csv": [_PAYOUT], "review_state": [old], "confirm": ["send"],
            "password": [_PW]}
    mgr = RunManager(synchronous=True)
    status, page = handle_send(form, cfg, kf, {"fee_buffer": 0}, mgr,
                               backend_builder=_tripwire)
    assert status == 200 and "changed since you reviewed it" in page
    assert "Nothing was sent" in page and 'action="/send"' in page     # on Review again
    assert load_results(rp)["p-20261125-2100-abcd-2"].status == "failed"
    # A fresh review of the same payout sends normally.
    _, page = handle_review(_f(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0})
    be = FakeBackend()
    r, _ = handle_send(_send_form_of(page), cfg, kf, {"fee_buffer": 0}, mgr,
                       backend_builder=lambda *a, **k: be)
    assert r == "redirect" and [c["address"] for c in be.pay_calls] == ["b@blink.sv"]


def read_payouts_text(text):
    return serve_mod._rows_from_csv_text(text)


def test_send_without_review_state_is_refused(tmp_path):
    cfg, kf = _connect(tmp_path)
    status, page = handle_send(_f(payout_csv=_PAYOUT, confirm="send", password=_PW), cfg, kf,
                               {"fee_buffer": 0}, RunManager(synchronous=True),
                               backend_builder=_tripwire)
    assert "changed since you reviewed it" in page
    assert not runs.results_path_for_payout(cfg, _PAYOUT).exists()


def test_runner_rechecks_review_state_under_the_lock(tmp_path):
    rows, out = _csv(tmp_path), tmp_path / "res.csv"
    be = FakeBackend()
    with pytest.raises(PreflightError, match="changed since you reviewed it"):
        run(rows, be, out, fee_buffer=0, confirm=True, expect_state="0" * 32)
    assert be.pay_calls == [] and not out.exists()
    good = review_fingerprint(rows, {})
    run(rows, be, out, fee_buffer=0, confirm=True, expect_state=good)
    assert len(be.pay_calls) == 2


# --------------------------------------------------------------------------- #
# 4. Same payout id + same rows as an existing run -> that run's resume view. #
# --------------------------------------------------------------------------- #
def _partial_run(cfg, kf):
    """Send _PAYOUT with row 2 failing: a real unfinished run in runs/."""
    be = FakeBackend(pays={"b@blink.sv": PayResult(outcome=Outcome.FAILURE, error="no route")})
    r, _ = handle_send(reviewed(_f(payout_csv=_PAYOUT, confirm="send", password=_PW), cfg),
                       cfg, kf, {"fee_buffer": 0}, RunManager(synchronous=True),
                       backend_builder=lambda *a, **k: be)
    assert r == "redirect"
    return runs.results_path_for_payout(cfg, _PAYOUT)


def test_same_payout_id_different_bytes_resumes_that_run(tmp_path):
    cfg, kf = _connect(tmp_path)
    rp = _partial_run(cfg, kf)
    resaved = _PAYOUT.replace("\r\n", "\n").replace("first", '"first"')  # a spreadsheet re-save
    # The same payout in other bytes is the same job: the same results file.
    assert runs.results_path_for_payout(cfg, resaved) == rp
    _, page = handle_review(_f(payout_csv=resaved), cfg, kf, {"fee_buffer": 0})
    assert "Resuming" in page and "Unfinished run" not in page
    assert "Send 1 payment," in page
    form = _send_form_of(page)
    assert runs.results_path_for_payout(cfg, form["payout_csv"][0]) == rp
    be = FakeBackend()
    r, _ = handle_send(form, cfg, kf, {"fee_buffer": 0}, RunManager(synchronous=True),
                       backend_builder=lambda *a, **k: be)
    assert r == "redirect" and [c["address"] for c in be.pay_calls] == ["b@blink.sv"]


def test_same_payout_id_fully_paid_shows_already_paid(tmp_path):
    cfg, kf = _connect(tmp_path)
    be = FakeBackend()
    handle_send(reviewed(_f(payout_csv=_PAYOUT, confirm="send", password=_PW), cfg),
                cfg, kf, {"fee_buffer": 0}, RunManager(synchronous=True),
                backend_builder=lambda *a, **k: be)
    _, page = handle_review(_f(payout_csv=_PAYOUT.replace("\r\n", "\n")), cfg, kf,
                            {"fee_buffer": 0})
    assert "Already paid" in page and 'action="/send"' not in page


def test_same_payout_id_with_changed_rows_keeps_the_warning(tmp_path):
    cfg, kf = _connect(tmp_path)
    _partial_run(cfg, kf)
    changed = _PAYOUT.replace("b@blink.sv,22", "b@blink.sv,23")
    _, page = handle_review(_f(payout_csv=changed), cfg, kf, {"fee_buffer": 0})
    # Its stamped ids already have a run: no send form (it could pay them again).
    assert "Resuming" not in page and 'action="/send"' not in page
    assert "already in another run" in page


# --------------------------------------------------------------------------- #
# 1d. "Check with Blink" (GET page + POST /check): read-only, never sends.    #
# --------------------------------------------------------------------------- #
@pytest.fixture
def held_run(tmp_path):
    cfg, kf = _connect(tmp_path)
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error,"
                  "payment_hash,invoice_expires_at,attempted_at\r\n"
                  f"a@blink.sv,21,first,p-20261125-2100-abcd-1,sending,,,,,{H1},"
                  "2026-11-25T21:10:00Z,2026-11-24T21:00:00Z\r\n"
                  "b@blink.sv,22,second,p-20261125-2100-abcd-2,unknown,,,,timed out,,,\r\n",
                  encoding="utf-8")
    t = time.time()                       # just written: the quiet window must not apply
    os.utime(rp, (t, t))
    rid = rp.name[len("kesa-run-"):-len(".results.csv")]
    return cfg, kf, rp, rid


class StatusOnly:
    def __init__(self, ws):
        self.ws, self.calls, self.closed = ws, [], False

    def status(self, h, amount_sats=None):
        self.calls.append((h, amount_sats))
        return self.ws

    def pay(self, *a, **k):
        raise AssertionError("never sends")

    pay_prepared = prepare = pay

    def close(self):
        self.closed = True


def _check_form(rid, h=H1, **over):
    f = {"run_id": rid, "row": "1", "row_id": "p-20261125-2100-abcd-1",
         "address": "a@blink.sv", "amount": "21", "payment_hash": h, "password": _PW}
    f.update(over)
    return {k: [v] for k, v in f.items()}


_LATER = datetime(2026, 11, 25, 22, 0, tzinfo=timezone.utc)


def test_check_settled_marks_paid_with_tx(held_run):
    cfg, kf, rp, rid = held_run
    be = StatusOnly(WalletStatus(outcome=Outcome.SUCCESS, tx_id="txA", fee_sats=0))
    r, loc = handle_check(_check_form(rid), cfg, kf, {}, RunManager(synchronous=True),
                          backend_builder=lambda *a, **k: be, now=_LATER)
    assert (r, loc) == ("redirect", f"/report/{rid}")
    assert be.calls == [(H1, 21)] and be.closed
    rec = load_results(rp)["p-20261125-2100-abcd-1"]
    assert (rec.status, rec.tx_id) == ("paid", "txA") and "per Blink" in rec.error
    assert load_results(rp)["p-20261125-2100-abcd-2"].status == "unknown"   # untouched


def test_check_failed_expired_marks_failed_unexpired_changes_nothing(held_run):
    cfg, kf, rp, rid = held_run
    be = StatusOnly(WalletStatus(outcome=Outcome.FAILURE))
    early = datetime(2026, 11, 25, 21, 5, tzinfo=timezone.utc)
    r, page = handle_check(_check_form(rid), cfg, kf, {}, RunManager(synchronous=True),
                           backend_builder=lambda *a, **k: be, now=early)
    assert r == 200 and "Nothing changed" in page
    assert "Check again after " + timefmt.stamp(datetime(2026, 11, 25, 21, 12, tzinfo=timezone.utc)) in page
    assert load_results(rp)["p-20261125-2100-abcd-1"].status == "sending"
    r, _ = handle_check(_check_form(rid), cfg, kf, {}, RunManager(synchronous=True),
                        backend_builder=lambda *a, **k: be, now=_LATER)
    assert r == "redirect"
    assert load_results(rp)["p-20261125-2100-abcd-1"].status == "failed"


def test_check_pending_changes_nothing(held_run):
    cfg, kf, rp, rid = held_run
    before = rp.read_bytes()
    be = StatusOnly(WalletStatus(outcome=Outcome.UNKNOWN, detail="Still pending in Blink."))
    r, page = handle_check(_check_form(rid), cfg, kf, {}, RunManager(synchronous=True),
                           backend_builder=lambda *a, **k: be, now=_LATER)
    assert r == 200 and "Still pending in Blink. Nothing changed." in page
    assert rp.read_bytes() == before


def test_check_refusals_build_no_backend(held_run):
    cfg, kf, rp, rid = held_run
    mgr = RunManager(synchronous=True)
    nob = lambda *a, **k: pytest.fail("no backend")  # noqa: E731
    # no password
    _, page = handle_check(_check_form(rid, password=""), cfg, kf, {}, mgr, backend_builder=nob)
    assert "Enter your password" in page
    # stale hash (the row was sent again since the page was shown)
    _, page = handle_check(_check_form(rid, h=H2), cfg, kf, {}, mgr, backend_builder=nob)
    assert "sent again" in page
    # a row without a hash
    _, page = handle_check(_check_form(rid, row="2", row_id="p-20261125-2100-abcd-2",
                                       address="b@blink.sv", amount="22"),
                           cfg, kf, {}, mgr, backend_builder=nob)
    assert "no payment hash" in page
    # bad hash / bad run id
    assert handle_check(_check_form(rid, h="zz"), cfg, kf, {}, mgr, backend_builder=nob)[0] == 400
    assert handle_check(_check_form("../../x"), cfg, kf, {}, mgr, backend_builder=nob)[0] == 404
    # a run in flight holds the lock
    with mgr.exclusive():
        _, page = handle_check(_check_form(rid), cfg, kf, {}, mgr, backend_builder=nob)
    assert "in progress" in page


def test_check_wrong_password_changes_nothing(held_run):
    cfg, kf, rp, rid = held_run
    before = rp.read_bytes()
    _, page = handle_check(_check_form(rid, password="nope"), cfg, kf, {},
                           RunManager(synchronous=True))     # the REAL unlock
    assert "Wrong password" in page and "Nothing changed" in page and "nope" not in page
    assert rp.read_bytes() == before


def test_check_links_only_for_rows_with_a_hash(held_run):
    cfg, kf, rp, rid = held_run
    page = serve_mod.render_report_page(rp, run_active=False, held_run_id=rid)
    assert page.count("Check with Blink") == 1 and f"/check/{rid}/1" in page
    assert f"/check/{rid}/2" not in page
    _, page = handle_review(_f(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0})
    assert f"/check/{rid}/1" in page and f"/check/{rid}/2" not in page
    status, page = handle_check_get(cfg, rid, "1", {}, RunManager(synchronous=True))
    assert status == 200 and 'action="/check"' in page and "nothing is sent" in page
    status, page = handle_check_get(cfg, rid, "2", {}, RunManager(synchronous=True))
    assert "no payment hash" in page and 'action="/check"' not in page


def test_insufficient_balance_mid_run_is_failed_not_held_and_retried(tmp_path):
    rows, out = _csv(tmp_path), tmp_path / "res.csv"
    broke = PayResult(outcome=Outcome.FAILURE, error=friendly_error(
        "Payment amount '52' sats exceeds balance '40'", "INSUFFICIENT_BALANCE"))
    _, s = run(rows, FakeBackend(pays={"b@blink.sv": broke}), out, fee_buffer=0, confirm=True)
    r2 = load_results(out)["r2"]
    assert (r2.status, r2.error) == ("failed", "Not enough balance – top up and resume.")
    assert s.failed == 1 and s.unknown == 0 and s.held == 0
    be = FakeBackend()                       # topped up: the resume retries it
    run(rows, be, out, fee_buffer=0, confirm=True)
    assert [c["address"] for c in be.pay_calls] == ["b@blink.sv"]


# --------------------------------------------------------------------------- #
# Audit fixes.                                                                #
# --------------------------------------------------------------------------- #
from kesa.models import ResolveResult  # noqa: E402


@pytest.mark.parametrize("first", [
    PayResult(outcome=Outcome.SUCCESS, tx_id="tx1", fee_sats=0, settled_at="x"),   # paid
    PayResult(outcome=Outcome.UNKNOWN, error="timeout"),                           # held
])
def test_unresolvable_paid_or_held_row_is_never_paid_again(tmp_path, first):
    rows, out = _csv(tmp_path), tmp_path / "res.csv"
    run(rows, FakeBackend(pays={"a@blink.sv": first}), out, fee_buffer=0, confirm=True)
    status = load_results(out)["r1"].status
    # The payee's LNURL server is down on the resume...
    run(rows, FakeBackend(resolves={"a@blink.sv": ResolveResult(ok=False, detail="down")}),
        out, fee_buffer=0, confirm=True)
    assert load_results(out)["r1"].status == status           # never "skipped"
    be = FakeBackend()                                        # ...and back again
    run(rows, be, out, fee_buffer=0, confirm=True)
    assert all(c["address"] != "a@blink.sv" for c in be.pay_calls)


def test_changed_input_never_overwrites_a_paid_record(tmp_path):
    out = tmp_path / "res.csv"
    run(_csv(tmp_path), FakeBackend(), out, fee_buffer=0, confirm=True)
    changed = _csv(tmp_path, "address,amount_sats,memo,id\n"
                             "z@blink.sv,99,first,r1\nb@blink.sv,50,second,r2\n")
    be = FakeBackend()
    with pytest.raises(PreflightError) as exc:      # round 4a: refused outright
        run(changed, be, out, fee_buffer=0, confirm=True)
    assert exc.value.kind == "mismatch"
    r1 = load_results(out)["r1"]
    assert (r1.status, r1.row.address, r1.tx_id) == ("paid", "a@blink.sv", "tx-a@blink.sv-21")
    assert be.pay_calls == []


def test_shared_invoice_is_refused_before_sending(tmp_path):
    rows = _csv(tmp_path, "address,amount_sats,memo,id\n"
                          "a@blink.sv,21,x,r1\na@blink.sv,21,y,r2\n")
    out = tmp_path / "res.csv"
    be = TwoStepBackend(out, hashes={"a@blink.sv": H1})      # the payee caches one invoice
    run(rows, be, out, fee_buffer=0, confirm=True)
    res = load_results(out)
    assert res["r1"].status == "paid"
    assert res["r2"].status == "failed" and res["r2"].error == held.SHARED_INVOICE
    assert be.events.count(("pay", "a@blink.sv")) == 1


@pytest.mark.parametrize("other", [
    f"a@blink.sv,21,first,r1,paid,txZ,0,,,{H2},2026-01-01T00:00:00Z",   # same hash
    "a@blink.sv,21,first,r1,paid,txB,0,,,,",                          # same tx id
])
def test_wallet_check_never_credits_another_rows_payment(tmp_path, other):
    rows, out = _csv(tmp_path), tmp_path / "res.csv"
    out.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error,"
                   "payment_hash,invoice_expires_at\n" + other + "\n"
                   f"b@blink.sv,50,second,r2,unknown,,,,,{H2},2026-01-01T00:00:00Z\n",
                   encoding="utf-8")
    be = TwoStepBackend(out, statuses={H2: WalletStatus(outcome=Outcome.SUCCESS, tx_id="txB")})
    run(rows, be, out, fee_buffer=0, confirm=True)
    assert load_results(out)["r2"].status == "unknown"


def test_check_never_credits_another_rows_payment(held_run):
    cfg, kf, rp, rid = held_run
    text = rp.read_text(encoding="utf-8").replace(
        "unknown,,,,timed out,,", "paid,txA,0,,,,")
    rp.write_text(text, encoding="utf-8")
    before = rp.read_bytes()
    be = StatusOnly(WalletStatus(outcome=Outcome.SUCCESS, tx_id="txA", fee_sats=0))
    r, page = handle_check(_check_form(rid), cfg, kf, {}, RunManager(synchronous=True),
                           backend_builder=lambda *a, **k: be, now=_LATER)
    assert r == 200 and "already recorded on another row" in page
    assert rp.read_bytes() == before


def test_send_refuses_a_resaved_payout_whose_run_exists(tmp_path):
    # Reviewed while that payout's own run was in flight (so the review could
    # not see it), sent after the run ended: refused, nobody paid twice.
    cfg, kf = _connect(tmp_path)
    resaved = _PAYOUT.replace("\r\n", "\n")
    stale = reviewed(_f(payout_csv=resaved, confirm="send", password=_PW), cfg)
    _partial_run(cfg, kf)
    status, page = handle_send(stale, cfg, kf, {"fee_buffer": 0},
                               RunManager(synchronous=True), backend_builder=_tripwire)
    assert "changed since you reviewed it" in page and "Nothing was sent" in page
    assert "Review and send" in page and "Resuming" in page   # that run's resume view
    assert runs.results_path_for_payout(cfg, resaved) == runs.results_path_for_payout(cfg, _PAYOUT)


def test_send_refuses_when_the_payout_id_has_two_runs(tmp_path):
    # A second run file in runs/ holding the same rows (copied in by hand, say):
    # /send must not pay everyone a third time.
    cfg, kf = _connect(tmp_path)
    _partial_run(cfg, kf)
    first_run = runs.results_path_for_payout(cfg, _PAYOUT)
    second = first_run.parent / ("kesa-run-" + "0" * 32 + ".results.csv")
    assert second != first_run
    second.write_text(
        "address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\r\n"
        "b@blink.sv,22,second,p-20261125-2100-abcd-2,failed,,,,x\r\n"
        "a@blink.sv,21,first,p-20261125-2100-abcd-1,paid,tx,0,,\r\n", encoding="utf-8")
    resaved = _PAYOUT.replace("\r\n", "\n")
    status, page = handle_send(reviewed(_f(payout_csv=resaved, confirm="send", password=_PW), cfg),
                               cfg, kf, {"fee_buffer": 0}, RunManager(synchronous=True),
                               backend_builder=_tripwire)
    assert "already in another run" in page and "Nothing was sent" in page


def test_cli_exits_1_when_a_wallet_check_turns_a_row_failed(tmp_path, monkeypatch):
    from kesa import cli
    csv = tmp_path / "in.csv"
    csv.write_text("address,amount_sats,memo,id\na@blink.sv,21,first,r1\n"
                   "b@blink.sv,50,second,r2\n", encoding="utf-8")
    from kesa import runs
    out = runs.results_path_for_payout(tmp_path / "kesa.toml",
                                       csv.read_text(encoding="utf-8"))
    out.parent.mkdir()
    _held_file(out, status="unknown", expires="2026-01-01T00:00:00Z",
               attempted="2025-12-31T23:00:00Z")
    text = out.read_text(encoding="utf-8").replace("a@blink.sv,21,first,r1,,",
                                                   "a@blink.sv,21,first,r1,paid,")
    out.write_text(text, encoding="utf-8")
    be = TwoStepBackend(out, statuses={H2: WalletStatus(outcome=Outcome.FAILURE)})
    monkeypatch.setattr(cli, "build_backend", lambda config: be)
    stand_in_key(monkeypatch, tmp_path)
    monkeypatch.setenv("BLINK_WALLET_ID", "w1")
    monkeypatch.chdir(tmp_path)
    rc = cli.main(["pay", str(csv), "--confirm", "--no-resolve"])
    assert rc == 1 and be.events == []                   # nothing sent this run
    assert load_results(out)["r2"].status == "failed"
