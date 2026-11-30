"""A relay that closes idle connections (offline).

Found on a real overnight run (30 Nov 2026, Coinos over relay.coinos.io, a
120 s wait between payments): the relay closed the socket during each wait,
the next payment's subscription failed on it ("The relay closed the
connection. Nothing was sent.") and the one after worked on a fresh socket,
so rows went paid, failed, paid, failed.

The rules under test: before the publish, a stale reused connection is
replaced (an idle one up front, a failing one once more on a fresh socket),
so the row pays; after the publish nothing is ever published again, whatever
the connection does.
"""

from __future__ import annotations

import pytest

import kesa.runner as runner_mod
from kesa.csv_io import load_results
from kesa.models import Outcome
from kesa.runner import run

from nwc_fakes import make_backend, world
from test_nwc_backend import _rows, _runner_backend

NEVER = 10_000.0          # idle_reopen high enough that only the retry can help


@pytest.fixture
def w():
    clock, wallet, relay = world()
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 1_000_000
    relay.idle_close = 60.0                        # like a proxy's 60 s idle limit
    return clock, wallet, relay, be


def _pay(be, wallet, amount=1000):
    p = wallet.invoice(amount)
    return p, be.pay_prepared(p, "bob@example.com", amount)


def _reqs(conn) -> int:
    return sum(1 for m in conn.sent if m[0] == "REQ")


def _exchanges(be) -> list:
    """The kind of every relay exchange ``be`` makes from now on."""
    kinds = []
    real = be._exchange

    def spy(*a, **kw):
        reply = real(*a, **kw)
        kinds.append(reply.kind)
        return reply
    be._exchange = spy
    return kinds


# --------------------------------------------------------------------------- #
# Through the runner: the overnight run, replayed                             #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("idle_reopen", [45.0, NEVER], ids=["reopen-idle", "retry-stale"])
def test_a_long_wait_between_payments_pays_every_row(tmp_path, monkeypatch, idle_reopen):
    clock, wallet, relay = world()
    relay.idle_close = 60.0
    be = _runner_backend(clock, wallet, relay)
    be.idle_reopen = idle_reopen
    monkeypatch.setattr(runner_mod, "_sleep", lambda s, _stop: clock.advance(s))
    out = tmp_path / "results.csv"
    plan, summary = run(_rows(4), be, out, fee_buffer=0, confirm=True, resolve=False,
                        report=False, wait_seconds=120)
    statuses = [r.status for r in load_results(out).values()]
    assert statuses == ["paid"] * 4
    assert summary.paid == 4 and summary.failed == 0 and summary.unknown == 0
    assert relay.publishes_of("pay_invoice") == 4 and wallet.paid_count == 4
    if idle_reopen == NEVER:
        assert relay.idle_closed >= 3              # the relay really did close them


def test_without_the_fix_the_same_run_alternates(tmp_path, monkeypatch):
    """The fake relay reproduces the bug when the stale socket is used as is."""
    clock, wallet, relay = world()
    relay.idle_close = 60.0
    be = _runner_backend(clock, wallet, relay)
    be.idle_reopen = NEVER

    def no_retry(sub, filt):                       # the old pre-publish step
        relay_ = be._open()
        return relay_, be._subscribe(relay_, sub, filt)
    be._open_subscribed = no_retry
    monkeypatch.setattr(runner_mod, "_sleep", lambda s, _stop: clock.advance(s))
    out = tmp_path / "results.csv"
    run(_rows(4), be, out, fee_buffer=0, confirm=True, resolve=False, report=False,
        wait_seconds=120)
    recs = list(load_results(out).values())
    assert [r.status for r in recs] == ["paid", "failed", "paid", "failed"]
    assert "The relay closed the connection" in recs[1].error
    assert "Nothing was sent" in recs[1].error


# --------------------------------------------------------------------------- #
# Before the publish                                                          #
# --------------------------------------------------------------------------- #
def test_an_idle_connection_is_replaced_before_use(w):
    clock, wallet, relay, be = w
    old = be._relay
    n_old = _reqs(old)
    clock.advance(50)                              # past idle_reopen, before the relay acts
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS
    assert old.closed_by_client and _reqs(old) == n_old   # never used again
    assert be._relay is not old and relay.idle_closed == 0
    assert relay.publishes_of("pay_invoice") == 1


def test_a_busy_connection_is_kept(w):
    clock, wallet, relay, be = w
    old = be._relay
    for _ in range(3):
        clock.advance(20)
        assert _pay(be, wallet)[1].outcome is Outcome.SUCCESS
    assert be._relay is old and len(relay.connections) == 1


def test_a_stale_reused_connection_is_tried_once_more_fresh(w):
    clock, wallet, relay, be = w
    be.idle_reopen = NEVER
    old = be._relay
    n_sent = len(old.sent)
    clock.advance(120)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS and not res.reconciled
    assert relay.idle_closed == 1 and old.gone
    assert len(relay.connections) == 2
    assert relay.publishes_of("pay_invoice") == 1 and wallet.paid_count == 1
    # The stale socket only ever got the REQ; the publish went out fresh.
    assert [m[0] for m in old.sent[n_sent:]] == ["REQ"]


def test_the_retry_is_once_and_then_nothing_is_sent(w):
    clock, wallet, relay, be = w
    be.idle_reopen = NEVER
    clock.advance(120)
    real_factory = be._relay_factory

    def factory(url):
        relay.down = True                          # the fresh connection fails too
        return real_factory(url)
    be._relay_factory = factory
    before = len(relay.connections)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
    assert len(relay.connections) == before + 1    # one fresh try, no more
    assert relay.publishes_of("pay_invoice") == 0 and wallet.paid_count == 0


def test_a_reused_connection_refusing_the_subscription_is_retried_once(w):
    clock, wallet, relay, be = w
    old = be._relay
    n_old = _reqs(old)
    relay.refuse_subs = True
    before = len(relay.connections)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
    assert len(relay.connections) == before + 1
    assert _reqs(old) == n_old + 1 and _reqs(relay.connections[-1]) == 1
    assert relay.publishes_of("pay_invoice") == 0


def test_a_fresh_connection_that_fails_is_not_retried(w):
    clock, wallet, relay, be = w
    be._drop()                                     # nothing to reuse
    relay.refuse_subs = True
    before = len(relay.connections)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE
    assert len(relay.connections) == before + 1
    assert _reqs(relay.connections[-1]) == 1
    assert relay.publishes_of("pay_invoice") == 0


# --------------------------------------------------------------------------- #
# After the publish: never again                                              #
# --------------------------------------------------------------------------- #
def test_stale_then_a_drop_after_the_publish_listens_again_and_never_republishes(w):
    clock, wallet, relay, be = w
    be.idle_reopen = NEVER
    clock.advance(120)
    relay.drop_after_publish_once = True
    relay.deliver_late = 5.0
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS
    assert relay.publishes_of("pay_invoice") == 1 and wallet.paid_count == 1


def test_a_connection_that_fails_after_the_publish_is_held_not_resent(w):
    clock, wallet, relay, be = w
    be.idle_reopen = NEVER
    clock.advance(120)                             # stale: retried fresh, then published
    relay.drop_after_publish_once = True
    wallet.pay_action, wallet.record_as = "silent", None
    real_factory = be._relay_factory
    opened = []

    def factory(url):
        opened.append(url)
        if len(opened) > 1:                        # every reconnect after the publish fails
            relay.down = True
        return real_factory(url)
    be._relay_factory = factory
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN          # held: may have gone out
    assert "Check the wallet before retrying" in res.error
    assert relay.publishes_of("pay_invoice") == 1


# --------------------------------------------------------------------------- #
# Read-only calls after a wait                                                #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("idle_reopen", [45.0, NEVER])
def test_lookup_after_a_long_wait_answers_first_time(w, idle_reopen):
    clock, wallet, relay, be = w
    be.idle_reopen = idle_reopen
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS
    clock.advance(600)
    kinds = _exchanges(be)
    ws = be.status(p.payment_hash, 1000)
    assert ws.outcome is Outcome.SUCCESS
    assert kinds == ["result"]                     # no wasted "not sent" first
    assert relay.publishes_of("lookup_invoice") == 1


@pytest.mark.parametrize("idle_reopen", [45.0, NEVER])
def test_balance_after_a_long_wait_answers_first_time(w, idle_reopen):
    clock, wallet, relay, be = w
    be.idle_reopen = idle_reopen
    clock.advance(600)
    kinds = _exchanges(be)
    assert be.balance() == 1_000_000
    assert be.last_error == "" and kinds == ["result"]


# --------------------------------------------------------------------------- #
# A half-open connection: silence, not an error                               #
# --------------------------------------------------------------------------- #
def test_a_silent_reused_connection_costs_seconds_not_the_answer(w):
    clock, wallet, relay, be = w
    be.idle_reopen = NEVER
    relay.idle_close, relay.idle_silent = 30.0, True
    p, _res = _pay(be, wallet)
    clock.advance(40)                              # half-open now
    wallet.reply_delay = 18.0                      # a slow wallet: most of the 20 s window
    kinds = _exchanges(be)
    start = clock.m
    ws = be.status(p.payment_hash, 1000)
    assert ws.outcome is Outcome.SUCCESS and not ws.no_answer
    assert kinds == ["result"]
    # The silent socket cost the short first try only, then the reply's own window.
    assert clock.m - start <= be.reused_subscribe_timeout + 18.0 + 0.5
    assert relay.publishes_of("lookup_invoice") == 1


def test_a_silent_reused_connection_still_pays_once(w):
    clock, wallet, relay, be = w
    be.idle_reopen = NEVER
    relay.idle_close, relay.idle_silent = 30.0, True
    old = be._relay
    n_sent = len(old.sent)
    clock.advance(40)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS
    assert [m[0] for m in old.sent[n_sent:]] == ["REQ"]   # lost into the silence
    assert relay.publishes_of("pay_invoice") == 1 and wallet.paid_count == 1


def test_the_wallet_info_is_fetched_on_a_fresh_connection_after_a_wait():
    clock, wallet, relay = world()
    relay.idle_close = 60.0
    be = make_backend(wallet, relay, clock)
    be.idle_reopen = NEVER
    be._open()                                     # a connection opened, then left idle
    clock.advance(120)
    assert be.balance() == 1_000_000
    assert relay.idle_closed == 1
