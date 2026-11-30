"""A refusal names what is short: the wallet's balance, or the connection's budget.

An NWC balance is the lower of the two (Minibits: 150 in the wallet, 62 left on its
daily limit), so "Not enough in your wallet ... you have 62" was wrong. Offline.
"""
from __future__ import annotations

import pytest

from conftest import FakeBackend
from kesa.models import PayoutRow
from kesa.runner import PREFLIGHT_LOW_BALANCE, PreflightError, run
from kesa.serve import _preflight_message


def _refusal(backend, tmp_path) -> PreflightError:
    rows = [PayoutRow(address="lab21@blink.sv", amount_sats=60, row_id="r1", line_no=1)]
    with pytest.raises(PreflightError) as info:
        run(rows, backend, tmp_path / "res.csv", fee_buffer=11, confirm=True)
    assert backend.pay_calls == []
    return info.value


def test_budget_short_says_budget(tmp_path):
    be = FakeBackend(balance_sats=62)
    be.budget_sats = 62                 # what NWC's balance() reports when the budget is lower
    exc = _refusal(be, tmp_path)
    assert exc.kind == PREFLIGHT_LOW_BALANCE and exc.short == "budget"
    assert "Not enough left on this connection's budget: need 71 sats" in str(exc)
    assert "62 left. Nothing was sent." in str(exc) and "Not enough in your wallet" not in str(exc)
    assert (_preflight_message(exc)
            == "Not enough left on this connection's budget: need 71, 62 left.")


def test_balance_short_says_wallet(tmp_path):
    be = FakeBackend(balance_sats=1)
    be.budget_sats = 62                 # the budget isn't what's short
    exc = _refusal(be, tmp_path)
    assert exc.short == "wallet"
    assert _preflight_message(exc) == "Not enough in your wallet: need 71, you have 1."


def test_no_budget_says_wallet(tmp_path):
    exc = _refusal(FakeBackend(balance_sats=40), tmp_path)     # Blink: no budget
    assert exc.short == "wallet" and "Not enough in your wallet" in str(exc)


def test_no_budget_reported_says_neither(tmp_path):
    # Minibits: no get_budget, and its balance answer is what its own limit
    # allows (62 left of the limit, more in the wallet).
    be = FakeBackend(balance_sats=62)
    be.budget_sats = None
    exc = _refusal(be, tmp_path)
    assert exc.short == ""
    assert "Not enough to send: need 71 sats" in str(exc)
    assert "your wallet allows 62. Nothing was sent." in str(exc)
    assert _preflight_message(exc) == "Not enough to send: need 71, your wallet allows 62."
