"""A relay that closes idle connections (offline).

Found on a real overnight run (30 Nov 2026, Coinos over relay.coinos.io, a
120 s wait between payments): the relay closed the socket during each wait,
the next payment's subscription failed on it ("The relay closed the
connection. Nothing was sent.") and the one after worked on a fresh socket,
so rows went paid, failed, paid, failed.

The rules under test: before the publish, a stale reused connection is
replaced (an idle one up front, a failing one once more on a fresh socket),
and a fresh connection that fails (a stalled handshake, an unconfirmed
subscription) gets one more fresh try, so the row pays; after the publish
nothing is ever published again, whatever the connection does.
"""

from __future__ import annotations

import socket

import pytest

import kesa.runner as runner_mod
from kesa.backends.relay import CONNECT_TIMEOUT, RelayConnection, RelayError, RelayRefused
from kesa.csv_io import load_results
from kesa.models import Outcome
from kesa.runner import run

from nwc_fakes import (RELAY_URL, FakeClock, FakeRelay, FakeWallet, make_backend,
                       world)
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

    def no_retry(sub, filt, **_kw):                # the old pre-publish step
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


def test_after_a_stale_socket_two_fresh_tries_and_then_nothing_is_sent(w):
    clock, wallet, relay, be = w
    be.idle_reopen = NEVER
    clock.advance(120)
    real_factory = be._relay_factory

    def factory(url):
        relay.down = True                          # the fresh connections fail too
        return real_factory(url)
    be._relay_factory = factory
    before = len(relay.connections)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
    assert len(relay.connections) == before + 2    # two fresh tries, no more
    assert all(c.closed_by_client for c in relay.connections[before:])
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


def test_a_fresh_connection_refusing_the_subscription_is_not_retried(w):
    """A relay that says no (auth-required, rate-limited) won't change its
    mind 1.5 s later: only a stall or a failed connect gets a second try."""
    clock, wallet, relay, be = w
    be._drop()                                     # nothing to reuse
    relay.refuse_subs = True
    before = len(relay.connections)
    start = clock.m
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
    assert len(relay.connections) == before + 1
    assert _reqs(relay.connections[-1]) == 1
    assert clock.m == start                        # no pause either
    assert relay.publishes_of("pay_invoice") == 0


def test_a_refused_connection_is_not_retried(w):
    clock, wallet, relay, be = w
    be._drop()
    relay.refuse_opens = True
    before = len(relay.connections)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "refused the connection" in res.error
    assert len(relay.connections) == before + 1
    assert relay.publishes_of("pay_invoice") == 0


def test_a_fresh_connection_that_cant_connect_is_tried_once_more_then_not_sent(w):
    clock, wallet, relay, be = w
    be._drop()
    relay.down = True
    before = len(relay.connections)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
    assert len(relay.connections) == before + 2
    assert all(c.closed_by_client for c in relay.connections[before:])
    assert relay.publishes_of("pay_invoice") == 0


# --------------------------------------------------------------------------- #
# A fresh connection that fails before the publish (1 Dec 2026, row 32 of a   #
# 210-payment Coinos run: the websocket handshake stalled past 10 s)          #
# --------------------------------------------------------------------------- #
def test_a_handshake_that_stalls_once_is_tried_again_and_pays_once(w):
    clock, wallet, relay, be = w
    be._drop()                                     # every payment opens a new connection
    relay.stall_opens = 1
    before = len(relay.connections)
    start = clock.m
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS and not res.reconciled
    assert relay.publishes_of("pay_invoice") == 1 and wallet.paid_count == 1
    stalled, fresh = relay.connections[before:]
    assert stalled.closed_by_client and stalled.sent == []   # closed, never written to
    assert be._relay is fresh
    # The stall's 10 s, then the pause, before the second try.
    assert clock.m - start >= CONNECT_TIMEOUT + be.fresh_retry_pause


def test_a_handshake_that_stalls_twice_is_not_sent(w):
    clock, wallet, relay, be = w
    be._drop()
    relay.stall_opens = 2
    before = len(relay.connections)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE
    assert "took too long to answer" in res.error and "Nothing was sent" in res.error
    assert len(relay.connections) == before + 2    # once more, no more
    assert all(c.closed_by_client for c in relay.connections[before:])
    assert relay.publishes_of("pay_invoice") == 0 and wallet.paid_count == 0


def test_a_subscription_not_confirmed_once_is_tried_again_and_pays_once(w):
    clock, wallet, relay, be = w
    be._drop()
    relay.unconfirmed_subs = 1
    before = len(relay.connections)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS
    first, second = relay.connections[before:]
    assert first.closed_by_client
    assert [m[0] for m in first.sent] == ["REQ"]   # the request never went out on it
    assert relay.publishes_of("pay_invoice") == 1 and wallet.paid_count == 1


def test_a_subscription_not_confirmed_twice_is_not_sent(w):
    clock, wallet, relay, be = w
    be._drop()
    relay.unconfirmed_subs = 2
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
    assert "didn't confirm the subscription" in res.error
    assert relay.publishes_of("pay_invoice") == 0


def test_an_idle_connection_replaced_then_a_stall_still_pays_once(w):
    clock, wallet, relay, be = w
    old = be._relay
    n_old = _reqs(old)
    clock.advance(50)                              # past idle_reopen
    relay.stall_opens = 1
    before = len(relay.connections)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS
    assert old.closed_by_client and _reqs(old) == n_old
    assert len(relay.connections) == before + 2
    assert relay.publishes_of("pay_invoice") == 1 and wallet.paid_count == 1


def test_a_stale_socket_then_a_stall_still_pays_once(w):
    clock, wallet, relay, be = w
    be.idle_reopen = NEVER
    old = be._relay
    n_sent = len(old.sent)
    clock.advance(120)                             # the relay closed it meanwhile
    relay.stall_opens = 1
    before = len(relay.connections)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS
    assert [m[0] for m in old.sent[n_sent:]] == ["REQ"]
    assert len(relay.connections) == before + 2
    assert relay.publishes_of("pay_invoice") == 1 and wallet.paid_count == 1


def test_the_slowest_way_to_a_publish_is_inside_the_request_expiry(w):
    """A silent reused socket (3 s), a fresh one whose subscription is never
    confirmed (10 s), the pause, then a fresh one that works: the request
    still reaches the wallet before its expiration (the fake wallet ignores
    an expired request, as the spec says)."""
    clock, wallet, relay, be = w
    be.idle_reopen = NEVER
    relay.idle_close, relay.idle_silent = 30.0, True
    clock.advance(40)                              # half-open now
    relay.unconfirmed_subs = 1
    start = clock.m
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS
    assert relay.publishes_of("pay_invoice") == 1 and wallet.paid_count == 1
    assert clock.m - start < be.expiry_seconds / 2


def test_no_second_fresh_try_once_too_much_time_has_gone(w):
    clock, wallet, relay, be = w
    be._drop()
    be.fresh_retry_within = 5.0                    # the stall alone takes 10 s
    relay.stall_opens = 1
    before = len(relay.connections)
    start = clock.m
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
    assert len(relay.connections) == before + 1
    assert clock.m - start == pytest.approx(CONNECT_TIMEOUT)   # no pause either
    assert relay.publishes_of("pay_invoice") == 0


def _publish_by(be) -> float:
    """Seconds after signing by which a pay request must be out."""
    return be.expiry_seconds - be.max_clock_skew - be.publish_margin


def test_the_whole_wait_before_a_publish_is_bounded(w):
    """Everything fails as slowly as it can: a silent reused socket, then two
    stalled handshakes. Nothing goes out, and the time it took is capped."""
    clock, wallet, relay, be = w
    be.idle_reopen = NEVER
    relay.idle_close, relay.idle_silent = 30.0, True
    clock.advance(40)
    relay.stall_opens = 2
    start = clock.m
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
    assert relay.publishes_of("pay_invoice") == 0
    assert clock.m - start <= (be.fresh_retry_within + be.fresh_retry_pause
                               + CONNECT_TIMEOUT + be.subscribe_timeout)


@pytest.mark.parametrize("eose_after", [1.0, 9.0])
def test_the_slow_second_try_never_publishes_past_the_expiry_a_fast_wallet_clock_allows(
        w, eose_after):
    """The slowest second try: a silent reused socket (3 s), a stalled
    handshake (10 s), the pause, a slow open (9 s), then a slow confirmation.
    The wallet's clock is 29 s ahead (Kesa accepts up to 30 s), so from its
    side the request expires 31 s after it was signed. Kesa either gets it
    out in time (paid) or doesn't send it at all (failed): never an expired
    request that leaves the row unknown."""
    clock, wallet, relay, be = w
    be.idle_reopen = NEVER
    relay.idle_close, relay.idle_silent = 30.0, True
    clock.advance(40)
    wallet.clock_offset = 29.0
    relay.stall_opens = 1
    relay.slow_opens = [9.0]
    relay.eose_delays = [eose_after]
    start = clock.m
    p, res = _pay(be, wallet)
    published = relay.publishes_of("pay_invoice")
    if eose_after == 1.0:
        assert res.outcome is Outcome.SUCCESS and published == 1
    else:
        assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
        assert published == 0
        assert clock.m - start <= _publish_by(be) + 1e-6
    assert wallet.paid_count == published


def test_the_publish_by_follows_the_expiration_rounded_down():
    """The expiration tag is whole seconds, rounded down: signed at .6 of a
    second, the request expires 59.4 s later, so it must be out 24.4 s after
    signing, not 25. The same slow path that pays from a whole-second start
    (above, a publish at 24.5 s) is not sent from here."""
    clock = FakeClock(start=1_800_000_000.6)
    wallet = FakeWallet(clock)
    relay = FakeRelay(clock, wallet)
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 1_000_000
    be.idle_reopen = NEVER
    relay.idle_close, relay.idle_silent = 30.0, True
    clock.advance(40)
    wallet.clock_offset = 29.0
    relay.stall_opens = 1
    relay.slow_opens = [9.0]
    relay.eose_delays = [1.0]
    start = clock.m
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
    assert relay.publishes_of("pay_invoice") == 0 and wallet.paid_count == 0
    assert clock.m - start == pytest.approx(_publish_by(be) - 0.6)


def test_without_the_publish_by_cap_that_slow_path_would_send_an_expired_request(w):
    """The case above, with the cap lifted: the request goes out after the
    wallet's expiry, is ignored, and the row is left unknown."""
    clock, wallet, relay, be = w
    be.idle_reopen = NEVER
    be._publish_by = lambda event: None
    relay.idle_close, relay.idle_silent = 30.0, True
    clock.advance(40)
    wallet.clock_offset = 29.0
    relay.stall_opens = 1
    relay.slow_opens = [9.0]
    relay.eose_delays = [9.0]
    p, res = _pay(be, wallet)
    assert relay.publishes_of("pay_invoice") == 1 and wallet.paid_count == 0
    assert res.outcome is Outcome.UNKNOWN


def test_no_second_try_when_too_little_time_is_left_before_the_publish_by(w):
    clock, wallet, relay, be = w
    be._drop()
    be.publish_margin = 15.0                       # publish by 15 s after signing
    relay.stall_opens = 1                          # 10 s gone, 1.5 s pause: 3.5 s left
    before = len(relay.connections)
    start = clock.m
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
    assert len(relay.connections) == before + 1
    assert clock.m - start == pytest.approx(CONNECT_TIMEOUT)
    assert relay.publishes_of("pay_invoice") == 0


def test_a_read_only_request_has_no_publish_by(w):
    clock, wallet, relay, be = w
    assert be._publish_by(be._request_event("get_balance", {})) is None
    ev = be._request_event("pay_invoice", {"invoice": "x"}, expires=True)
    assert be._publish_by(ev) == pytest.approx(clock.m + _publish_by(be))


def test_a_stalled_handshake_on_a_balance_read_still_answers_first_time(w):
    clock, wallet, relay, be = w
    be._drop()
    relay.stall_opens = 1
    kinds = _exchanges(be)
    assert be.balance() == 1_000_000
    assert be.last_error == "" and kinds == ["result"]


def test_a_read_with_the_relay_down_makes_three_connection_tries_not_four(w):
    """A read-only call is already asked twice; the second ask gets no extra
    fresh connection of its own."""
    clock, wallet, relay, be = w
    be._drop()
    relay.stall_opens = 10
    before = len(relay.connections)
    start = clock.m
    assert be.balance() is None
    assert len(relay.connections) == before + 3
    assert clock.m - start == pytest.approx(3 * CONNECT_TIMEOUT + be.fresh_retry_pause)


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


# --------------------------------------------------------------------------- #
# Any error on the first fresh try, not only a RelayError                     #
# --------------------------------------------------------------------------- #
_NON_RELAY = [OSError("the socket broke"), ValueError("a bad frame")]
_NON_RELAY_IDS = ["OSError", "ValueError"]


@pytest.mark.parametrize("exc", _NON_RELAY, ids=_NON_RELAY_IDS)
def test_a_non_relay_error_opening_the_first_fresh_try_is_tried_again_and_pays_once(w, exc):
    clock, wallet, relay, be = w
    be._drop()
    relay.open_errors = [exc]
    before = len(relay.connections)
    start = clock.m
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS and not res.reconciled
    assert relay.publishes_of("pay_invoice") == 1 and wallet.paid_count == 1
    failed, fresh = relay.connections[before:]
    assert failed.closed_by_client and failed.sent == []
    assert be._relay is fresh
    assert clock.m - start >= be.fresh_retry_pause


@pytest.mark.parametrize("exc", _NON_RELAY, ids=_NON_RELAY_IDS)
def test_a_non_relay_error_subscribing_on_the_first_fresh_try_is_tried_again_and_pays_once(
        w, exc):
    clock, wallet, relay, be = w
    be._drop()
    relay.sub_errors = [exc]
    before = len(relay.connections)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS
    first, second = relay.connections[before:]
    assert first.closed_by_client
    assert [m[0] for m in first.sent] == ["REQ"]   # the request never went out on it
    assert relay.publishes_of("pay_invoice") == 1 and wallet.paid_count == 1


def test_a_non_relay_error_on_both_fresh_tries_is_not_sent(w):
    clock, wallet, relay, be = w
    be._drop()
    relay.open_errors = [OSError("one"), ValueError("two")]
    before = len(relay.connections)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
    assert "ValueError" in res.error               # the last try's error, by its type only
    assert len(relay.connections) == before + 2    # once more, no more
    assert all(c.closed_by_client for c in relay.connections[before:])
    assert relay.publishes_of("pay_invoice") == 0 and wallet.paid_count == 0


# --------------------------------------------------------------------------- #
# The real RelayConnection against a relay that never finishes the handshake  #
# --------------------------------------------------------------------------- #
STALL = 0.2               # the connect limit in these tests (seconds, real time)


class _NoTls:
    """Hands the plain socket back: the websocket handshake is what's tested."""

    def wrap_socket(self, sock, server_hostname=None):
        return sock


def _silent_relay(answer: bytes = b"", *, tls: bool = False):
    """A real RelayConnection over a local socket pair whose far end accepts
    the connection, then says ``answer`` (or nothing) and no more."""
    client, server = socket.socketpair()
    if answer:
        server.sendall(answer)
    opened = []

    def open_socket(host, port, timeout):
        opened.append((host, port))
        return client
    kw = {} if tls else {"tls_context": _NoTls}
    conn = RelayConnection(RELAY_URL, connect_timeout=STALL, open_socket=open_socket, **kw)
    return conn, server, opened


def _heard(server) -> bytes:
    """Everything the client wrote, up to its close."""
    server.settimeout(2.0)                         # only a bound if the test is broken
    got = b""
    while True:
        try:
            chunk = server.recv(65536)
        except OSError:                            # a reset ends it too
            break
        if not chunk:
            break
        got += chunk
    return got


@pytest.mark.parametrize("answer", [b"", b"HTTP/1.1 101 Switching Protocols\r\n"],
                         ids=["never-answers", "answers-half-then-stalls"])
def test_the_real_connection_reports_a_stalled_websocket_handshake_as_a_retryable_error(answer):
    conn, server, opened = _silent_relay(answer)
    try:
        with pytest.raises(RelayError) as info:
            conn.open()
        # A RelayError that is not a refusal: the NWC backend tries once more.
        assert not isinstance(info.value, RelayRefused)
        assert str(info.value) == "The relay took too long to answer."
        assert opened == [("relay.test", 443)]
        assert conn.closed and conn._sock is None
        heard = _heard(server)
        assert heard.startswith(b"GET /v1 HTTP/1.1\r\n")
        assert b"upgrade: websocket" in heard.lower()
    finally:
        server.close()


def test_the_real_connection_reports_a_stalled_tls_handshake_as_a_retryable_error():
    conn, server, _opened = _silent_relay(tls=True)
    try:
        with pytest.raises(RelayError) as info:
            conn.open()
        assert not isinstance(info.value, RelayRefused)
        assert str(info.value).startswith("Couldn't connect to the relay")
        assert conn.closed and conn._sock is None
    finally:
        server.close()


def test_the_real_connection_reports_a_refused_upgrade_as_a_refusal():
    """The other side of the line: a relay that answers the upgrade with a
    403 said no, and is not asked again."""
    conn, server, _opened = _silent_relay(
        b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
    try:
        with pytest.raises(RelayRefused):
            conn.open()
        assert conn.closed and conn._sock is None
    finally:
        server.close()


@pytest.mark.parametrize("tls", [False, True], ids=["websocket-stall", "tls-stall"])
def test_a_real_stalled_handshake_then_a_good_relay_pays_exactly_once(w, tls):
    clock, wallet, relay, be = w
    be._drop()
    stalled = []

    def factory(url):
        if not stalled:                            # the first fresh connection: real, stalls
            conn, server, _opened = _silent_relay(tls=tls)
            stalled.append((conn, server))
            return conn
        return relay.factory(url)
    be._relay_factory = factory
    before = len(relay.connections)
    start = clock.m
    try:
        p, res = _pay(be, wallet)
        conn, server = stalled[0]
        assert res.outcome is Outcome.SUCCESS and not res.reconciled
        assert relay.publishes_of("pay_invoice") == 1 and wallet.paid_count == 1
        assert len(relay.connections) == before + 1
        assert be._relay is relay.connections[-1]
        assert conn.closed and conn._sock is None
        assert clock.m - start >= be.fresh_retry_pause
        if not tls:
            # Only the upgrade request went over the stalled socket: no REQ, no EVENT.
            heard = _heard(server)
            assert heard.startswith(b"GET /v1 HTTP/1.1\r\n")
            assert b'"REQ"' not in heard and b'"EVENT"' not in heard
    finally:
        for _conn, server in stalled:
            server.close()


# --------------------------------------------------------------------------- #
# The wallet's info (read-only, the first thing a new backend asks)           #
# --------------------------------------------------------------------------- #
def _fresh_backend():
    clock, wallet, relay = world()
    be = make_backend(wallet, relay, clock)
    assert not be._ready
    return clock, wallet, relay, be


@pytest.mark.parametrize("trouble", ["stall", "unconfirmed", "OSError", "ValueError"])
def test_the_wallet_info_survives_one_failed_fresh_connection(trouble):
    clock, wallet, relay, be = _fresh_backend()
    if trouble == "stall":
        relay.stall_opens = 1
    elif trouble == "unconfirmed":
        relay.unconfirmed_subs = 1
    elif trouble == "OSError":
        relay.open_errors = [OSError("the socket broke")]
    else:
        relay.sub_errors = [ValueError("a bad frame")]
    kinds = _exchanges(be)
    assert be.balance() == 1_000_000
    assert be.last_error == "" and be._ready
    assert kinds == ["result", "result"]           # get_info, get_balance: none wasted
    first, second = relay.connections
    assert first.closed_by_client
    assert be._relay is second and not second.closed
    assert sum(1 for m in second.sent if m[0] == "REQ" and m[1] == "kesa-info") == 1


def test_the_wallet_info_read_directly_survives_a_stalled_handshake():
    clock, wallet, relay, be = _fresh_backend()
    relay.stall_opens = 1
    info = be._fetch_info()
    assert info is not None and info["pubkey"] == wallet.pubkey
    assert len(relay.connections) == 2


def test_the_wallet_info_with_the_relay_down_makes_two_connection_tries():
    """The info fetch is one request with its one fresh retry; a relay that
    is down ends the check there (the read-only call after it never runs)."""
    clock, wallet, relay, be = _fresh_backend()
    relay.stall_opens = 10
    start = clock.m
    assert be.balance() is None
    assert "Couldn't reach the wallet's relay" in be.last_error
    assert len(relay.connections) == 2
    assert all(c.closed_by_client for c in relay.connections)
    assert clock.m - start == pytest.approx(2 * CONNECT_TIMEOUT + be.fresh_retry_pause)
    assert relay.published == [] and not be._ready


def test_a_first_read_whose_relay_fails_after_the_info_makes_three_fresh_tries_not_four():
    """The info comes back, then no subscription is confirmed any more: the
    get_info probe is asked twice, and only its first ask gets the extra
    fresh connection (the info's own connection, reused, then 3 fresh)."""
    clock, wallet, relay, be = _fresh_backend()
    real = be._fetch_info

    def fetch():
        info = real()
        relay.no_eose = True
        return info
    be._fetch_info = fetch
    assert be.balance() is None
    assert "didn't confirm the subscription" in be.last_error
    assert len(relay.connections) == 1 + 3
    assert all(c.closed_by_client for c in relay.connections)
    assert relay.published == []


@pytest.mark.parametrize("trouble, leftover", [
    ("RelayError", "alive"),        # a RelayError leaves no connection: nothing to kill
    ("ValueError", "alive"),
    ("ValueError", "dead"),
])
def test_after_the_info_fails_twice_the_next_read_still_works(trouble, leftover):
    """The info fetch's second try fails too; whatever it leaves behind, the
    next call answers correctly (it may cost a stale-connection check)."""
    clock, wallet, relay, be = _fresh_backend()
    relay.stall_opens = 1
    if trouble == "RelayError":
        relay.unconfirmed_subs = 1
    else:
        relay.sub_errors = [ValueError("a bad frame")]
    assert be.balance() is None and be.last_error
    assert relay.published == [] and not be._ready
    left = be._relay
    if trouble == "RelayError":
        assert left is None
    elif leftover == "dead":
        assert left is not None                    # else the "dead" case tests nothing
    if left is not None and leftover == "dead":
        relay.idle_silent = True
        left.gone = True                           # half-open: writes lost, reads silent
    n = len(relay.connections)
    assert be.balance() == 1_000_000
    assert be.last_error == "" and be._ready
    assert relay.publishes_of("get_balance") == 1
    assert not be._relay.closed and not be._relay.gone
    if left is not None and leftover == "dead":
        assert left.closed_by_client and be._relay is not left
        assert len(relay.connections) == n + 1


@pytest.mark.parametrize("trouble", ["RelayError", "ValueError"])
def test_a_payment_whose_info_fetch_fails_twice_is_not_sent_and_the_next_pays_once(trouble):
    clock, wallet, relay, be = _fresh_backend()
    relay.stall_opens = 1
    if trouble == "RelayError":
        relay.unconfirmed_subs = 1
    else:
        relay.sub_errors = [ValueError("a bad frame")]
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
    assert relay.published == [] and wallet.paid_count == 0
    p2, res2 = _pay(be, wallet)
    assert res2.outcome is Outcome.SUCCESS and not res2.reconciled
    assert relay.publishes_of("pay_invoice") == 1 and wallet.paid_count == 1
