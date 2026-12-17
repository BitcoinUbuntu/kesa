"""The fixes for the independent audit of the NWC backend (notes/nwc-audit.md).

1. A refusal that arrives first is not taken as final (the relay delivered the
   request twice; one copy was refused, the other paid).
2. "No such payment" from a wallet that didn't make the send, or whose lookup
   can't see its own payments, never leads to a resend.
3. A wallet's "failed" is final only once the invoice has expired.
4. A hostile relay or odd settings can't crash a run.
5. An NWC string is never sent to Blink as an API key.
6. Silence never pushes the connection down to NIP-04.
Plus: an invoice reused from an earlier payout is never sent, and "slow down"
slows the next request instead of failing every row after it.
"""

from __future__ import annotations

import json
import socket

import pytest

from kesa import backends, held, keystore
from kesa import serve as serve_mod
from kesa.backends.nwc import NOT_FOUND_WORDS, NwcBackend
from kesa.backends.relay import RelayConnection
from kesa.config import Config, ConfigError, NWC_AS_BLINK_KEY
from kesa.csv_io import ResultRecord, load_results, write_results
from kesa.keystore import Credential, KeystoreError
from kesa.models import Outcome, PayoutRow, PreparedPayment, WalletStatus
from kesa.runner import _confirm_not_sent, run

from nwc_fakes import ALL_METHODS, make_backend, world

PASSWORD = "correct horse battery"


@pytest.fixture
def w():
    clock, wallet, relay = world()
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 1_000_000
    return clock, wallet, relay, be


def _pay(be, wallet, amount=1000):
    p = wallet.invoice(amount)
    return p, be.pay_prepared(p, "bob@example.com", amount)


# --------------------------------------------------------------------------- #
# 1. Two copies of one request: a refusal first, the payment after            #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("code", ["QUOTA_EXCEEDED", "INSUFFICIENT_BALANCE", "RATE_LIMITED"])
def test_the_audits_double_pay_now_reads_as_paid(w, code):
    clock, wallet, relay, be = w
    relay.redeliver_request = True                 # the relay hands the wallet two copies
    wallet.skip_repeats, wallet.repeat_code = False, code
    wallet.pay_reply_delay = 4.0                   # the real payment answers after 4 s ...
    relay.repeat_delay = 0.0                       # ... the copy is refused at once
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS and res.tx_id == p.payment_hash
    assert wallet.paid_count == 1 and relay.publishes_of("pay_invoice") == 1


def test_payment_answer_after_the_grace_window_is_found_by_the_lookup(w):
    clock, wallet, relay, be = w
    relay.redeliver_request = True
    wallet.skip_repeats = False
    wallet.pay_reply_delay, relay.repeat_delay = 30.0, 0.0   # longer than the grace window
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS and res.reconciled


def test_payment_still_pending_after_a_refusal_is_held(w):
    clock, wallet, relay, be = w
    relay.redeliver_request = True
    wallet.skip_repeats = False
    wallet.pay_record_state = "pending"            # the first copy is still in flight
    wallet.pay_reply_delay, relay.repeat_delay = 300.0, 0.0
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN          # never FAILURE: it may yet settle
    assert relay.publishes_of("pay_invoice") == 1


@pytest.mark.parametrize("code", ["QUOTA_EXCEEDED", "INSUFFICIENT_BALANCE", "RATE_LIMITED"])
def test_a_race_refusal_with_no_proof_the_lookup_sees_payments_is_held(w, code):
    # Re-audit R3: a lookup that can't see payments the wallet made answers
    # "no record" even for the paying copy. Without proof it can, held.
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = f"error:{code}", None
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN
    assert relay.publishes_of("pay_invoice") == 1


@pytest.mark.parametrize("code", ["RESTRICTED", "UNAUTHORIZED", "NOT_IMPLEMENTED",
                                  "UNSUPPORTED_ENCRYPTION"])
def test_other_refusals_with_no_record_are_not_sent(w, code):
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = f"error:{code}", None
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE


def test_the_run_doesnt_stop_when_the_lookup_proves_it_paid(w):
    # Re-audit R5.
    clock, wallet, relay, be = w
    relay.redeliver_request = True
    wallet.skip_repeats = False
    wallet.pay_reply_delay, relay.repeat_delay = 30.0, 0.0
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS and not be.stopped_reason


def test_the_runner_asks_nobody_after_a_stop(tmp_path, w):
    # Re-audit R5: after a stop, no invoice is fetched for the rest of the run.
    clock, wallet, relay, be = w
    fetched = []

    class B(NwcBackend):
        def prepare(self, address, amount_sats, memo=""):
            fetched.append(address)
            return wallet.invoice(amount_sats), ""
    b = B(Config(backend="nwc", nwc_uri=wallet.uri()), relay_factory=relay.factory, clock=clock)
    wallet.pay_action = "error:RESTRICTED"
    rows = [PayoutRow(address=f"p{i}@x.y", amount_sats=10, row_id=f"r{i}", line_no=i + 1)
            for i in range(3)]
    out = tmp_path / "r.results.csv"
    run(rows, b, out, fee_buffer=0, confirm=True, resolve=False, report=False)
    recs = list(load_results(out).values())
    assert fetched == ["p0@x.y"] and [r.status for r in recs] == ["failed"] * 3
    assert recs[2].error.startswith("Not sent: the wallet refused an earlier payment")


def test_retry_time_has_a_date(w):
    # Re-audit R6: Alby invoices last a day, so "after 14:35" alone is unclear.
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = "error:PAYMENT_FAILED", "failed"
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN
    import re
    assert re.search(r"after \d{1,2} [A-Z][a-z]{2} \d{4}, \d{2}:\d{2} \(UTC", res.error)


def test_two_different_answers_make_it_unclear(w):
    clock, wallet, relay, be = w
    relay.redeliver_request = True
    wallet.skip_repeats, wallet.repeat_code = False, "INTERNAL"
    wallet.pay_action, wallet.record_as = "error:QUOTA_EXCEEDED", None
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN


def test_a_refusal_without_a_way_to_look_it_up_is_held_and_stops_the_run():
    clock, wallet, relay = world(methods=("pay_invoice", "get_balance", "get_info"))
    be = make_backend(wallet, relay, clock)
    wallet.pay_action = "error:QUOTA_EXCEEDED"
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN and "can't look payments up" in res.error
    p2, res2 = _pay(be, wallet)
    assert res2.outcome is Outcome.FAILURE and res2.error.startswith("Not sent")
    assert relay.publishes_of("pay_invoice") == 1


def test_slow_down_pauses_before_the_next_request_and_never_resends(w):
    clock, wallet, relay, be = w
    wallet.pay_action = "error:RATE_LIMITED"
    _pay(be, wallet)
    wallet.pay_action = "pay"
    before = clock.t
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS
    assert clock.t - before >= be.rate_pause_start
    assert relay.publishes_of("pay_invoice") == 2 and not be.stopped_reason


# --------------------------------------------------------------------------- #
# 2. "No such payment" from the wrong wallet, or a wallet that can't see it   #
# --------------------------------------------------------------------------- #
H = "ab" * 32


LIVE = "2999-01-01T00:00:00Z"          # the invoice could still be paid
EXPIRED = "2020-01-01T00:00:00Z"       # it can't any more


def _held(wallet_col: str, status="failed", error="marked not sent after wallet check",
          expires=LIVE, attempted=""):
    return ResultRecord(row=PayoutRow(address="a@x.y", amount_sats=10, row_id="r1"),
                        status=status, error=error, payment_hash=H, wallet=wallet_col,
                        invoice_expires_at=expires, attempted_at=attempted)


class _Backend:
    """A backend whose status() answers ``ws``."""

    def __init__(self, name, ident, ws, covers="no such check"):
        self.name, self.wallet_identity, self._ws = name, ident, ws
        self.not_found_is_final = name == "blink"      # as the real backends say
        if covers != "no such check":
            self.lookup_covers_payments = lambda records: covers

    def status(self, h, amount):
        return self._ws


NOT_FOUND = WalletStatus(outcome=Outcome.UNKNOWN, detail="none", not_found=True)
FAILED = WalletStatus(outcome=Outcome.FAILURE, detail="failed")


@pytest.mark.parametrize("ws", [NOT_FOUND, FAILED])
def test_another_wallets_no_record_never_resends_while_the_invoice_lives(ws):
    nwc = _Backend("nwc", "pub-1", ws)
    blink_ref = backends.wallet_ref(_Backend("blink", "w1", ws))
    assert _confirm_not_sent(_held(blink_ref), 10, [], nwc)[0] == "hold"
    assert _confirm_not_sent(_held(""), 10, [], nwc)[0] == "hold"        # before the column: Blink
    other_nwc = backends.wallet_ref(_Backend("nwc", "pub-2", ws))
    verdict, why = _confirm_not_sent(_held(other_nwc, attempted=_now_iso()), 10, [], nwc)
    assert verdict == "hold" and "another wallet" in why and "30 days" in why
    # Once the 30-day limit has passed, the person's own mark decides (no dead end).
    assert _confirm_not_sent(_held(other_nwc, expires=EXPIRED, attempted=EXPIRED), 10, [],
                             nwc)[0] == "send"


def test_a_current_wallet_that_cant_be_identified_is_not_the_same():
    nwc = _Backend("nwc", "", NOT_FOUND)            # no identity: wallet_ref is ""
    recorded = backends.wallet_ref(_Backend("nwc", "pub-1", NOT_FOUND))
    assert held.other_wallet(recorded, "", "blink") == held.OTHER_WALLET
    assert _confirm_not_sent(_held(recorded), 10, [], nwc)[0] == "hold"


def test_a_wallet_that_cant_be_asked_releases_on_the_persons_mark_after_expiry():
    cant = WalletStatus(outcome=Outcome.UNKNOWN, detail="can't", cannot_check=True)
    nwc = _Backend("nwc", "pub-1", cant)
    mine = backends.wallet_ref(nwc)
    verdict, why = _confirm_not_sent(_held(mine), 10, [], nwc)
    assert verdict == "hold" and "can't look payments up" in why
    assert _confirm_not_sent(_held(mine, expires=EXPIRED, attempted=EXPIRED), 10, [],
                             nwc)[0] == "send"


def test_the_same_wallet_still_decides():
    # An NWC wallet's own "no record" is never final on its own: it waits.
    nwc = _Backend("nwc", "pub-1", NOT_FOUND)
    mine = backends.wallet_ref(nwc)
    assert _confirm_not_sent(_held(mine), 10, [], nwc)[0] == "hold"
    blink = _Backend("blink", "w1", NOT_FOUND)
    assert _confirm_not_sent(_held(""), 10, [], blink)[0] == "send"      # old Blink rows: as before


@pytest.mark.parametrize("covers", [False, None])
def test_no_record_without_proof_the_lookup_sees_payments_waits_for_expiry(covers):
    # None: a new wallet's first payout, nothing to tell either way (re-audit R2).
    nwc = _Backend("nwc", "pub-1", NOT_FOUND, covers=covers)
    mine = backends.wallet_ref(nwc)
    verdict, why = _confirm_not_sent(_held(mine), 10, [], nwc)
    assert verdict == "hold" and "isn't proof" in why
    assert _confirm_not_sent(_held(mine, expires=EXPIRED, attempted=EXPIRED), 10, [],
                             nwc)[0] == "send"
    # Even a wallet proven to see payments it made may record one only once it
    # completes: its "no record" waits for expiry too (review of the final fixes).
    proven = _Backend("nwc", "pub-1", NOT_FOUND, covers=True)
    assert _confirm_not_sent(_held(mine), 10, [], proven)[0] == "hold"
    assert _confirm_not_sent(_held(mine, expires=EXPIRED, attempted=EXPIRED), 10, [],
                             proven)[0] == "send"


@pytest.mark.parametrize("ws", [
    WalletStatus(outcome=Outcome.UNKNOWN, detail="Still pending in the wallet.",
                 knows_payment=True),
    WalletStatus(outcome=Outcome.UNKNOWN, knows_payment=True,
                 detail="The wallet says it was paid but gave no proof. Check your wallet."),
    WalletStatus(outcome=Outcome.UNKNOWN, knows_payment=True,
                 detail="The wallet shows 500 sats for this hash, not 10."),
])
def test_another_wallet_that_knows_the_payment_is_never_overridden(ws):
    # Final check F1: a new connection to the SAME wallet counts as another
    # wallet; if it says pending or "paid, no proof", the person's mark must
    # not resend it, even after the invoice has expired.
    nwc = _Backend("nwc", "pub-1:client-2", ws)
    first_connection = backends.wallet_ref(_Backend("nwc", "pub-1:client-1", ws))
    for expires in (LIVE, EXPIRED):
        verdict, why = _confirm_not_sent(_held(first_connection, expires=expires), 10, [], nwc)
        assert verdict == "hold" and ws.detail.rstrip(".") in why
        assert "won\u2019t resend it while your wallet shows this payment" in why
        assert "It went out" in why                    # a way out, never a dead end


@pytest.mark.parametrize("detail", ["The wallet couldn't look it up (INTERNAL).",
                                    "No answer from the wallet.",
                                    "Blink could not look the payment up."])
def test_another_wallet_that_couldnt_be_asked_holds(detail):
    # An error or no answer might hide a record (the same wallet through a new
    # connection, its relay down): held, and the person is told to try again.
    ws = WalletStatus(outcome=Outcome.UNKNOWN, detail=detail)
    nwc = _Backend("nwc", "pub-1:client-1", ws)
    blink_row = backends.wallet_ref(_Backend("blink", "w1", ws))
    for expires, tried in ((LIVE, ""), (EXPIRED, LONG_AGO)):
        verdict, why = _confirm_not_sent(_held(blink_row, expires=expires, attempted=tried),
                                         10, [], nwc)
        assert verdict == "hold" and "Try again later" in why


LONG_AGO = "2020-01-01T00:00:00Z"


def _now_iso(days_ago: float = 0.0) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize("ws", [
    NOT_FOUND,
    WalletStatus(outcome=Outcome.UNKNOWN, detail="can't", cannot_check=True),
])
def test_an_expired_invoice_is_not_enough_it_waits_30_days(ws):
    # Glenn's choice (final check): a payment already on its way can complete
    # after its invoice expires, so the mark counts 30 days after the send.
    nwc = _Backend("nwc", "pub-1", ws, covers=None)
    mine = backends.wallet_ref(nwc)
    verdict, why = _confirm_not_sent(_held(mine, expires=EXPIRED, attempted=_now_iso(2)),
                                     10, [], nwc)
    assert verdict == "hold" and "up to 30 days" in why and "again after that" in why
    assert _confirm_not_sent(_held(mine, expires=EXPIRED, attempted=_now_iso(29)),
                             10, [], nwc)[0] == "hold"
    assert _confirm_not_sent(_held(mine, expires=EXPIRED, attempted=_now_iso(31)),
                             10, [], nwc)[0] == "send"


def test_another_wallets_no_record_waits_30_days_too():
    nwc = _Backend("nwc", "pub-1", NOT_FOUND)
    other = backends.wallet_ref(_Backend("nwc", "pub-2", NOT_FOUND))
    assert _confirm_not_sent(_held(other, expires=EXPIRED, attempted=_now_iso(2)),
                             10, [], nwc)[0] == "hold"
    assert _confirm_not_sent(_held(other, expires=EXPIRED, attempted=_now_iso(31)),
                             10, [], nwc)[0] == "send"


def test_blinks_own_no_record_still_sends_at_once():
    blink = _Backend("blink", "w1", NOT_FOUND)
    assert _confirm_not_sent(_held(backends.wallet_ref(blink), attempted=_now_iso(0)),
                             10, [], blink)[0] == "send"


def test_a_failed_with_no_usable_expiry_ends_after_30_days():
    nwc = _Backend("nwc", "pub-1", FAILED)
    mine = backends.wallet_ref(nwc)
    verdict, why = _confirm_not_sent(_held(mine, expires="", attempted=_now_iso(2)), 10, [],
                                     nwc)
    assert verdict == "hold" and "says it failed" in why
    assert _confirm_not_sent(_held(mine, expires="", attempted=_now_iso(31)), 10, [],
                             nwc)[0] == "send"
    # A failed with a live invoice still waits for the invoice (or the limit).
    assert _confirm_not_sent(_held(mine, expires=LIVE, attempted=_now_iso(2)), 10, [],
                             nwc)[0] == "hold"
    # A failed whose invoice expired: the same wallet's definite answer stands.
    assert _confirm_not_sent(_held(mine, expires=EXPIRED, attempted=_now_iso(2)), 10, [],
                             nwc)[0] == "send"


def test_far_off_dates_never_crash_the_messages():
    assert "9999" in held.when_words(2 ** 40)
    assert held._hhmm(2 ** 40)
    assert held.when_words(32503680000)            # the year 3000 (Windows' limit)


def test_blink_has_a_final_no_record_and_nwc_doesnt():
    from kesa.backends.blink import BlinkBackend
    assert BlinkBackend.not_found_is_final is True
    assert NwcBackend.not_found_is_final is False


class _Resp:
    status_code = 200

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


def _blink_status(txs, amount=10):
    from kesa.backends.blink import BlinkBackend
    be = BlinkBackend(Config(api_key="blink_test", wallet_id="w1"))
    wallets = [{"id": "w1", "walletCurrency": "BTC", "transactionsByPaymentHash": txs}]
    be._gql = lambda *a, **k: _Resp({"data": {"me": {"defaultAccount": {"wallets": wallets}}}})
    return be.status(H, amount)


def _send(status, amount=10, fee=0):
    return {"id": "tx1", "direction": "SEND", "status": status, "createdAt": 1,
            "settlementAmount": -(amount + fee), "settlementFee": -fee}


@pytest.mark.parametrize("txs, knows", [
    ([_send("PENDING")], True),                              # still on its way
    ([_send("SUCCESS", amount=500)], True),                  # another amount
    ([{**_send("SUCCESS"), "settlementAmount": "x"}], True),  # settled, unreadable
    ([_send("SUCCESS"), _send("SUCCESS")], True),            # an unclear mix
    ([], False),                                              # no record
    ([_send("FAILURE")], False),                              # failed (its own rule)
])
def test_blinks_real_answers_say_what_it_knows(txs, knows):
    ws = _blink_status(txs)
    assert ws.knows_payment is knows, ws.detail


def test_nwcs_real_answers_say_what_it_knows(w):
    clock, wallet, relay, be = w
    p = wallet.invoice(1000)
    wallet.payments[p.payment_hash] = {"state": "pending", "preimage": "", "amount": 1_000_000,
                                       "fees": 0, "created_at": int(clock.t),
                                       "invoice": p.bolt11}
    assert be.status(p.payment_hash, 1000).knows_payment is True     # pending
    wallet.payments[p.payment_hash]["state"] = "settled"
    wallet.payments[p.payment_hash]["lookup_preimage"] = "00" * 32
    assert be.status(p.payment_hash, 1000).knows_payment is True     # paid, no proof
    assert be.status("cd" * 32, 1000).knows_payment is False         # no record


@pytest.mark.parametrize("case", ["other wallet", "can't check", "not proven"])
def test_no_recorded_expiry_holds_instead_of_sending(case):
    # Final check F2: a payee can give an expiry too far off to record (it is
    # then ""); that must never turn the person's mark into an instant resend.
    if case == "other wallet":
        nwc = _Backend("nwc", "pub-1", NOT_FOUND)
        recorded = backends.wallet_ref(_Backend("nwc", "pub-2", NOT_FOUND))
    elif case == "can't check":
        nwc = _Backend("nwc", "pub-1", WalletStatus(outcome=Outcome.UNKNOWN, detail="can't",
                                                    cannot_check=True))
        recorded = backends.wallet_ref(nwc)
    else:
        nwc = _Backend("nwc", "pub-1", NOT_FOUND, covers=None)
        recorded = backends.wallet_ref(nwc)
    verdict, why = _confirm_not_sent(_held(recorded, expires=""), 10, [], nwc)
    assert verdict == "hold" and "won't release it" in why and "It went out" in why


@pytest.mark.parametrize("expires", ["", "4999-01-01T00:00:00Z"])
def test_a_missing_or_far_off_expiry_is_capped_by_the_longest_payment(expires):
    # A Lightning payment can't still complete 15 days after its send started,
    # whatever the invoice says: no dead end, and no early resend either.
    from datetime import datetime, timezone
    nwc = _Backend("nwc", "pub-1", NOT_FOUND, covers=None)
    mine = backends.wallet_ref(nwc)
    long_ago = "2020-01-01T00:00:00Z"
    assert _confirm_not_sent(_held(mine, expires=expires, attempted=long_ago), 10, [],
                             nwc)[0] == "send"
    just_now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    verdict, why = _confirm_not_sent(_held(mine, expires=expires, attempted=just_now), 10,
                                     [], nwc)
    assert verdict == "hold" and "again after that" in why


def test_a_near_expiry_is_not_pushed_back_by_the_cap():
    nwc = _Backend("nwc", "pub-1", NOT_FOUND, covers=None)
    mine = backends.wallet_ref(nwc)
    assert _confirm_not_sent(_held(mine, expires=EXPIRED, attempted="2019-12-31T00:00:00Z"),
                             10, [], nwc)[0] == "send"


def test_a_far_off_expiry_is_recorded_as_none():
    from kesa.runner import _iso_utc
    assert _iso_utc(2 ** 40) == ""                   # past the year 9999
    assert held.row_failed_final_after("", "2026-11-27T00:00:00Z") is None


def test_the_hold_says_to_mark_it_again():
    # Final check F3: the hold clears the person's mark, so the message says
    # to mark it again (not that it will count by itself).
    nwc = _Backend("nwc", "pub-1", NOT_FOUND, covers=None)
    verdict, why = _confirm_not_sent(_held(backends.wallet_ref(nwc), attempted=_now_iso()),
                                     10, [], nwc)
    assert verdict == "hold" and "again after that" in why


def test_lookup_coverage_is_learned_from_a_paid_row(w):
    clock, wallet, relay, be = w
    p, res = _pay(be, wallet)
    paid = ResultRecord(row=PayoutRow(address="b@x.y", amount_sats=1000), status="paid",
                        tx_id=p.payment_hash, payment_hash=p.payment_hash,
                        wallet=backends.wallet_ref(be))
    be2 = make_backend(wallet, relay, clock)
    assert be2.lookup_covers_payments([paid]) is True
    del wallet.payments[p.payment_hash]            # a wallet that only looks up invoices
    be3 = make_backend(wallet, relay, clock)
    assert be3.lookup_covers_payments([paid]) is False
    assert make_backend(wallet, relay, clock).lookup_covers_payments([]) is None


def test_the_runner_records_which_wallet_sent_and_holds_on_a_switch(tmp_path, w):
    clock, wallet, relay, be = w

    class B(NwcBackend):
        def prepare(self, address, amount_sats, memo=""):
            return wallet.invoice(amount_sats), ""
    a = B(Config(backend="nwc", nwc_uri=wallet.uri()), relay_factory=relay.factory, clock=clock)
    out = tmp_path / "runs" / "kesa-run-x.results.csv"
    out.parent.mkdir()
    wallet.pay_action, wallet.record_as = "silent", None
    rows = [PayoutRow(address="p@x.y", amount_sats=10, row_id="r1", line_no=1)]
    run(rows, a, out, fee_buffer=0, confirm=True, resolve=False, report=False)
    rec = list(load_results(out).values())[0]
    assert rec.status == "unknown" and rec.wallet == backends.wallet_ref(a)
    assert rec.wallet.startswith("nwc:") and wallet.pubkey not in rec.wallet
    # Another wallet says "not found": held, and nothing resent.
    other_clock, other_wallet, other_relay = world()
    b = B(Config(backend="nwc", nwc_uri=other_wallet.uri()), relay_factory=other_relay.factory,
          clock=other_clock)
    rec.status, rec.error = "failed", "marked not sent after wallet check"
    write_results(out, [rec])
    run(rows, b, out, fee_buffer=0, confirm=True, resolve=False, report=False)
    after = list(load_results(out).values())[0]
    assert after.status == "unknown" and "another wallet" in after.error
    assert other_relay.publishes_of("pay_invoice") == 0


def test_not_found_says_it_proves_nothing(w):
    clock, wallet, relay, be = w
    ws = be.status("cd" * 32, 10)
    assert ws.not_found and ws.detail == NOT_FOUND_WORDS


# --------------------------------------------------------------------------- #
# An invoice already sent for another payout is never sent again              #
# --------------------------------------------------------------------------- #
def test_a_reused_invoice_from_an_earlier_payout_is_not_sent(tmp_path, w):
    clock, wallet, relay, be = w
    reused = wallet.invoice(10)

    class B(NwcBackend):
        def prepare(self, address, amount_sats, memo=""):
            return reused, ""
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    rows = [PayoutRow(address="p@x.y", amount_sats=10, row_id="r1", line_no=1)]
    first = B(Config(backend="nwc", nwc_uri=wallet.uri()), relay_factory=relay.factory,
              clock=clock)
    run(rows, first, runs_dir / "kesa-run-one.results.csv", fee_buffer=0, confirm=True,
        resolve=False, report=False)
    assert relay.publishes_of("pay_invoice") == 1
    second = B(Config(backend="nwc", nwc_uri=wallet.uri()), relay_factory=relay.factory,
               clock=clock)
    rows2 = [PayoutRow(address="p@x.y", amount_sats=10, row_id="r9", line_no=1)]
    run(rows2, second, runs_dir / "kesa-run-two.results.csv", fee_buffer=0, confirm=True,
        resolve=False, report=False)
    rec = list(load_results(runs_dir / "kesa-run-two.results.csv").values())[0]
    assert rec.status == "failed" and rec.error == held.INVOICE_USED_BEFORE
    assert relay.publishes_of("pay_invoice") == 1


# --------------------------------------------------------------------------- #
# 4. Crashes                                                                  #
# --------------------------------------------------------------------------- #
def test_an_error_while_waiting_is_unknown_never_failure(w, monkeypatch):
    clock, wallet, relay, be = w

    def boom(*a, **k):
        raise RecursionError("deep")
    monkeypatch.setattr(be, "_exchange_inner", boom)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN


def test_an_error_while_classifying_is_unknown(w, monkeypatch):
    clock, wallet, relay, be = w
    monkeypatch.setattr(be, "_classify", lambda *a, **k: 1 / 0)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN


@pytest.mark.parametrize("name,value,attr,default", [
    ("KESA_NWC_PAY_TIMEOUT", "inf", "pay_timeout", 90.0),
    ("KESA_NWC_PAY_TIMEOUT", "nan", "pay_timeout", 90.0),
    ("KESA_NWC_PAY_TIMEOUT", "1", "pay_timeout", 90.0),
    ("KESA_NWC_LOOKUP_DELAY", "-3", "lookup_delay", 10.0),
    ("KESA_NWC_LOOKUP_DELAY", "junk", "lookup_delay", 10.0),
])
def test_odd_timing_settings_fall_back(monkeypatch, name, value, attr, default):
    monkeypatch.setenv(name, value)
    assert getattr(NwcBackend(Config(backend="nwc")), attr) == default


def test_deeply_nested_junk_from_a_relay_is_skipped():
    class Sock:
        def __init__(self):
            self.chunks = []

    c = RelayConnection("wss://relay.test")
    c.closed = False
    c._sock = object()
    c._pending = ["[" * 300000, '["EOSE","s"]']
    assert c.recv(1) == ["EOSE", "s"]


# --------------------------------------------------------------------------- #
# 5. An NWC string is never a Blink key                                       #
# --------------------------------------------------------------------------- #
def test_settings_refuses_an_nwc_string_in_the_blink_field(tmp_path, w, monkeypatch):
    clock, wallet, relay, be = w
    sent = []
    monkeypatch.setattr(backends, "build_backend", lambda cfg: sent.append(cfg))
    _, res = serve_mod.handle_connect({"backend": "blink", "api_key": wallet.uri(),
                                       "wallet_id": "w1", "password": PASSWORD},
                                      tmp_path / "kesa.toml", tmp_path / "kesa.key.enc")
    assert not res["ok"] and res["error"] == NWC_AS_BLINK_KEY and not sent
    assert not (tmp_path / "kesa.key.enc").exists()


def test_key_files_never_turn_an_nwc_string_into_a_blink_key(w):
    clock, wallet, relay, be = w
    blob = json.loads(keystore.encrypt_credential("nwc", wallet.uri(), PASSWORD))
    blob["version"] = 2                            # relabelled outside the encryption
    with pytest.raises(KeystoreError, match="recognise"):
        keystore.decrypt_credential(json.dumps(blob).encode(), PASSWORD)
    raw = keystore._seal(wallet.uri().encode(), PASSWORD, 2)
    with pytest.raises(KeystoreError, match="recognise"):
        keystore.decrypt_credential(raw, PASSWORD)
    with pytest.raises(KeystoreError):
        keystore.encrypt_credential("blink", wallet.uri(), PASSWORD)
    with pytest.raises(ConfigError):
        Config(backend="blink").use_credential(Credential("blink", wallet.uri()))


# --------------------------------------------------------------------------- #
# 6. Silence is not a reason to use NIP-04                                    #
# --------------------------------------------------------------------------- #
def test_silence_never_downgrades_to_nip04():
    clock, wallet, relay = world(info_event=False)
    wallet.get_info_action = "silent"
    be = make_backend(wallet, relay, clock)
    assert be.balance() is None
    assert be.encryption == "nip44_v2"


# --------------------------------------------------------------------------- #
# "Fix failed rows" never moves a row a person marked "It didn't go out"      #
# --------------------------------------------------------------------------- #
def _results_file(tmp_path, error, payment_hash=H):
    out = tmp_path / "kesa-run-x.results.csv"
    write_results(out, [
        ResultRecord(row=PayoutRow(address="a@x.y", amount_sats=10, row_id="r1", line_no=1),
                     status="failed", error=error, payment_hash=payment_hash,
                     invoice_expires_at=LIVE),
        ResultRecord(row=PayoutRow(address="b@x.y", amount_sats=10, row_id="r2", line_no=2),
                     status="failed", error="no route", payment_hash=""),
    ])
    return out


def test_a_marked_row_is_not_movable(tmp_path):
    marked = "marked not sent after wallet check (was unknown)"
    assert not held.movable("failed", marked)                 # hash or not
    assert held.movable("failed", "no route")                 # a definite failure
    assert held.movable("skipped", "bad address")
    out = _results_file(tmp_path, marked)
    assert [r.row_id for r in serve_mod._movable_rows(out)] == ["r2"]
    with pytest.raises(held.HeldError, match="resume this payout"):
        held.move_rows(out, [(1, "r1", "a@x.y", 10)], payout_id="p2")
    assert [r.status for r in held.all_rows(out)] == ["failed", "failed"]   # unchanged
    held.move_rows(out, [(2, "r2", "b@x.y", 10)], payout_id="p2")
    assert [r.status for r in held.all_rows(out)] == ["failed", "moved"]


def test_only_marked_rows_left_says_why(tmp_path):
    out = tmp_path / "kesa-run-y.results.csv"
    write_results(out, [ResultRecord(
        row=PayoutRow(address="a@x.y", amount_sats=10, row_id="r1", line_no=1),
        status="failed", error="marked not sent after wallet check", payment_hash=H,
        invoice_expires_at=LIVE)])
    assert serve_mod._movable_rows(out) == []
    assert serve_mod._nothing_to_fix(out) == serve_mod._MARKED_ONLY


# --------------------------------------------------------------------------- #
# Given-up rows: settled for their run, a warning (never a refusal) elsewhere  #
# --------------------------------------------------------------------------- #
def _run_file(tmp_path, statuses):
    """A results file in runs/ beside kesa.toml, one row per status."""
    from kesa import runs as runs_mod
    cfg = tmp_path / "kesa.toml"
    cfg.write_text("", encoding="utf-8")
    rows = [PayoutRow(address=f"p{i}@x.y", amount_sats=10 + i, row_id=f"r{i}", line_no=i)
            for i in range(1, len(statuses) + 1)]
    from kesa.runs import canonical_csv
    text = canonical_csv(rows)
    out = runs_mod.results_path_for_payout(cfg, text)
    out.parent.mkdir(parents=True, exist_ok=True)
    write_results(out, [ResultRecord(row=r, status=st, payment_hash=H if st != "paid" else "",
                                     tx_id="tx" if st == "paid" else "")
                        for r, st in zip(rows, statuses)])
    return cfg, rows


def test_a_held_row_still_blocks_an_identical_new_payout(tmp_path):
    from kesa import runs as runs_mod
    cfg, rows = _run_file(tmp_path, ["paid", "paid", "unknown"])
    again = [PayoutRow(address=r.address, amount_sats=r.amount_sats, row_id=f"n{i}")
             for i, r in enumerate(rows)]
    from kesa.runs import canonical_csv
    rep = runs_mod.find_repeat(cfg, canonical_csv(again), again)
    assert rep["kind"] == "unfinished" and runs_mod.repeat_blocks(rep)


def test_a_given_up_row_only_warns(tmp_path):
    from kesa import runs as runs_mod
    from kesa.runs import canonical_csv
    cfg, rows = _run_file(tmp_path, ["paid", "paid", "given-up"])
    again = [PayoutRow(address=r.address, amount_sats=r.amount_sats, row_id=f"n{i}")
             for i, r in enumerate(rows)]
    rep = runs_mod.find_repeat(cfg, canonical_csv(again), again)
    assert rep["kind"] == "overlap" and not runs_mod.repeat_blocks(rep)
    assert rep["given_up"] == 1
    words = runs_mod.repeat_words(rep)
    assert "1 given up" in words and "pays them twice" in words


def test_a_payout_with_paid_and_given_up_rows_is_complete():
    from kesa.models import PlanItem
    from kesa.planner import Plan
    items = [PlanItem(row=PayoutRow(address="a@x.y", amount_sats=1), valid=True,
                      prior_status="paid"),
             PlanItem(row=PayoutRow(address="b@x.y", amount_sats=1), valid=True,
                      prior_status="given-up")]
    assert serve_mod._payout_complete(Plan(items=items))


def test_a_given_up_invoice_is_never_sent_in_another_payout(tmp_path):
    from kesa.runner import _other_runs
    cfg, rows = _run_file(tmp_path, ["given-up"])
    here = tmp_path / "runs" / "kesa-run-other.results.csv"
    hashes, _ = _other_runs(here)
    assert H in hashes


def test_a_send_dated_in_the_future_is_not_trusted():
    # Audit 29 Nov L1: the invoice's expiry (the payee's choice) no longer
    # stands in for it.
    from datetime import datetime, timezone
    now = datetime(2026, 11, 27, tzinfo=timezone.utc).timestamp()
    assert held.release_after_limit("2027-11-27T00:00:00Z", now=now) is None


def test_a_failed_far_off_hold_names_the_30_day_date():
    nwc = _Backend("nwc", "pub-1", FAILED)
    mine = backends.wallet_ref(nwc)
    verdict, why = _confirm_not_sent(
        _held(mine, expires="4999-01-01T00:00:00Z", attempted=_now_iso(2)), 10, [], nwc)
    assert verdict == "hold" and "4999" not in why and "up to 30 days" in why


@pytest.mark.parametrize("ws", [
    WalletStatus(outcome=Outcome.UNKNOWN, detail="The wallet couldn't look it up (INTERNAL)."),
])
def test_try_again_later_offers_the_way_out(ws):
    nwc = _Backend("nwc", "pub-1", ws)
    verdict, why = _confirm_not_sent(_held(backends.wallet_ref(nwc)), 10, [], nwc)
    assert verdict == "hold" and "Try again later" in why and "Give up on it" in why


def test_a_crash_in_the_check_holds_the_row(tmp_path):
    import collections
    from kesa import runner as runner_mod

    class Boom:
        name = "nwc"
        wallet_identity = "pub-1"
        not_found_is_final = False

        def status(self, h, amount=None):
            return NOT_FOUND

        def balance(self):
            return 10_000

        def resolve(self, address):
            raise AssertionError("not resolved")

        def prepare(self, *a, **k):
            raise AssertionError("must not be sent")

        def pay_prepared(self, *a, **k):
            raise AssertionError("must not be sent")

    out = tmp_path / "x.results.csv"
    row = PayoutRow(address="a@x.y", amount_sats=10, row_id="r1", line_no=1)
    write_results(out, [ResultRecord(row=row, status="failed", payment_hash=H,
                                     error="marked not sent after wallet check",
                                     invoice_expires_at=EXPIRED, attempted_at=LONG_AGO)])
    original = runner_mod._confirm_not_sent

    def crash(*a, **k):
        raise RuntimeError("boom")
    runner_mod._confirm_not_sent = crash
    try:
        run([row], Boom(), out, fee_buffer=0, confirm=True, resolve=False, report=False)
    finally:
        runner_mod._confirm_not_sent = original
    rec = load_results(out)["r1"]
    assert rec.status == "unknown" and "couldn't finish checking" in rec.error


def test_end_to_end_a_marked_nwc_row_waits_then_pays_once(tmp_path):
    # Marked "It didn't go out", the NWC wallet has no record: held (nothing
    # paid, the reason saved); marked again 31 days after the send: paid once.
    import collections
    paid = collections.Counter()

    class Wallet:
        name = "nwc"
        wallet_identity = "pub-1"
        not_found_is_final = False

        def lookup_covers_payments(self, records):
            return True

        def status(self, h, amount=None):
            return NOT_FOUND

        def balance(self):
            return 10_000

        def prepare(self, address, amount_sats, memo=""):
            return PreparedPayment(bolt11="lnbc1", payment_hash="ef" * 32,
                                   expires_at=4_000_000_000), ""

        def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
            paid[address] += 1
            from kesa.models import PayResult
            return PayResult(outcome=Outcome.SUCCESS, tx_id="ef" * 32, fee_sats=0)

    be = Wallet()
    out = tmp_path / "x.results.csv"
    row = PayoutRow(address="a@x.y", amount_sats=10, row_id="r1", line_no=1)
    mine = backends.wallet_ref(be)

    def marked(attempted):
        write_results(out, [ResultRecord(row=row, status="failed", payment_hash=H, wallet=mine,
                                         error="marked not sent after wallet check",
                                         invoice_expires_at=EXPIRED, attempted_at=attempted)])
    marked(_now_iso(2))
    run([row], be, out, fee_buffer=0, confirm=True, resolve=False, report=False)
    rec = load_results(out)["r1"]
    assert not paid and rec.status == "unknown" and "up to 30 days" in rec.error
    marked(_now_iso(31))
    run([row], be, out, fee_buffer=0, confirm=True, resolve=False, report=False)
    assert paid["a@x.y"] == 1 and load_results(out)["r1"].status == "paid"
    run([row], be, out, fee_buffer=0, confirm=True, resolve=False, report=False)
    assert paid["a@x.y"] == 1                     # never again



@pytest.mark.parametrize("statuses", [["given-up", ""], ["given-up", "failed"]])
@pytest.mark.parametrize("extra", [False, True])
def test_a_run_that_still_owes_someone_stays_unfinished_with_a_given_up_row(
        tmp_path, statuses, extra):
    # Fourth review, finding 1: a rebuilt (or bigger) copy of a run that still
    # owes someone is refused, given-up row or not - resuming it would pay twice.
    from kesa import runs as runs_mod
    from kesa.runs import canonical_csv
    cfg, rows = _run_file(tmp_path, statuses)
    again = [PayoutRow(address=r.address, amount_sats=r.amount_sats, row_id=f"n{i}")
             for i, r in enumerate(rows)]
    if extra:
        again.append(PayoutRow(address="new@x.y", amount_sats=5, row_id="n9"))
    rep = runs_mod.find_repeat(cfg, canonical_csv(again), again)
    assert rep["kind"] == "unfinished" and runs_mod.repeat_blocks(rep)
    assert "1 given up" in runs_mod.repeat_words(rep)


def test_the_cli_plan_counts_given_up_rows():
    from kesa.models import PlanItem
    from kesa.planner import Plan, format_plan
    plan = Plan(items=[PlanItem(row=PayoutRow(address="a@x.y", amount_sats=1), valid=True,
                                prior_status="given-up")])
    text = format_plan(plan, live=False, fee_buffer=0)
    assert "Given up        : 1 row(s)" in text and "given up by you" in text


def _review(prior_statuses):
    from kesa.models import PlanItem
    from kesa.planner import Plan
    items = [PlanItem(row=PayoutRow(address=f"p{i}@x.y", amount_sats=1, row_id=f"r{i}"),
                      valid=True, prior_status=st) for i, st in enumerate(prior_statuses)]
    plan = Plan(items=items)
    return serve_mod.render_review_page(
        "address,amount_sats\n", plan, fee_buffer=0, key_exists=True, has_prior=True,
        complete=serve_mod._payout_complete(plan), run_id="0123456789ab")


def test_review_says_done_not_already_paid_with_a_given_up_row():
    page = _review(["paid", "given-up"])
    assert "Already paid" not in page and "1 paid, 1 given up" in page
    assert "Already paid" in _review(["paid", "paid"])


def test_review_says_why_there_is_nothing_to_send():
    page = _review(["given-up", "unknown"])
    assert "Nothing to send." in page and "1 given up" in page and "1 held" in page


def test_the_way_out_names_the_cli_too():
    from kesa.runner import _WAY_OUT
    assert "Answer yourself" in _WAY_OUT and "given-up" in _WAY_OUT
    assert "<row> sent" in _WAY_OUT


def test_what_the_wallet_shows_still_names_a_way_out():
    ws = WalletStatus(outcome=Outcome.UNKNOWN, knows_payment=True,
                      detail="Blink's answer is unclear. Check your wallet.")
    nwc = _Backend("nwc", "pub-1", ws)
    verdict, why = _confirm_not_sent(_held(backends.wallet_ref(nwc)), 10, [], nwc)
    assert verdict == "hold" and "never changes" in why and "given-up" in why



# Re-check of the fourth review's fixes: the block/warn table for a run with a
# given-up row. Rows of the old run are p1, p2, ... in order; ``new`` picks
# which of them the new payout holds (plus "x", a new person).
@pytest.mark.parametrize("old, new, blocks", [
    # Dropping the person given up on never gets a copy of an unfinished run past.
    (["paid", "given-up", "failed"], ["p1", "p3"], True),
    (["paid", "given-up", ""], ["p1", "p3"], True),
    (["given-up", "unknown"], ["p2"], True),
    (["given-up", "sending"], ["p2"], True),
    (["paid", "given-up", "unknown"], ["p1", "p3"], True),
    # With nothing paid or held: the given-up rows, or exactly the other rows.
    (["given-up", ""], ["p1", "p2"], True),
    (["given-up", ""], ["p1", "p2", "x"], True),
    (["given-up", ""], ["p2"], True),
    (["given-up", "failed"], ["p2"], True),
    # The owner's way out: a run that owes nothing only warns.
    (["paid", "given-up"], ["p1", "p2"], False),
    (["paid", "given-up"], ["p2"], False),
    (["given-up"], ["p1"], False),
    (["paid", "paid", "given-up"], ["p1", "p2", "p3", "x"], False),
    (["paid", "given-up", "moved"], ["p1", "p2"], False),
    (["given-up", "moved"], ["p1"], False),
    # Only the person given up on, while the run still owes someone else: with
    # nothing paid or held there, refused (it may be that payout again); beside
    # a held row it is warned about, as in every earlier version (the held
    # person isn't in it, so it can't pay them twice).
    (["given-up", ""], ["p1"], True),
    (["given-up", "unknown"], ["p1"], False),
    # No given-up row: as before.
    (["paid", ""], ["p1", "p2"], True),
])
def test_the_repeat_table_with_given_up_rows(tmp_path, old, new, blocks):
    from kesa import runs as runs_mod
    from kesa.runs import canonical_csv
    cfg, rows = _run_file(tmp_path, old)
    by_name = {f"p{i}": r for i, r in enumerate(rows, 1)}
    again = []
    for j, name in enumerate(new):
        if name == "x":
            again.append(PayoutRow(address="new@x.y", amount_sats=5, row_id=f"n{j}"))
        else:
            r = by_name[name]
            again.append(PayoutRow(address=r.address, amount_sats=r.amount_sats,
                                   row_id=f"n{j}"))
    rep = runs_mod.find_repeat(cfg, canonical_csv(again), again)
    assert rep is not None
    assert runs_mod.repeat_blocks(rep) is blocks, (rep, runs_mod.repeat_words(rep))


def test_a_payout_of_only_given_up_rows_is_done_but_not_offered_again():
    # Glenn, 29 Nov: a given-up payment may have gone out, so "Pay these
    # people again" waits for every row paid (can_pay_again).
    page = _review(["given-up"])
    assert "Done" in page and "0 paid, 1 given up" in page
    assert "Pay these people again" not in page and 'action="/send"' not in page



def test_a_run_that_still_owes_the_person_is_named_before_a_given_up_one(tmp_path):
    # Final re-check, finding 1: the warning names the run to resume, not the
    # older one that gave up on the same person.
    import os
    import time
    from kesa import runs as runs_mod
    from kesa.runs import canonical_csv
    cfg = tmp_path / "kesa.toml"
    cfg.write_text("", encoding="utf-8")
    bob = PayoutRow(address="bob@x.y", amount_sats=10, row_id="b", line_no=1)
    ann = PayoutRow(address="ann@x.y", amount_sats=11, row_id="a", line_no=2)
    older = runs_mod.results_path_for_payout(cfg, canonical_csv([bob]))
    older.parent.mkdir(parents=True, exist_ok=True)
    write_results(older, [ResultRecord(row=bob, status="given-up", payment_hash=H)])
    newer_rows = [bob, ann]
    newer = runs_mod.results_path_for_payout(cfg, canonical_csv(newer_rows))
    write_results(newer, [ResultRecord(row=bob, status=""),
                          ResultRecord(row=ann, status="paid", tx_id="t")])
    os.utime(older, (time.time() - 3600, time.time() - 3600))
    again = [PayoutRow(address="bob@x.y", amount_sats=10, row_id="n1")]
    rep = runs_mod.find_repeat(cfg, canonical_csv(again), again)
    assert rep["kind"] == "owed" and rep["count"] == 1 and rep["file"] == newer.name
    assert "Resume that run to pay what it owes" in runs_mod.repeat_words(rep)


def test_a_failed_address_check_after_the_wallet_check_is_an_ordinary_skip(tmp_path):
    # The wallet is asked first (here: no record, final for this Blink
    # stand-in), so the mark has done its job; then the row's lookup, just
    # before its invoice, fails. Kept marked, the row had no way out (Fix
    # failed rows refused it, Give up takes only held rows): it is skipped
    # like any row whose address fails, movable, and paid by a later resume.
    import collections
    from kesa import runner as runner_mod
    from kesa.models import ResolveResult
    from test_double_pay_hunt import _Wallet
    marked_note = "marked not sent after wallet check 2026-11-26 10:05 UTC (was sending)"
    row = PayoutRow(address="b@x.y", amount_sats=10, row_id="r1", line_no=1)
    out = tmp_path / "x.results.csv"
    write_results(out, [ResultRecord(row=row, status="failed", error=marked_note,
                                     payment_hash=H, invoice_expires_at=LIVE,
                                     attempted_at=_now_iso(1))])
    paid = collections.Counter()
    pending = WalletStatus(outcome=Outcome.UNKNOWN, detail="Still pending in Blink.",
                           knows_payment=True)
    no_record = WalletStatus(outcome=Outcome.UNKNOWN, detail="none", not_found=True)
    down = _Wallet(paid, no_record,
                   resolves={"b@x.y": ResolveResult(ok=False, detail="timeout")})
    runner_mod.run([row], down, out, fee_buffer=0, confirm=True, report=False)
    rec = load_results(out)["r1"]
    assert rec.status == "skipped" and "timeout" in rec.error
    assert not held.user_marked_not_sent(rec.error)
    assert not paid and down.asked == [H]
    assert held.movable(rec.status, rec.error)
    # The address is back: a skipped row is retried like any other.
    up = _Wallet(paid, pending)
    runner_mod.run([row], up, out, fee_buffer=0, confirm=True, report=False)
    assert up.asked == [] and paid == {"b@x.y": 1}
    assert load_results(out)["r1"].status == "paid"


def test_check_addresses_never_excludes_a_marked_row(tmp_path):
    # Excluded, a marked row kept its mark with no wallet check, and every
    # Review excluded it again: no way out. Now the run asks the wallet first
    # (here: no record, final for this Blink stand-in) and then looks it up
    # itself - this time the address answers, so it is paid.
    import collections
    from kesa import runner as runner_mod
    from test_double_pay_hunt import _Wallet
    marked_note = "marked not sent after wallet check 2026-11-26 10:05 UTC (was sending)"
    row = PayoutRow(address="b@x.y", amount_sats=10, row_id="r1", line_no=1)
    out = tmp_path / "x.results.csv"
    write_results(out, [ResultRecord(row=row, status="failed", error=marked_note,
                                     payment_hash=H, invoice_expires_at=LIVE,
                                     attempted_at=_now_iso(1))])
    paid = collections.Counter()
    be = _Wallet(paid, WalletStatus(outcome=Outcome.UNKNOWN, detail="none", not_found=True))
    runner_mod.run([row], be, out, fee_buffer=0, confirm=True, report=False,
                   exclude={row.key(): "address check failed"})
    rec = load_results(out)["r1"]
    assert rec.status == "paid" and be.asked == [H] and paid == {"b@x.y": 1}
