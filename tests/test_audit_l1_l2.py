"""Audit 29 Nov, L1 and L2: a payee's own invoice and server can't shorten the
wait before a resend, nor stall a run.

L1: the payee sets an invoice's timestamp and expiry. A wallet's "failed" is
final only once the invoice has expired AND a day has passed since the send
(``held.FAILED_FINAL_FLOOR_SECONDS``); an invoice with two expiries is never
paid; the invoice's expiry never stands in for the send time.

L2: one deadline for a whole request to a payee's server: name lookup,
connect (at most ``LNURL_MAX_IPS`` addresses), TLS and answer.

All offline: name lookups and sockets are patched, nothing reaches a network.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from datetime import datetime, timedelta, timezone

import httpcore
import pytest

import kesa.backends.base as base
from kesa import backends, held, runner
from kesa.backends.base import UNREADABLE_INVOICE, bolt11_fields
from kesa.backends.blink import BlinkBackend
from kesa.config import Config
from kesa.csv_io import ResultRecord, load_results, write_results
from kesa.models import Outcome, PayoutRow, WalletStatus

from bolt11_fakes import make_invoice
from conftest import FakeBackend
from nwc_fakes import make_backend as make_nwc, world

H = "ab" * 32
FAILED = WalletStatus(outcome=Outcome.FAILURE, detail="Failed.")
DAY = held.FAILED_FINAL_FLOOR_SECONDS
MARKED = "marked not sent after wallet check 2026-11-29 10:05 UTC (was sending)"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ago(seconds: float) -> str:
    return _iso(time.time() - seconds)


def _expires_of(**kw) -> str:
    """The recorded expiry (as the runner writes it) of a payee's invoice."""
    return runner._iso_utc(bolt11_fields(make_invoice(H, **kw))["expires_at"])


# --------------------------------------------------------------------------- #
# L1: the invoice itself                                                      #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("expiries", [[86400, 1], [1, 86400], [600, 600]])
def test_an_invoice_with_two_expiries_cant_be_read(expiries):
    # Decoders differ on which one counts (lnd takes the first): Kesa and the
    # wallet could read a different expiry.
    assert bolt11_fields(make_invoice(H, expiry=expiries)) is None
    assert bolt11_fields(make_invoice(H, expiry=[600]))["expires_at"] == 1_700_000_600


class _Resp:
    status_code, headers, is_redirect = 200, {}, False

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _Payee:
    def __init__(self, pr):
        self.pr, self.posts = pr, []

    def request(self, method, url, **kw):
        if ".well-known/lnurlp/" in url:
            return _Resp({"tag": "payRequest", "callback": "https://ln.example/cb",
                          "minSendable": 1000, "maxSendable": 10 ** 11})
        return _Resp({"pr": self.pr})

    def post(self, *a, **k):
        self.posts.append(a)
        raise AssertionError("nothing may reach the wallet")

    def close(self):
        pass


def test_an_invoice_with_two_expiries_is_never_paid(monkeypatch):
    monkeypatch.setattr(base, "_host_is_public", lambda host: True)
    payee = _Payee(make_invoice(H, expiry=[86400, 1], hrp="lnbc100n"))
    be = BlinkBackend(Config(api_key="k", wallet_id="w", api_url="http://x"), client=payee)
    prepared, why = be.prepare("x@pay.example", 10)
    assert prepared is None and why == UNREADABLE_INVOICE
    assert payee.posts == []


def test_an_invoice_dated_1970_has_long_expired():
    # ts=0: the invoice says it expired at 01:00 on 1 Jan 1970.
    assert _expires_of(timestamp=0) == "1970-01-01T01:00:00Z"


# --------------------------------------------------------------------------- #
# L1: when a wallet's "failed" is final                                       #
# --------------------------------------------------------------------------- #
def test_failed_is_final_a_day_after_the_send_however_soon_the_invoice_expires():
    sent = 1_800_000_000.0
    slack = held.EXPIRY_SLACK_SECONDS
    assert held.failed_final_after(sent + 30, sent) == sent + DAY + slack       # x=30
    assert held.failed_final_after(3600, sent) == sent + DAY + slack            # ts=0
    assert held.failed_final_after(sent + 2 * DAY, sent) == sent + 2 * DAY + slack
    assert held.failed_final_after(None, sent) is None
    assert held.failed_final_after(sent + 30, None) is None


@pytest.mark.parametrize("expires", ["1970-01-01T01:00:00Z",      # ts=0
                                     "now+30"])                   # a 30-second hold invoice
def test_a_short_or_ancient_expiry_doesnt_make_failed_final(expires):
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    sent = now - timedelta(minutes=3)
    if expires == "now+30":
        expires = _iso(sent.timestamp() + 30)
    sent_at = _iso(sent.timestamp())
    outcome, message = held.wallet_verdict(FAILED, expires, now=now, attempted_at=sent_at)
    assert outcome is None and "Check again after" in message
    later = sent + timedelta(seconds=DAY + held.EXPIRY_SLACK_SECONDS)
    assert held.wallet_verdict(FAILED, expires, now=later - timedelta(seconds=1),
                               attempted_at=sent_at)[0] is None
    assert held.wallet_verdict(FAILED, expires, now=later,
                               attempted_at=sent_at)[0] == held.OUTCOME_NOT_SENT


def test_failed_with_no_send_time_waits_for_you():
    # The expiry alone (the payee's) never makes it final.
    outcome, message = held.wallet_verdict(FAILED, "1970-01-01T01:00:00Z")
    assert outcome is None and "Check your wallet" in message


def test_a_long_invoice_still_waits_for_its_expiry():
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    sent = _iso((now - timedelta(days=2)).timestamp())
    expires = _iso((now + timedelta(hours=1)).timestamp())
    assert held.wallet_verdict(FAILED, expires, now=now, attempted_at=sent)[0] is None


def test_the_invoice_expiry_never_stands_in_for_the_send_time():
    now = datetime(2026, 11, 29, tzinfo=timezone.utc).timestamp()
    assert held.release_after_limit("2099-01-01T00:00:00Z", now=now) is None  # future
    assert held.release_after_limit("", now=now) is None
    assert held.release_after_limit("2026-11-01T00:00:00Z", now=now) == \
        datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp() + held.LONGEST_PAYMENT_SECONDS


def test_nwc_holds_a_hold_invoices_failed_for_a_day():
    # A payee's hold invoice with x=30: the wallet says PAYMENT_FAILED (and its
    # lookup agrees) while the payee may still be holding the payment.
    clock, wallet, relay = world()
    be = make_nwc(wallet, relay, clock)
    wallet.pay_action, wallet.record_as = "error:PAYMENT_FAILED", "failed"
    for expires_at in (int(clock.t) + 30, 3600):          # x=30; ts=0
        p = wallet.invoice(1000)
        p.expires_at = expires_at
        sent = clock.t
        res = be.pay_prepared(p, "bob@example.com", 1000)
        assert res.outcome is Outcome.UNKNOWN, expires_at
        assert held.when_words(sent + DAY + held.EXPIRY_SLACK_SECONDS) in res.error
        be.stopped_reason = ""


def test_nwc_failed_once_a_day_has_passed_is_final():
    clock, wallet, relay = world()
    be = make_nwc(wallet, relay, clock)
    sent = clock.t
    clock.advance(DAY + held.EXPIRY_SLACK_SECONDS)
    assert be._failed("no route", 3600, sent).outcome is Outcome.FAILURE
    assert be._failed("no route", int(clock.t) + 60, sent).outcome is Outcome.UNKNOWN
    assert be._failed("no route", None, sent).outcome is Outcome.UNKNOWN


class _Wallet(FakeBackend):
    """A wallet whose lookup says the payment failed."""

    name, wallet_identity = "nwc", "pub-1"

    def status(self, payment_hash, amount_sats=None):
        return FAILED


def _held_file(tmp_path, *, status, error, attempted, expires):
    row = PayoutRow(address="b@pay.example", amount_sats=10, row_id="r1", line_no=1)
    out = tmp_path / "x.results.csv"
    be = _Wallet()
    write_results(out, [ResultRecord(row=row, status=status, error=error, payment_hash=H,
                                     invoice_expires_at=expires, attempted_at=attempted,
                                     wallet=backends.wallet_ref(be))])
    return row, out, be


@pytest.mark.parametrize("expires", ["1970-01-01T01:00:00Z", "short"])
def test_a_held_hold_invoice_row_is_not_resent_within_a_day(tmp_path, expires):
    # The resume asks the wallet: "failed", but the send was an hour ago.
    sent = time.time() - 3600
    expires = _iso(sent + 30) if expires == "short" else expires
    row, out, be = _held_file(tmp_path, status="unknown", error="no answer",
                              attempted=_iso(sent), expires=expires)
    runner.run([row], be, out, fee_buffer=0, confirm=True, report=False)
    assert be.pay_calls == []
    assert load_results(out)["r1"].status == "unknown"


def test_a_held_row_failed_a_day_ago_is_settled_then_resent(tmp_path):
    row, out, be = _held_file(tmp_path, status="unknown", error="no answer",
                              attempted=_ago(DAY + 600), expires="1970-01-01T01:00:00Z")
    runner.run([row], be, out, fee_buffer=0, confirm=True, report=False)
    assert be.pay_calls == [] and load_results(out)["r1"].status == "failed"
    runner.run([row], be, out, fee_buffer=0, confirm=True, report=False)
    assert [c["address"] for c in be.pay_calls] == ["b@pay.example"]


@pytest.mark.parametrize("attempted,verdict", [(3600, "hold"), (DAY + 600, "send")])
def test_a_marked_row_waits_a_day_after_a_short_invoice(attempted, verdict):
    sent = time.time() - attempted
    be = _Wallet()
    rec = ResultRecord(row=PayoutRow(address="b@pay.example", amount_sats=10),
                       status="failed", error=MARKED, payment_hash=H,
                       invoice_expires_at=_iso(sent + 30), attempted_at=_iso(sent),
                       wallet=backends.wallet_ref(be))
    got, why = runner._confirm_not_sent(rec, 10, [], be)
    assert got == verdict
    if verdict == "hold":
        assert "Check again after" in why


def test_a_marked_failed_row_with_no_send_time_waits_for_you():
    be = _Wallet()
    rec = ResultRecord(row=PayoutRow(address="b@pay.example", amount_sats=10),
                       status="failed", error=MARKED, payment_hash=H,
                       invoice_expires_at="1970-01-01T01:00:00Z", attempted_at="",
                       wallet=backends.wallet_ref(be))
    got, why = runner._confirm_not_sent(rec, 10, [], be)
    assert got == "hold" and "give up on it" in why


# --------------------------------------------------------------------------- #
# L2: one deadline for a whole request                                        #
# --------------------------------------------------------------------------- #
def _forty(host, port, *a, **k):
    return [(socket.AF_INET, 0, 0, "", (f"93.184.216.{i}", 0)) for i in range(1, 41)]


class _Clock:
    def __init__(self):
        self.t = 1_000.0

    def __call__(self):
        return self.t


def test_forty_blackholed_addresses_take_one_connect_timeout(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(base.time, "monotonic", clock)
    monkeypatch.setattr(base.socket, "getaddrinfo", _forty)
    tried = []

    def blackhole(self, host, port, timeout=None, **kw):
        tried.append((host, timeout))
        clock.t += timeout                    # waits out the whole timeout
        raise httpcore.ConnectTimeout("timed out")
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", blackhole)
    start = clock.t
    with pytest.raises(httpcore.ConnectTimeout):
        base._PublicOnlyNetwork().connect_tcp("many.example", 443, timeout=10.0)
    assert clock.t - start == pytest.approx(10.0)            # not 40 x 10 s
    assert [t for _h, t in tried] == pytest.approx([3.5, 3.5, 3.0])


def test_at_most_four_addresses_are_tried(monkeypatch):
    monkeypatch.setattr(base.socket, "getaddrinfo", _forty)
    tried = []

    def refused(self, host, port, **kw):
        tried.append(host)
        raise httpcore.ConnectError("refused")
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", refused)
    with pytest.raises(httpcore.ConnectError):
        base._PublicOnlyNetwork().connect_tcp("many.example", 443, timeout=10.0)
    assert tried == [f"93.184.216.{i}" for i in range(1, base.LNURL_MAX_IPS + 1)]


def test_a_dead_first_address_leaves_time_for_the_next(monkeypatch):
    # A broken IPv6 route, then a working IPv4 address: the dead one gets only
    # its share of the time, and what it didn't use passes on.
    clock = _Clock()
    monkeypatch.setattr(base.time, "monotonic", clock)
    monkeypatch.setattr(base.socket, "getaddrinfo", lambda h, p, *a, **k: [
        (socket.AF_INET6, 0, 0, "", ("2606:2800:220:1::1", 0, 0, 0)),
        (socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))])
    timeouts = []

    def connect(self, host, port, timeout=None, **kw):
        timeouts.append((host, timeout))
        if ":" in host:
            clock.t += timeout                # a blackhole
            raise httpcore.ConnectTimeout("timed out")
        return object()
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    base._PublicOnlyNetwork().connect_tcp("dual.example", 443, timeout=10.0)
    assert timeouts == [("2606:2800:220:1::1", 5.0), ("93.184.216.34", 5.0)]


def test_slow_addresses_share_one_deadline(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(base.time, "monotonic", clock)
    monkeypatch.setattr(base.socket, "getaddrinfo", _forty)
    timeouts = []

    def slow(self, host, port, timeout=None, **kw):
        timeouts.append(timeout)
        clock.t += 1.0                        # fails fast: its time passes on
        raise httpcore.ConnectTimeout("timed out")
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", slow)
    with pytest.raises(httpcore.ConnectTimeout):
        base._PublicOnlyNetwork().connect_tcp("many.example", 443, timeout=10.0)
    assert timeouts == pytest.approx([3.5, 3.5, 8 / 2, 7 / 1])   # at least 3.5 s each


def test_the_request_deadline_covers_the_connect(monkeypatch):
    # A connect that took 15 s leaves 5 s of the 20 for the TLS and the answer.
    clock = _Clock()
    monkeypatch.setattr(base.time, "monotonic", clock)
    monkeypatch.setattr(base.socket, "getaddrinfo", _forty)

    class Stream:
        def read(self, n, timeout=None):
            clock.t += timeout
            raise httpcore.ReadTimeout("slow")

        def write(self, buf, timeout=None):
            pass

    def connect(self, host, port, timeout=None, **kw):
        clock.t += 15.0
        return Stream()
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    with base._payee_deadline():
        start = clock.t
        stream = base._PublicOnlyNetwork().connect_tcp("slow.example", 443, timeout=30.0)
        stream.write(b"GET / HTTP/1.1\r\n\r\n")
        with pytest.raises(httpcore.ReadTimeout):
            stream.read(4096)
        assert clock.t - start == pytest.approx(base.LNURL_DEADLINE)


def test_a_connect_with_no_time_left_is_never_tried(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(base.time, "monotonic", clock)
    monkeypatch.setattr(base.socket, "getaddrinfo", _forty)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp",
                        lambda *a, **k: pytest.fail("must not connect"))
    with base._payee_deadline():
        clock.t += base.LNURL_DEADLINE
        with pytest.raises((httpcore.ConnectError, httpcore.ConnectTimeout)):
            base._PublicOnlyNetwork().connect_tcp("late.example", 443, timeout=10.0)


@pytest.fixture
def hung_dns(monkeypatch):
    """Name lookups that hang (a payee's slow name server) until the test ends."""
    release = threading.Event()
    calls = []

    def hang(host, port, *a, **k):
        calls.append(host)
        release.wait(10)
        raise socket.gaierror("gave up")
    monkeypatch.setattr(base.socket, "getaddrinfo", hang)
    yield calls
    release.set()


def test_a_hung_name_lookup_is_given_up_on(hung_dns):
    started = time.monotonic()
    assert base._public_ips("slow.example", 0.2) == []
    assert time.monotonic() - started < 2.0 and hung_dns == ["slow.example"]


def test_a_hung_name_lookup_fits_in_the_request_deadline(monkeypatch, hung_dns):
    # The real payee client, end to end: the pre-check's lookup and the
    # connect's share one deadline (shortened here), and nothing is connected.
    monkeypatch.setattr(base, "LNURL_DEADLINE", 0.3)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp",
                        lambda *a, **k: pytest.fail("must not connect"))
    be = BlinkBackend(Config(api_key="k", wallet_id="w"))
    be.payee_client                    # built first: loading its certificates takes time
    started = time.monotonic()
    try:
        assert be._safe_get("https://slow.example/.well-known/lnurlp/a") is None
    finally:
        be.close()
    assert time.monotonic() - started < 2.0


def test_ipv6_and_ipv4_take_turns(monkeypatch):
    # Four IPv6 addresses first (a broken IPv6 route here): IPv4 is still tried.
    monkeypatch.setattr(base.socket, "getaddrinfo", lambda h, p, *a, **k: [
        (socket.AF_INET6, 0, 0, "", (f"2606:2800:220:1::{i}", 0, 0, 0)) for i in range(1, 5)
    ] + [(socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))])
    tried = []

    def connect(self, host, port, **kw):
        tried.append(host)
        if ":" in host:
            raise httpcore.ConnectError("no IPv6 route")
        return object()
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    base._PublicOnlyNetwork().connect_tcp("v6first.example", 443, timeout=10.0)
    assert tried == ["2606:2800:220:1::1", "93.184.216.34"]


def test_a_reused_connection_takes_the_new_requests_deadline(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(base.time, "monotonic", clock)

    class Quiet:
        def read(self, n, timeout=None):
            return b"x"

        def write(self, buf, timeout=None):
            pass
    with base._payee_deadline():
        stream = base._DeadlineStream(Quiet())
        stream.write(b"GET /1 HTTP/1.1\r\n\r\n")
    clock.t += base.LNURL_DEADLINE + 5                     # the first request's time is up
    with base._payee_deadline():                           # a second request, kept alive
        clock.t += 15.0                                    # its pre-check took 15 s
        stream.write(b"GET /2 HTTP/1.1\r\n\r\n")
        assert stream._left(None) == pytest.approx(5.0)    # its own 20 s, not a fresh 20
        stream.read(4096)


def test_the_pre_check_and_the_connect_share_one_deadline(monkeypatch, hung_dns):
    # The pre-check passes; the connect's own lookup hangs: still bounded by the
    # fetch's deadline (shortened here), and nothing is connected.
    monkeypatch.setattr(base, "LNURL_DEADLINE", 0.3)
    monkeypatch.setattr(base, "_host_is_public", lambda host: True)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp",
                        lambda *a, **k: pytest.fail("must not connect"))
    be = BlinkBackend(Config(api_key="k", wallet_id="w"))
    be.payee_client                    # built first: loading its certificates takes time
    started = time.monotonic()
    try:
        assert be._safe_get("https://slow.example/.well-known/lnurlp/a") is None
    finally:
        be.close()
    assert time.monotonic() - started < 2.0 and hung_dns == ["slow.example"]


def test_redirect_hops_share_one_deadline(monkeypatch):
    # A payee that redirects to itself: every hop runs under the same deadline
    # (the transport enforces it; here the fake client only records it).
    clock = _Clock()
    monkeypatch.setattr(base.time, "monotonic", clock)
    monkeypatch.setattr(base, "_host_is_public", lambda host: True)
    seen = []

    class Redirects:
        def request(self, method, url, **kw):
            seen.append(base._request_deadline.get())
            clock.t += 8.0
            return type("R", (), {"is_redirect": True, "status_code": 302,
                                  "headers": {"location": "https://p.example/next"}})()
    be = BlinkBackend(Config(api_key="k", wallet_id="w"), client=Redirects())
    assert be._safe_get("https://p.example/start") is None
    assert len(seen) == 4 and len(set(seen)) == 1             # one deadline for all


def test_forty_blackholed_addresses_through_the_payee_client(monkeypatch):
    # End to end through httpx: one request gives up within its deadline.
    monkeypatch.setattr(base, "LNURL_DEADLINE", 0.5)
    monkeypatch.setattr(base.socket, "getaddrinfo", _forty)
    tried = []

    def blackhole(self, host, port, timeout=None, **kw):
        tried.append(host)
        time.sleep(min(timeout, 0.2))
        raise httpcore.ConnectTimeout("timed out")
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", blackhole)
    be = BlinkBackend(Config(api_key="k", wallet_id="w"))
    be.payee_client                    # built first: loading its certificates takes time
    started = time.monotonic()
    try:
        assert be._safe_get("https://many.example/.well-known/lnurlp/a") is None
    finally:
        be.close()
    assert time.monotonic() - started < 2.0
    assert 1 <= len(tried) <= base.LNURL_MAX_IPS


def test_no_lookup_thread_once_time_is_up(monkeypatch):
    monkeypatch.setattr(base.socket, "getaddrinfo",
                        lambda *a, **k: pytest.fail("must not look up"))
    assert base._public_ips("late.example", 0.0) == []


def test_a_lookup_error_is_still_the_lookups_own(monkeypatch):
    def bad(host, port, *a, **k):
        raise UnicodeError("label too long")
    monkeypatch.setattr(base.socket, "getaddrinfo", bad)
    with pytest.raises(UnicodeError):
        base._getaddrinfo("x" * 300, 1.0)
    monkeypatch.setattr(base.socket, "getaddrinfo",
                        lambda h, p, *a, **k: json.loads('[[2, 1, 6, "", ["93.184.216.34", 0]]]'))
    assert base._public_ips("ok.example") == ["93.184.216.34"]
