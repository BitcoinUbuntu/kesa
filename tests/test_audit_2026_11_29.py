"""The three Medium findings of the 29 Nov 2026 security audit.

  M3  Every backend refuses an invoice whose fields Kesa can't read (not ASCII
      bech32, a bad checksum, no payment hash or more than one) as a definite
      failure with nothing sent; and a send that raises after the ``sending``
      mark is UNKNOWN (held, never resent) and stops the run cleanly.
  M2  A payee's or relay's text can't stop a run: ``_plain`` drops lone
      surrogates and other text that can't be written as UTF-8, and the
      results file and the report are written even if such text got through.
  M1  A row a person marked "It didn't go out" that has no payment hash
      follows the 30-day rule like a hashed one: never resent at once, never
      moved by Fix failed rows, its mark kept when its lookup fails.

Mock backends and fake clients only: no network, nothing really sent.
"""
from __future__ import annotations

import collections
import json
from datetime import datetime, timedelta, timezone

import pytest

import kesa.backends.base as base
from kesa import held, runner
from kesa.backends.base import (UNREADABLE_INVOICE, PaymentBackend, _plain,
                                bolt11_fields)
from kesa.backends.blink import BlinkBackend
from kesa.backends.nwc import NwcBackend
from kesa.config import Config
from kesa.csv_io import ResultRecord, load_results, results_bytes, write_results
from kesa.models import Outcome, PayoutRow, PayResult, PreparedPayment, ResolveResult
from kesa.report import write_report

from bolt11_fakes import make_invoice
from conftest import FakeBackend
from nwc_fakes import make_backend as make_nwc, world

SURROGATE = json.loads('"bad \\ud800 news"')          # what a JSON escape decodes to
assert "\ud800" in SURROGATE
MARKED = "marked not sent after wallet check 2026-11-26 10:05 UTC (was sending)"


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def public_hosts(monkeypatch):
    monkeypatch.setattr(base, "_host_is_public", lambda host: True)


class _Resp:
    def __init__(self, status_code=200, text="{}"):
        self.status_code = status_code
        self._text = text
        self.headers = {}
        self.is_redirect = False

    def json(self):
        return json.loads(self._text)        # a real decode: escapes and all


class _Payees:
    """Payees' LNURL servers on GET (per address), Blink's GraphQL on POST."""

    def __init__(self, lookups=None, invoices=None):
        self.lookups = lookups or {}         # user -> JSON text of the lnurlp answer
        self.invoices = invoices or {}       # user -> JSON text of the callback answer
        self.posts = []

    def request(self, method, url, **kw):
        if ".well-known/lnurlp/" in url:
            user = url.rsplit("/", 1)[1]
            return _Resp(200, self.lookups.get(user, json.dumps({
                "tag": "payRequest", "callback": f"https://ln.example/cb/{user}",
                "minSendable": 1000, "maxSendable": 10 ** 11})))
        user = url.split("?", 1)[0].rsplit("/", 1)[1]
        return _Resp(200, self.invoices[user])

    def post(self, url, json=None, headers=None, timeout=None):
        q = (json or {}).get("query", "")
        self.posts.append(q)
        assert "lnInvoicePaymentSend" in q, q[:40]
        return _Resp(200, '{"data": {"lnInvoicePaymentSend": {"status": "SUCCESS", '
                          '"errors": [], "transaction": {"id": "tx", "settlementFee": 0}}}}')

    def close(self):
        pass


class _Blink(BlinkBackend):
    def balance(self):
        return 10_000_000


def _blink(client):
    be = _Blink(Config(api_key="k", wallet_id="w", api_url="http://x"), client=client)
    be._sleep = lambda _s: None
    be.reconcile = False
    be.reconcile_delay = 0
    return be


def _pr(text: str) -> str:
    return json.dumps({"pr": text})


def _rows(*specs):
    return [PayoutRow(address=a, amount_sats=n, row_id=f"r{i}", line_no=i)
            for i, (a, n) in enumerate(specs, 1)]


# --------------------------------------------------------------------------- #
# M3: an invoice Kesa can't read is never paid, on any backend                #
# --------------------------------------------------------------------------- #
def test_every_backend_uses_the_one_refusing_prepare():
    assert BlinkBackend.prepare is PaymentBackend.prepare
    assert NwcBackend.prepare is PaymentBackend.prepare


def test_bolt11_fields_wants_ascii_bech32():
    inv = make_invoice("11" * 32)
    assert bolt11_fields(inv)["payment_hash"] == "11" * 32
    assert bolt11_fields(inv + "\ud800") is None
    assert bolt11_fields(inv[:-1] + "é") is None
    assert bolt11_fields("lnéc" + inv[4:]) is None     # non-ASCII in the prefix
    assert bolt11_fields(None) is None and bolt11_fields(42) is None


@pytest.mark.parametrize("pr", [
    make_invoice("11" * 32, extra_hash="22" * 32, hrp="lnbc100n"),   # two p tags
    make_invoice("", hrp="lnbc100n"),                               # no p tag
    "lnbc100n1qqqq",                                                # not an invoice
    "lnbc100n1qqqq\ud800",                                          # and not text
])
def test_blink_never_pays_an_invoice_it_cant_read(public_hosts, pr):
    c = _Payees(invoices={"x": _pr(pr)})
    be = _blink(c)
    prepared, why = be.prepare("x@pay.example", 10)
    assert prepared is None and why == UNREADABLE_INVOICE
    res = be.pay("x@pay.example", 10)
    assert res.outcome is Outcome.FAILURE and res.error == UNREADABLE_INVOICE
    assert c.posts == []                                 # nothing reached the wallet


def test_nwc_refuses_it_before_anything_is_published(public_hosts):
    clock, wallet, relay = world()
    be = make_nwc(wallet, relay, clock)
    be._payee_client = _Payees(invoices={"x": _pr(
        make_invoice("11" * 32, extra_hash="22" * 32, hrp="lnbc100n"))})
    prepared, why = be.prepare("x@pay.example", 10)
    assert prepared is None and why == UNREADABLE_INVOICE
    assert relay.publishes_of("pay_invoice") == 0


def test_a_two_hash_invoice_for_two_rows_fails_both_and_the_run_goes_on(public_hosts,
                                                                        tmp_path):
    # Scenario 1: the same unreadable invoice for two rows. Neither is paid;
    # the row after them is, and nothing is left held or hashless.
    twice = _pr(make_invoice("11" * 32, extra_hash="22" * 32, hrp="lnbc100n"))
    good = _pr(make_invoice("33" * 32, hrp="lnbc100n"))
    c = _Payees(invoices={"a": twice, "b": twice, "c": good})
    out = tmp_path / "x.results.csv"
    rows = _rows(("a@pay.example", 10), ("b@pay.example", 10), ("c@pay.example", 10))
    _, s = runner.run(rows, _blink(c), out, fee_buffer=0, confirm=True, report=False)
    recs = load_results(out)
    assert [recs[f"r{i}"].status for i in (1, 2, 3)] == ["failed", "failed", "paid"]
    assert recs["r1"].error == UNREADABLE_INVOICE and recs["r1"].payment_hash == ""
    assert recs["r3"].payment_hash == "33" * 32
    assert len(c.posts) == 1 and s.held == 0 and s.unknown == 0


def test_a_malformed_invoice_with_a_surrogate_never_stops_the_run(public_hosts, tmp_path):
    # Scenario 2: {"pr": "lnbc10u1qqqq\ud800"} for a 1,000-sat row. Its amount
    # reads, its fields don't: refused before the ``sending`` mark.
    c = _Payees(invoices={"a": '{"pr": "lnbc10u1qqqq\\ud800"}',
                          "b": _pr(make_invoice("44" * 32, hrp="lnbc10u"))})
    out = tmp_path / "x.results.csv"
    rows = _rows(("a@pay.example", 1000), ("b@pay.example", 1000))
    runner.run(rows, _blink(c), out, fee_buffer=0, confirm=True, report=True)
    recs = load_results(out)
    assert (recs["r1"].status, recs["r1"].error) == ("failed", UNREADABLE_INVOICE)
    assert recs["r2"].status == "paid" and len(c.posts) == 1


class _BreaksOnSend(FakeBackend):
    """Two-step backend whose pay_prepared raises for one address."""

    def __init__(self, breaks_on, **kw):
        super().__init__(**kw)
        self.breaks_on, self.sent = breaks_on, collections.Counter()

    def prepare(self, address, amount_sats, memo=""):
        h = format(abs(hash(address)) % (16 ** 8), "08x") * 8
        return PreparedPayment(bolt11=f"lnbc{amount_sats}0n1x", payment_hash=h), ""

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        if address == self.breaks_on:
            raise UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")
        self.sent[address] += 1
        return PayResult(outcome=Outcome.SUCCESS, tx_id=f"tx-{address}", fee_sats=0)


def test_a_send_that_raises_is_held_and_the_run_stops_cleanly(tmp_path):
    out = tmp_path / "x.results.csv"
    rows = _rows(("a@blink.sv", 10), ("b@blink.sv", 11), ("c@blink.sv", 12))
    be = _BreaksOnSend("b@blink.sv")
    _, s = runner.run(rows, be, out, fee_buffer=0, confirm=True, report=True)
    recs = load_results(out)
    assert [recs[f"r{i}"].status for i in (1, 2, 3)] == ["paid", "unknown", ""]
    assert "UnicodeEncodeError" in recs["r2"].error and recs["r2"].payment_hash
    assert s.unknown == 1 and s.stopped_unsent == 1
    assert be.sent == {"a@blink.sv": 1}
    # The resume: the held row is never resent; the one not reached is paid.
    again = _BreaksOnSend("nobody")
    _, s2 = runner.run(rows, again, out, fee_buffer=0, confirm=True, report=False)
    assert again.sent == {"c@blink.sv": 1} and s2.held == 1
    assert load_results(out)["r2"].status == "unknown"


# --------------------------------------------------------------------------- #
# M2: odd text from a payee or a relay never stops a run                      #
# --------------------------------------------------------------------------- #
def test_plain_drops_what_utf8_cant_hold():
    for odd in (SURROGATE, "a\udfffb", "pua ", "unassigned \U000e0080 x"):
        out = _plain(odd)
        out.encode("utf-8")                               # never raises
        assert "�" in out
    assert _plain("fine é text") == "fine é text"
    assert _plain("tab\there​") == "tab here"


def test_a_surrogate_in_a_payee_error_skips_that_row_only(public_hosts, tmp_path):
    c = _Payees(lookups={"a": '{"status": "ERROR", "reason": "bad \\ud800"}'},
                invoices={"b": _pr(make_invoice("55" * 32, hrp="lnbc100n"))})
    out = tmp_path / "x.results.csv"
    rows = _rows(("a@pay.example", 10), ("b@pay.example", 10))
    runner.run(rows, _blink(c), out, fee_buffer=0, confirm=True, report=True)
    recs = load_results(out)
    assert recs["r1"].status == "skipped" and "�" in recs["r1"].error
    assert recs["r2"].status == "paid"


def test_a_surrogate_in_an_invoice_refusal_fails_that_row_only(public_hosts, tmp_path):
    c = _Payees(invoices={"a": '{"status": "ERROR", "reason": "no \\udc00 way"}',
                          "b": _pr(make_invoice("66" * 32, hrp="lnbc100n"))})
    out = tmp_path / "x.results.csv"
    rows = _rows(("a@pay.example", 10), ("b@pay.example", 10))
    runner.run(rows, _blink(c), out, fee_buffer=0, confirm=True, report=True)
    recs = load_results(out)
    assert recs["r1"].status == "failed" and "�" in recs["r1"].error
    assert recs["r2"].status == "paid"


def test_the_results_file_and_report_are_written_whatever_the_text(tmp_path):
    rec = ResultRecord(row=PayoutRow(address="a@b.c", amount_sats=1, row_id="r1"),
                       status="failed", error=SURROGATE)
    assert b"bad ? news" in results_bytes([rec])
    write_results(tmp_path / "x.results.csv", [rec])
    write_report(tmp_path / "x.report.html", [rec], input_name="x", live=True,
                 running=False)
    assert "bad" in (tmp_path / "x.report.html").read_text(encoding="utf-8")


def _odd_relay(relay, needle):
    """Every relay message carrying ``needle`` arrives with a lone surrogate."""
    real = relay.factory

    class _Queue(list):
        def append(self, msg):
            super().append([m.replace(needle, "x \ud800 y") if isinstance(m, str) else m
                            for m in msg])

    def factory(url):
        conn = real(url)
        conn.queue = _Queue(conn.queue)
        return conn
    relay.factory = factory


@pytest.mark.parametrize("flag,needle", [("refuse_subs", "auth-required: sign in first"),
                                         ("ok_false", "blocked: nope")])
def test_a_surrogate_in_a_relay_refusal_is_cleaned(flag, needle):
    clock, wallet, relay = world()
    _odd_relay(relay, needle)
    be = make_nwc(wallet, relay, clock)
    assert be.balance() is not None
    setattr(relay, flag, True)
    p = wallet.invoice(1000)
    res = be.pay_prepared(p, "bob@example.com", 1000)
    assert "\ud800" not in (res.error or "")
    (res.error or "").encode("utf-8")
    assert res.outcome is (Outcome.FAILURE if flag == "refuse_subs" else Outcome.UNKNOWN)


# --------------------------------------------------------------------------- #
# M1: a marked row with no hash follows the 30-day rule                       #
# --------------------------------------------------------------------------- #
def _marked_no_hash(tmp_path, attempted_at):
    row = PayoutRow(address="b@blink.sv", amount_sats=10, row_id="r1", line_no=1)
    out = tmp_path / "x.results.csv"
    write_results(out, [ResultRecord(row=row, status="failed", error=MARKED,
                                     attempted_at=attempted_at)])
    return row, out


def test_confirm_not_sent_sends_a_hashless_mark_through_the_limit():
    rec = ResultRecord(row=PayoutRow(address="b@blink.sv", amount_sats=10),
                       status="failed", error=MARKED, attempted_at=_iso(1))
    verdict, why = runner._confirm_not_sent(rec, 10, [], FakeBackend())
    assert verdict == "hold" and "no payment hash" in why
    assert "30 days" in why
    rec.attempted_at = _iso(31)
    assert runner._confirm_not_sent(rec, 10, [], FakeBackend()) == ("send", None)
    rec.attempted_at = ""
    verdict, why = runner._confirm_not_sent(rec, 10, [], FakeBackend())
    assert verdict == "hold" and "give up on it" in why
    rec.error = "no route"                                # a definite failure
    assert runner._confirm_not_sent(rec, 10, [], FakeBackend()) == ("send", None)


def test_a_hashless_marked_row_is_not_resent_on_resume_within_30_days(tmp_path):
    row, out = _marked_no_hash(tmp_path, _iso(2))
    be = FakeBackend()
    _, s = runner.run([row], be, out, fee_buffer=0, confirm=True, report=False)
    assert be.pay_calls == [] and s.unknown == 1
    rec = load_results(out)["r1"]
    assert rec.status == "unknown" and "Mark it" in rec.error
    assert not held.movable(rec.status, rec.error)


def test_a_hashless_marked_row_is_resent_once_30_days_have_passed(tmp_path):
    row, out = _marked_no_hash(tmp_path, _iso(31))
    be = FakeBackend()
    runner.run([row], be, out, fee_buffer=0, confirm=True, report=False)
    assert [c["address"] for c in be.pay_calls] == ["b@blink.sv"]
    assert load_results(out)["r1"].status == "paid"


def test_a_released_marked_row_whose_lookup_fails_can_be_moved(tmp_path):
    # Past the 30-day limit the mark has done its job: a dead address is an
    # ordinary skip, so Fix failed rows offers a way out.
    row, out = _marked_no_hash(tmp_path, _iso(31))
    be = FakeBackend(resolves={"b@blink.sv": ResolveResult(ok=False, detail="timeout")})
    runner.run([row], be, out, fee_buffer=0, confirm=True, report=False)
    rec = load_results(out)["r1"]
    assert rec.status == "skipped" and be.pay_calls == []
    assert held.movable(rec.status, rec.error)


def test_a_marked_row_within_30_days_is_held_before_its_lookup(tmp_path):
    row, out = _marked_no_hash(tmp_path, _iso(2))
    asked = []

    class Looks(FakeBackend):
        def resolve(self, address):
            asked.append(address)
            return ResolveResult(ok=False, detail="timeout")
    runner.run([row], Looks(), out, fee_buffer=0, confirm=True, report=False)
    rec = load_results(out)["r1"]
    assert rec.status == "unknown" and asked == []           # never skipped
    assert not held.movable(rec.status, rec.error)


@pytest.mark.parametrize("days_ago,paid", [(1, False), (31, True)])
def test_a_marked_row_with_a_backend_that_cant_look_up_waits_too(tmp_path, days_ago,
                                                                 paid):
    # FakeBackend has no ``status`` at all: a hashed marked row waits out the
    # 30-day limit, as for a wallet that can't be asked.
    assert not hasattr(FakeBackend, "status")
    row = PayoutRow(address="b@blink.sv", amount_sats=10, row_id="r1", line_no=1)
    out = tmp_path / "x.results.csv"
    write_results(out, [ResultRecord(row=row, status="failed", error=MARKED,
                                     payment_hash="ab" * 32, attempted_at=_iso(days_ago))])
    be = FakeBackend()
    runner.run([row], be, out, fee_buffer=0, confirm=True, report=False)
    rec = load_results(out)["r1"]
    assert bool(be.pay_calls) is paid
    if paid:
        assert rec.status == "paid"
    else:
        assert rec.status == "unknown" and "can't look payments up" in rec.error
        assert "30 days" in rec.error


def test_a_hashless_marked_row_is_never_movable():
    assert not held.movable("failed", MARKED)
    assert held.movable("failed", "no route")


def test_a_second_lightning_prefix_is_refused_not_sent(public_hosts):
    # What was read must be what is sent: "lightning:lightning:lnbc..." would
    # pass every check after one strip, yet reach the wallet with a prefix.
    inv = make_invoice("77" * 32, hrp="lnbc100n")
    c = _Payees(invoices={"x": _pr("lightning:LIGHTNING:" + inv)})
    prepared, why = _blink(c).prepare("x@pay.example", 10)
    assert prepared is None and why == UNREADABLE_INVOICE and c.posts == []


def test_a_run_stopped_by_a_send_error_says_so_not_you_stopped_it(tmp_path):
    rows = _rows(("a@blink.sv", 10), ("b@blink.sv", 11))
    _, s = runner.run(rows, _BreaksOnSend("a@blink.sv"), tmp_path / "x.results.csv",
                      fee_buffer=0, confirm=True, report=False)
    text = "\n".join(s.as_lines())
    assert s.send_error and "a send went wrong" in text and "you stopped" not in text
