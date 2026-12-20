"""Held rows with the same amount each settle to their own payment.

The question (a reader, 1 Dec 2026): a 21-sat payment goes through but its
answer never arrives, so the row is held. When every row is 21 sats to the
same address, how does Kesa match that held row to the right wallet entry?

It never matches by amount. Every row gets its own invoice; its payment hash
is written to the results file before the send. A held row is checked by
asking the wallet about that exact hash, and over NWC a "settled" answer
counts only with a preimage that hashes to it.

These runs use the real NWC backend over the offline relay and wallet in
``nwc_fakes`` (real signatures, encryption and preimages; no network). The
payout is five identical rows: one address, 21 sats each, no ids.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from kesa import held, runs
from kesa.backends.nwc import NwcBackend
from kesa.config import Config
from kesa.csv_io import load_results, read_payouts
from kesa.runner import run
from kesa.serve import RunManager, handle_check

from nwc_fakes import FakeClock, FakeRelay, FakeWallet

ADDRESS = "a@blink.sv"
PAYOUT = "address,amount_sats\r\n" + f"{ADDRESS},21\r\n" * 5


class LossyWallet(FakeWallet):
    """An NWC wallet whose answers to some payments never arrive.

    ``lose``: which payments (1st, 2nd, ...) lose their answer. The wallet
    pays them (unless also in ``never_paid``: the request itself was lost),
    then nothing it says reaches Kesa, lookups included, until ``back()``
    or its next payment. Every lookup's hash is recorded in ``looked_up``.
    ``by_amount``: a careless wallet that answers a lookup with the first
    settled payment of the same amount, whatever hash was asked about.
    """

    def __init__(self, clock, *, lose=(), never_paid=(), by_amount=False):
        super().__init__(clock)
        self.lose, self.never_paid = set(lose), set(never_paid)
        self.by_amount = by_amount
        self.pays = 0
        self.down = False
        self.looked_up = []

    def back(self) -> None:
        self.down = False
        self.looked_up = []

    def _pay_invoice(self, ev, enc, params):
        self.pays += 1
        if self.pays not in self.lose:
            self.down = False
            return super()._pay_invoice(ev, enc, params)
        if self.pays not in self.never_paid:
            super()._pay_invoice(ev, enc, params)      # paid; the answer is lost
        self.down = True
        return []

    def _lookup_invoice(self, ev, enc, params):
        self.looked_up.append(params.get("payment_hash"))
        if self.down:
            return []
        if self.by_amount:
            asked = self.payments.get(params.get("payment_hash"))
            amount = asked["amount"] if asked else 21_000
            for h, p in self.payments.items():
                if p["amount"] == amount and p["state"] == "settled":
                    params = {**params, "payment_hash": h}
                    break
        return super()._lookup_invoice(ev, enc, params)


def _wallet(**kw):
    clock = FakeClock()
    wallet = LossyWallet(clock, **kw)
    return clock, wallet, FakeRelay(clock, wallet)


def _backend(clock, wallet, relay):
    class Invoicing(NwcBackend):
        def prepare(self, address, amount_sats, memo=""):
            return wallet.invoice(amount_sats), ""    # a fresh invoice per row
    return Invoicing(Config(backend="nwc", nwc_uri=wallet.uri()),
                     relay_factory=relay.factory, clock=clock)


@pytest.fixture
def payout(tmp_path):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text('[kesa]\nbackend = "nwc"\n', encoding="utf-8")
    src = tmp_path / "payout.csv"
    src.write_bytes(PAYOUT.encode("utf-8"))
    out = runs.results_path_for_payout(cfg, PAYOUT)
    out.parent.mkdir(parents=True, exist_ok=True)
    return cfg, read_payouts(src), out


def _send(rows, out, w):
    run(rows, _backend(*w), out, fee_buffer=0, confirm=True, resolve=False, report=False)


def _rows(out):
    return list(load_results(out).values())


def _quiet(out):
    """The run ended an hour ago (no run in flight)."""
    old = time.time() - 3600
    os.utime(out, (old, old))


def test_the_run_holds_the_rows_whose_answer_was_lost(payout):
    cfg, rows, out = payout
    w = clock, wallet, relay = _wallet(lose={2, 4})
    _send(rows, out, w)
    recs = _rows(out)
    assert [r.status for r in recs] == ["paid", "unknown", "paid", "unknown", "paid"]
    # The money moved five times, all 21 sats: the wallet's history can't tell
    # the five apart by amount.
    assert wallet.paid_count == 5
    assert {p["amount"] for p in wallet.payments.values()} == {21_000}
    # But every row carries its own invoice's hash, each one in the wallet.
    hashes = [r.payment_hash for r in recs]
    assert len(set(hashes)) == 5 and set(hashes) == set(wallet.payments)


def test_resume_settles_each_held_row_by_its_own_hash(payout):
    cfg, rows, out = payout
    w = clock, wallet, relay = _wallet(lose={2, 4})
    _send(rows, out, w)
    h = [r.payment_hash for r in _rows(out)]
    wallet.back()
    _send(rows, out, w)                                  # resume
    recs = _rows(out)
    assert [r.status for r in recs] == ["paid"] * 5
    # The wallet was asked about rows 2 and 4's own hashes, nothing else...
    assert wallet.looked_up == [h[1], h[3]]
    # ...each row recorded its own payment (NWC: the tx id is the hash it
    # proved with a preimage), and nothing was sent again.
    assert [r.tx_id for r in recs] == h
    assert wallet.paid_count == 5 and relay.publishes_of("pay_invoice") == 5


def test_only_the_payment_that_went_out_is_credited(payout):
    # Row 2's request was lost before the wallet saw it; row 4's answer was
    # lost after it paid. Three other 21-sat payments sit in the wallet.
    cfg, rows, out = payout
    w = clock, wallet, relay = _wallet(lose={2, 4}, never_paid={2})
    _send(rows, out, w)
    h = [r.payment_hash for r in _rows(out)]
    wallet.back()
    _send(rows, out, w)
    recs = _rows(out)
    assert [r.status for r in recs] == ["paid", "unknown", "paid", "paid", "paid"]
    assert recs[1].tx_id == "" and recs[3].tx_id == h[3]
    assert h[1] not in wallet.payments                   # row 2 never moved
    # Held, never resent: "no record" isn't proof over NWC.
    assert wallet.paid_count == 4 and relay.publishes_of("pay_invoice") == 5


def test_a_wallet_that_answers_by_amount_is_not_believed(payout):
    # A careless wallet answers every lookup with its first 21-sat payment
    # (row 1's). Its preimage doesn't hash to rows 2 and 4's invoices: no proof,
    # so both stay held.
    cfg, rows, out = payout
    w = clock, wallet, relay = _wallet(lose={2, 4}, by_amount=True)
    _send(rows, out, w)
    wallet.back()
    _send(rows, out, w)
    recs = _rows(out)
    assert [r.status for r in recs] == ["paid", "unknown", "paid", "unknown", "paid"]
    assert recs[1].tx_id == recs[3].tx_id == ""
    assert wallet.paid_count == 5 and relay.publishes_of("pay_invoice") == 5
    # Why: the answer is about another payment (row 1's), not this one.
    ws = _backend(*w).status(recs[1].payment_hash, 21)
    assert ws.detail == "The wallet answered about a different payment."
    assert ws.outcome.name == "UNKNOWN"


def _check_form(run_id, row: held.HeldRow):
    return {"run_id": [run_id], "row": [str(row.index)], "row_id": [row.row_id],
            "address": [row.address], "amount": [str(row.amount_sats)],
            "payment_hash": [row.payment_hash], "password": ["pw"]}


def test_the_apps_wallet_check_settles_each_row_on_its_own(payout):
    # The app's "Check with your wallet", one held row at a time, row 4 first.
    cfg, rows, out = payout
    w = clock, wallet, relay = _wallet(lose={2, 4})
    _send(rows, out, w)
    _quiet(out)
    wallet.back()
    run_id = runs.run_id_for(out)
    by_index = {r.index: r for r in held.all_rows(out)}
    mgr = RunManager(synchronous=True)

    def check(index):
        wallet.looked_up = []
        res, _ = handle_check(_check_form(run_id, by_index[index]), cfg,
                              Path(cfg).with_name("kesa.key.enc"), {}, mgr,
                              backend_builder=lambda *a, **k: _backend(*w))
        return res

    assert check(4) == "redirect"
    assert wallet.looked_up == [by_index[4].payment_hash]
    assert [r.status for r in _rows(out)] == ["paid", "unknown", "paid", "paid", "paid"]
    assert check(2) == "redirect"
    assert wallet.looked_up == [by_index[2].payment_hash]
    recs = _rows(out)
    assert [r.status for r in recs] == ["paid"] * 5
    assert recs[1].tx_id == by_index[2].payment_hash
    assert recs[3].tx_id == by_index[4].payment_hash
    assert wallet.paid_count == 5 and relay.publishes_of("pay_invoice") == 5
