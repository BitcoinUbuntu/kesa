"""The per-provider breaker: a recipient provider (the domain of the address)
that refuses N invoice requests in a row is not asked again this run; its
other rows are recorded ``failed`` (nothing sent, a resume retries them).
Plus: the plan's own address lookup is reused for the invoice request.

No network: a scripted two-step backend, and a real BlinkBackend over a fake
client for the end-to-end request count.
"""
from __future__ import annotations

import hashlib
import itertools

import pytest
from conftest import FakeBackend
from test_blink_invoice import FakeClient, FakeResp, make_backend

import kesa.backends.base as base
from kesa import runner as runner_mod
from kesa.csv_io import ResultRecord, load_results, read_payouts, write_results
from kesa.models import (Outcome, PayResult, PayoutRow, PreparedPayment, is_not_tried,
                         not_tried_note)
from kesa.report import refused_notes, render_report
from kesa.runner import PROVIDER_REFUSALS_IN_A_ROW, run

N = PROVIDER_REFUSALS_IN_A_ROW
_count = itertools.count()


class Provider(FakeBackend):
    """prepare / pay_prepared, scripted per recipient domain. ``refusing`` (a
    set of domains, changeable mid-run) makes prepare refuse for that domain;
    ``boom`` raises instead. Every invoice has its own hash."""

    name = "blink"

    def __init__(self, refusing=(), boom=(), pay_outcomes=None, **kw):
        super().__init__(**kw)
        self.refusing = set(refusing)
        self.boom = set(boom)
        self.pay_outcomes = dict(pay_outcomes or {})
        self.prepares = []
        self.pays = []

    def prepare(self, address, amount_sats, memo=""):
        self.prepares.append(address)
        domain = address.rpartition("@")[2].lower()
        if domain in self.boom:
            raise RuntimeError("boom")
        if domain in self.refusing:
            return None, "invoice fetch failed: invoice creation failed"
        h = hashlib.sha256(f"{address}{next(_count)}".encode()).hexdigest()
        return PreparedPayment(bolt11=f"lnbc-{address}", payment_hash=h,
                               expires_at=None), ""

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        self.pays.append(address)
        res = self.pay_outcomes.get(address.rpartition("@")[2].lower())
        if res is not None:
            return res
        return PayResult(outcome=Outcome.SUCCESS, tx_id=f"tx-{prepared.payment_hash[:12]}",
                         fee_sats=0, settled_at="2026-11-27T00:00:00Z")

    def pay(self, *a, **k):
        raise AssertionError("runner must call prepare + pay_prepared")


def _payout(tmp_path, addresses, name="in.csv"):
    p = tmp_path / name
    lines = ["address,amount_sats,memo,id"]
    lines += [f"{a},21,,r{i}" for i, a in enumerate(addresses, 1)]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return read_payouts(p)


def _mixed(n_blink=12):
    """blink.sv rows interleaved with walletofsatoshi.com rows."""
    out = []
    for i in range(n_blink):
        out.append(f"u{i}@blink.sv")
        out.append(f"w{i}@walletofsatoshi.com")
    return out


def _by_addr(path):
    return {r.row.address: r for r in load_results(path).values()}


# --------------------------------------------------------------------------- #
# Trip                                                                        #
# --------------------------------------------------------------------------- #
def test_trips_after_n_refusals_and_stops_asking(tmp_path):
    rows = _payout(tmp_path, _mixed(12))
    out = tmp_path / "res.csv"
    be = Provider(refusing={"blink.sv"})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)

    asked = [a for a in be.prepares if a.endswith("@blink.sv")]
    assert len(asked) == N                      # never asked again after N
    recs = _by_addr(out)
    blink = [recs[f"u{i}@blink.sv"] for i in range(12)]
    assert all(r.status == "failed" for r in blink)
    assert [r.error for r in blink[:N]] == ["invoice fetch failed: invoice creation failed"] * N
    for r in blink[N:]:
        assert r.error == not_tried_note("blink.sv", N)
        assert is_not_tried(r.status, r.error)
    # Other providers carry on as normal.
    assert all(recs[f"w{i}@walletofsatoshi.com"].status == "paid" for i in range(12))
    assert s.paid == 12 and s.failed == 12
    assert s.not_tried == {"blink.sv": 12 - N}
    assert any("not tried" in line for line in s.as_lines())


def test_note_says_nothing_was_sent_and_resume():
    note = not_tried_note("blink.sv", 3)
    assert note.startswith("Not tried: blink.sv refused 3 invoices in a row.")
    assert "Nothing sent" in note and "resume" in note


def test_an_error_on_kesas_side_never_counts(tmp_path):
    # An exception in prepare is not the provider refusing: never blamed on it.
    rows = _payout(tmp_path, [f"u{i}@blink.sv" for i in range(N + 3)])
    out = tmp_path / "res.csv"
    be = Provider(boom={"blink.sv"})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert len(be.prepares) == N + 3
    assert s.not_tried == {}


class Unreachable(Provider):
    """blink.sv can't be reached at all (the user's connection may be down)."""

    def __init__(self, unreachable=(), **kw):
        super().__init__(**kw)
        self.unreachable = set(unreachable)

    def prepare(self, address, amount_sats, memo=""):
        if address in self.unreachable or (not self.unreachable
                                           and address.endswith("@blink.sv")):
            self.prepares.append(address)
            return None, "invoice fetch failed: callback host not allowed / unreachable"
        return super().prepare(address, amount_sats, memo)


def test_an_unreachable_provider_never_counts(tmp_path):
    rows = _payout(tmp_path, [f"u{i}@blink.sv" for i in range(N + 3)])
    out = tmp_path / "res.csv"
    be = Unreachable()
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert len(be.prepares) == N + 3
    assert s.not_tried == {}


def test_an_unreachable_answer_neither_counts_nor_resets(tmp_path):
    addrs = ([f"u{i}@blink.sv" for i in range(N - 1)] + ["x@blink.sv"]
             + [f"v{i}@blink.sv" for i in range(3)])
    rows = _payout(tmp_path, addrs)
    out = tmp_path / "res.csv"
    be = Unreachable(unreachable={"x@blink.sv"}, refusing={"blink.sv"})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert len(be.prepares) == N + 1             # N-1, x, then one more trips it
    assert s.not_tried == {"blink.sv": 2}


def test_one_recipient_listed_many_times_never_trips_it(tmp_path):
    # Only distinct recipients count: one person's broken account must not
    # stop everyone else on the same provider.
    addrs = ["bad@blink.sv"] * (N + 2) + ["good@blink.sv"]
    rows = _payout(tmp_path, addrs)
    out = tmp_path / "res.csv"
    be = Flaky({"good@blink.sv"})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert len(be.prepares) == N + 3
    assert s.not_tried == {}
    assert _by_addr(out)["good@blink.sv"].status == "paid"


def test_address_domain():
    from kesa.models import address_domain
    assert address_domain("a@Blink.SV ") == "blink.sv"
    assert address_domain("no-at-sign") == ""
    assert address_domain("a@b@c.com") == "c.com"


def test_domain_is_case_insensitive(tmp_path):
    addrs = ["a@Blink.SV", "b@blink.sv", "c@BLINK.sv", "d@blink.sv", "e@Blink.sv",
             "f@blink.sv", "g@BLINK.SV"]
    rows = _payout(tmp_path, addrs)
    out = tmp_path / "res.csv"
    be = Provider(refusing={"blink.sv"})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert len(be.prepares) == N
    assert s.not_tried == {"blink.sv": len(addrs) - N}


def test_threshold_is_the_module_constant(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_mod, "PROVIDER_REFUSALS_IN_A_ROW", 2)
    rows = _payout(tmp_path, [f"u{i}@blink.sv" for i in range(6)])
    out = tmp_path / "res.csv"
    be = Provider(refusing={"blink.sv"})
    run(rows, be, out, fee_buffer=0, confirm=True)
    assert len(be.prepares) == 2
    assert _by_addr(out)["u5@blink.sv"].error == not_tried_note("blink.sv", 2)


# --------------------------------------------------------------------------- #
# Reset on success                                                            #
# --------------------------------------------------------------------------- #
class Flaky(Provider):
    """Refuses blink.sv except for the addresses in ``answers``."""

    def __init__(self, answers, **kw):
        super().__init__(refusing={"blink.sv"}, **kw)
        self.answers = set(answers)

    def prepare(self, address, amount_sats, memo=""):
        if address in self.answers:
            self.prepares.append(address)
            h = hashlib.sha256(f"{address}{next(_count)}".encode()).hexdigest()
            return PreparedPayment(bolt11="lnbc-x", payment_hash=h, expires_at=None), ""
        return super().prepare(address, amount_sats, memo)


def test_an_invoice_from_the_provider_resets_its_count(tmp_path):
    # N-1 refusals, one invoice, N-1 refusals, one invoice, N-1 refusals: never N in a row.
    addrs = [f"u{i}@blink.sv" for i in range(3 * (N - 1) + 2)]
    answers = {addrs[N - 1], addrs[2 * (N - 1) + 1]}
    rows = _payout(tmp_path, addrs)
    out = tmp_path / "res.csv"
    be = Flaky(answers)
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert len(be.prepares) == len(addrs)       # every row was asked
    assert s.not_tried == {}
    assert s.paid == 2
    assert not any(is_not_tried(r.status, r.error) for r in load_results(out).values())


def test_wallet_side_failures_never_trip_the_breaker(tmp_path):
    # The provider hands out invoices; the user's wallet fails to pay them
    # (a route): that is not the recipient's provider refusing.
    rows = _payout(tmp_path, [f"u{i}@blink.sv" for i in range(N + 4)])
    out = tmp_path / "res.csv"
    be = Provider(pay_outcomes={"blink.sv": PayResult(outcome=Outcome.FAILURE,
                                                      error="no route")})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert len(be.prepares) == N + 4 and len(be.pays) == N + 4
    assert s.not_tried == {}


def test_an_unknown_outcome_stays_held_whatever_the_breaker_does(tmp_path):
    # The first row gets an invoice and its payment's outcome is unknown: it
    # stays held. The provider then refuses and trips: only rows after it change.
    addrs = [f"u{i}@blink.sv" for i in range(N + 2)]
    rows = _payout(tmp_path, addrs)
    out = tmp_path / "res.csv"
    be = Flaky({addrs[0]}, pay_outcomes={
        "blink.sv": PayResult(outcome=Outcome.UNKNOWN, error="timeout")})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    recs = _by_addr(out)
    assert recs[addrs[0]].status == "unknown"          # held, untouched by the breaker
    assert [recs[a].status for a in addrs[1:]] == ["failed"] * (N + 1)
    assert s.not_tried == {"blink.sv": 1}


# --------------------------------------------------------------------------- #
# Per-domain isolation                                                        #
# --------------------------------------------------------------------------- #
def test_each_provider_trips_on_its_own_count(tmp_path):
    addrs = []
    for i in range(N + 2):
        addrs += [f"a{i}@blink.sv", f"b{i}@8333.mobi", f"c{i}@rurbit.com"]
    rows = _payout(tmp_path, addrs)
    out = tmp_path / "res.csv"
    be = Provider(refusing={"blink.sv", "8333.mobi"})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert sum(a.endswith("@blink.sv") for a in be.prepares) == N
    assert sum(a.endswith("@8333.mobi") for a in be.prepares) == N
    assert sum(a.endswith("@rurbit.com") for a in be.prepares) == N + 2
    assert s.not_tried == {"blink.sv": 2, "8333.mobi": 2}
    recs = _by_addr(out)
    assert all(recs[f"c{i}@rurbit.com"].status == "paid" for i in range(N + 2))


def test_refusals_spread_across_providers_do_not_add_up(tmp_path):
    # N-1 refusals from each of several providers: none trips.
    domains = ["blink.sv", "8333.mobi", "rurbit.com"]
    addrs = [f"u{i}@{d}" for i in range(N - 1) for d in domains]
    rows = _payout(tmp_path, addrs)
    out = tmp_path / "res.csv"
    be = Provider(refusing=set(domains))
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert len(be.prepares) == len(addrs)
    assert s.not_tried == {}


# --------------------------------------------------------------------------- #
# Resume retries the not-tried rows; nothing pre-send is ever held            #
# --------------------------------------------------------------------------- #
def test_resume_retries_the_not_tried_rows(tmp_path):
    addrs = _mixed(10)
    rows = _payout(tmp_path, addrs)
    out = tmp_path / "res.csv"
    run(rows, Provider(refusing={"blink.sv"}), out, fee_buffer=0, confirm=True)
    first = _by_addr(out)
    assert sum(is_not_tried(r.status, r.error) for r in first.values()) == 10 - N

    be2 = Provider()                              # blink.sv answers again
    _, s2 = run(rows, be2, out, fee_buffer=0, confirm=True)
    assert sorted(be2.pays) == sorted(f"u{i}@blink.sv" for i in range(10))  # only failed
    assert s2.paid == 10 and s2.already_paid == 10 and s2.not_tried == {}
    assert all(r.status == "paid" for r in load_results(out).values())


def test_nothing_before_a_send_is_ever_held(tmp_path):
    rows = _payout(tmp_path, _mixed(12))
    out = tmp_path / "res.csv"
    be = Provider(refusing={"blink.sv"})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert s.unknown == 0 and s.held == 0
    assert not any(a.endswith("@blink.sv") for a in be.pays)
    for r in load_results(out).values():
        assert r.status in ("paid", "failed")
        if r.status == "failed":
            assert not r.payment_hash and not r.invoice_expires_at and not r.tx_id


def _seed(out, rows, statuses):
    """Write a results file for ``rows`` with ``statuses`` (address -> (status, error, hash))."""
    recs = []
    for row in rows:
        rec = ResultRecord(row=row)
        st, err, h = statuses.get(row.address, ("", "", ""))
        rec.status, rec.error, rec.payment_hash = st, err, h
        rec.wallet = "blink:w" if h else ""
        recs.append(rec)
    write_results(out, recs)


def test_held_rows_of_a_tripped_provider_stay_exactly_as_they_were(tmp_path):
    addrs = [f"u{i}@blink.sv" for i in range(N + 3)]
    rows = _payout(tmp_path, addrs)
    out = tmp_path / "res.csv"
    held = {addrs[-1]: ("unknown", "timeout", ""), addrs[-2]: ("sending", "", "")}
    _seed(out, rows, held)
    before = {r.row.address: r.to_dict() for r in load_results(out).values()}
    be = Provider(refusing={"blink.sv"})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    after = {r.row.address: r.to_dict() for r in load_results(out).values()}
    for a in held:
        assert after[a] == before[a]                # never touched, never asked
        assert a not in be.prepares
    assert s.held == 2
    assert s.not_tried == {"blink.sv": 1}


def test_a_stopped_wallet_still_says_the_wallet(tmp_path):
    # A wallet that refused an earlier payment stops the run's sends first:
    # those rows name the wallet, not the recipients' provider.
    rows = _payout(tmp_path, [f"u{i}@blink.sv" for i in range(N + 2)])
    out = tmp_path / "res.csv"
    be = Provider(refusing={"blink.sv"})
    be.stopped_reason = "Budget used up."
    run(rows, be, out, fee_buffer=0, confirm=True)
    assert be.prepares == []
    assert all("wallet refused" in r.error for r in load_results(out).values())


# --------------------------------------------------------------------------- #
# Report and app                                                              #
# --------------------------------------------------------------------------- #
def _records(statuses):
    out = []
    for i, (addr, st, err) in enumerate(statuses, 1):
        rec = ResultRecord(row=PayoutRow(address=addr, amount_sats=21, row_id=f"r{i}",
                                         line_no=i + 1))
        rec.status, rec.error = st, err
        out.append(rec)
    return out


def test_report_says_the_recipients_provider_refused():
    note = not_tried_note("blink.sv", N)
    recs = _records([("a@blink.sv", "failed", "invoice fetch failed: x"),
                     ("b@blink.sv", "failed", note), ("c@blink.sv", "failed", note),
                     ("d@wos.com", "paid", ""), ("e@8333.mobi", "failed", note)])
    lines = refused_notes(recs)
    assert len(lines) == 2
    blink = next(line for line in lines if "blink.sv" in line)
    assert "2 payments to it were not tried" in blink
    assert "recipients’ provider, not Kesa or your wallet" in blink
    assert "resume later to retry them" in blink
    assert "A longer wait between payments (Settings) can help." in blink
    assert "1 payment to it was not tried" in next(line for line in lines if "8333" in line)
    html = render_report(recs, input_name="x", live=True, running=False)
    assert 'class="refused"' in html and "<b>blink.sv</b> kept refusing" in html


def test_report_has_no_notice_without_not_tried_rows():
    recs = _records([("a@blink.sv", "failed", "invoice fetch failed: x"),
                     ("b@blink.sv", "paid", ""),
                     # Paid after a resume: the old note no longer counts.
                     ("c@blink.sv", "paid", "")])
    assert refused_notes(recs) == []
    assert 'class="refused"' not in render_report(recs, input_name="x", live=True,
                                                  running=False)


def test_report_escapes_the_domain():
    recs = _records([("a@<i>x</i>.com", "failed", not_tried_note("<i>x</i>.com", N))])
    line = refused_notes(recs)[0]
    assert "<i>" not in line and "&lt;i&gt;" in line


def test_app_report_page_shows_the_notice(tmp_path):
    from kesa.serve import render_report_page
    rows = _payout(tmp_path, [f"u{i}@blink.sv" for i in range(N + 2)])
    out = tmp_path / "res.csv"
    run(rows, Provider(refusing={"blink.sv"}), out, fee_buffer=0, confirm=True)
    page = render_report_page(out, run_active=False)
    assert "<b>blink.sv</b> kept refusing, so 2 payments to it were not tried" in page
    assert "Not tried: blink.sv refused" in page            # the row's own note


# --------------------------------------------------------------------------- #
# End to end on the shared LNURL path: one lookup per address, N callbacks    #
# --------------------------------------------------------------------------- #
@pytest.fixture
def _public_hosts(monkeypatch):
    monkeypatch.setattr(base, "_host_is_public", lambda host: True)


class RefusingClient(FakeClient):
    """Its callback refuses (as Blink's did on 27 Nov 2026)."""

    def __init__(self):
        super().__init__(invoice_payload={"status": "ERROR",
                                          "reason": "invoice creation failed"})


def test_real_backend_asks_a_refusing_provider_n_times_then_stops(tmp_path, _public_hosts):
    client = RefusingClient()
    be = make_backend(client)
    be.balance = lambda: 10_000_000
    rows = _payout(tmp_path, [f"u{i}@blink.sv" for i in range(20)])
    out = tmp_path / "res.csv"
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    lookups = [g for g in client.gets if ".well-known/lnurlp" in g["url"]]
    callbacks = [g for g in client.gets if ".well-known/lnurlp" not in g["url"]]
    # Each address is looked up just before its own invoice, so the rows not
    # tried are never looked up at all. Each of the N refused rows: its lookup,
    # reused for the invoice, then one fresh lookup and a second ask (a
    # short-lived callback token).
    assert len(lookups) == 2 * N
    assert len(callbacks) == 2 * N
    assert client.posts == []            # nothing ever sent
    assert s.not_tried == {"blink.sv": 20 - N}
    errs = [r.error for r in load_results(out).values()]
    assert errs[:N] == ["invoice fetch failed: invoice creation failed"] * N


# --------------------------------------------------------------------------- #
# Lookup reuse                                                                #
# --------------------------------------------------------------------------- #
def test_invoice_request_reuses_a_recent_lookup(_public_hosts):
    client = FakeClient()
    be = make_backend(client)
    assert be.resolve("a@x.com").ok
    pr, why = be.resolve_to_bolt11("a@x.com", 5)
    assert pr and not why
    assert sum(".well-known/lnurlp" in g["url"] for g in client.gets) == 1


def test_a_lookup_is_reused_only_for_the_exact_address(_public_hosts):
    # A server may treat "Alice@" and "alice@" as two payees: never share.
    client = FakeClient()
    be = make_backend(client)
    be.resolve("Alice@x.com")
    be.resolve_to_bolt11("alice@x.com", 5)
    urls = [g["url"] for g in client.gets if ".well-known/lnurlp" in g["url"]]
    assert urls == ["https://x.com/.well-known/lnurlp/Alice",
                    "https://x.com/.well-known/lnurlp/alice"]


def test_an_old_lookup_is_not_reused(_public_hosts, monkeypatch):
    client = FakeClient()
    be = make_backend(client)
    t = [1000.0]
    monkeypatch.setattr(base.time, "monotonic", lambda: t[0])
    be.resolve("a@x.com")
    t[0] += base.RESOLVE_REUSE_SECONDS + 1
    pr, _ = be.resolve_to_bolt11("a@x.com", 5)
    assert pr
    assert sum(".well-known/lnurlp" in g["url"] for g in client.gets) == 2


def test_a_failed_lookup_is_never_reused(_public_hosts):
    class Flip(FakeClient):
        def __init__(self):
            super().__init__()
            self.n = 0

        def request(self, method, url, **kwargs):
            if ".well-known/lnurlp" in url:
                self.n += 1
                if self.n == 1:
                    self.gets.append({"url": url})
                    return FakeResp(404, {})
            return super().request(method, url, **kwargs)

    client = Flip()
    be = make_backend(client)
    assert not be.resolve("a@x.com").ok
    pr, _ = be.resolve_to_bolt11("a@x.com", 5)
    assert pr                                    # looked up again, fresh
    assert client.n == 2


def test_a_reused_lookup_keeps_every_invoice_check(_public_hosts, monkeypatch):
    # The invoice's amount is still checked on every fetch.
    client = FakeClient(invoice="lnbc100n1dummypayload")      # 10 sats, not 5
    be = make_backend(client)
    be.resolve("a@x.com")
    pr, why = be.resolve_to_bolt11("a@x.com", 5)
    assert pr is None and "not the requested 5" in why
    # ... and the callback host is still checked for being public, each hop.
    be2 = make_backend(FakeClient())
    be2.resolve("a@x.com")
    monkeypatch.setattr(base, "_host_is_public", lambda host: False)
    pr, why = be2.resolve_to_bolt11("a@x.com", 5)
    assert pr is None and "not allowed" in why


# --------------------------------------------------------------------------- #
# Rows the breaker must leave alone; what counts                              #
# --------------------------------------------------------------------------- #
def test_settled_rows_of_a_tripped_provider_keep_their_records(tmp_path):
    addrs = [f"u{i}@blink.sv" for i in range(N + 4)]
    rows = _payout(tmp_path, addrs)
    out = tmp_path / "res.csv"
    seeded = {addrs[-1]: ("paid", "", ""), addrs[-2]: ("moved", "moved to x", ""),
              addrs[-3]: ("given-up", "given up", "")}
    _seed(out, rows, seeded)
    before = {r.row.address: r.to_dict() for r in load_results(out).values()}
    be = Provider(refusing={"blink.sv"})
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    after = {r.row.address: r.to_dict() for r in load_results(out).values()}
    for a in seeded:
        assert after[a] == before[a] and a not in be.prepares
    assert s.not_tried == {"blink.sv": 1}


MARKED = "marked not sent after wallet check 2026-11-26 10:05 UTC (was sending)"


def test_a_marked_row_is_checked_with_the_wallet_before_the_breaker(tmp_path):
    from kesa import held as held_mod
    from kesa.backends import wallet_ref
    from kesa.models import WalletStatus
    assert held_mod.user_marked_not_sent(MARKED)
    addrs = [f"u{i}@blink.sv" for i in range(N)] + ["marked@blink.sv"]
    rows = _payout(tmp_path, addrs)
    out = tmp_path / "res.csv"
    h = "ab" * 32

    class Pending(Provider):
        asked = None

        def status(self, payment_hash, amount_sats=None):
            self.asked = payment_hash
            return WalletStatus(outcome=Outcome.UNKNOWN, detail="Still pending",
                                knows_payment=True)

    be = Pending(refusing={"blink.sv"})
    _seed(out, rows, {"marked@blink.sv": ("failed", MARKED, h)})
    recs = load_results(out)
    for r in recs.values():
        if r.payment_hash:
            r.wallet = wallet_ref(be)
    write_results(out, list(recs.values()))
    run(rows, be, out, fee_buffer=0, confirm=True)
    rec = _by_addr(out)["marked@blink.sv"]
    assert be.asked == h                       # the wallet was asked first
    assert rec.status == "unknown"             # held, never "not tried"
    assert rec.payment_hash == h
    assert "marked@blink.sv" not in be.prepares


def test_shared_invoices_count_as_refusals(tmp_path):
    class Same(Provider):
        def prepare(self, address, amount_sats, memo=""):
            self.prepares.append(address)
            return PreparedPayment(bolt11="lnbc-x", payment_hash="cd" * 32,
                                   expires_at=None), ""

    addrs = [f"u{i}@blink.sv" for i in range(N + 3)]
    rows = _payout(tmp_path, addrs)
    out = tmp_path / "res.csv"
    be = Same()
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    # The first is paid; every later one is the same invoice (refused, nothing
    # sent) and never resets the count.
    assert be.pays == [addrs[0]]
    assert len(be.prepares) == N + 1
    assert s.not_tried == {"blink.sv": 2}


def test_not_tried_rows_can_be_moved_to_a_new_payout():
    from kesa import held as held_mod
    assert held_mod.movable("failed", not_tried_note("blink.sv", N))


def test_a_failed_lookup_forgets_an_earlier_success(_public_hosts):
    class Flop(FakeClient):
        def __init__(self):
            super().__init__()
            self.n = 0

        def request(self, method, url, **kwargs):
            if ".well-known/lnurlp" in url:
                self.n += 1
                if self.n == 2:
                    self.gets.append({"url": url})
                    return FakeResp(404, {})
            return super().request(method, url, **kwargs)

    client = Flop()
    be = make_backend(client)
    assert be.resolve("a@x.com").ok
    assert not be.resolve("a@x.com").ok
    be.resolve_to_bolt11("a@x.com", 5)
    assert client.n == 3                          # asked again, not the old success



# --------------------------------------------------------------------------- #
# A reused callback that fails: one fresh lookup, then ask again              #
# --------------------------------------------------------------------------- #
class TokenClient(FakeClient):
    """Each lookup hands out a callback with a new one-time token; a callback
    whose token was already used (or is not the latest) is refused."""

    def __init__(self):
        super().__init__()
        self.n = 0
        self.used = set()

    def request(self, method, url, **kwargs):
        if ".well-known/lnurlp" in url:
            self.n += 1
            self.metadata = dict(self.metadata,
                                 callback=f"https://lnurl.example.com/cb/{self.n}")
            return super().request(method, url, **kwargs)
        self.gets.append({"url": url, "params": kwargs.get("params")})
        token = url.split("?", 1)[0].rsplit("/", 1)[1]
        if token in self.used or token != str(self.n):
            return FakeResp(200, {"status": "ERROR", "reason": "expired"})
        self.used.add(token)
        return FakeResp(200, {"pr": "lnbc50n1dummypayload"})


def test_a_failed_reused_callback_gets_one_fresh_lookup(_public_hosts):
    client = TokenClient()
    be = make_backend(client)
    be.resolve("a@x.com")
    assert be.resolve_to_bolt11("a@x.com", 5)[0]          # token 1, reused: fine
    pr, why = be.resolve_to_bolt11("a@x.com", 5)          # token 1 again: expired
    assert pr and not why                                  # fresh lookup -> token 2
    assert client.n == 2


def test_a_fresh_lookup_is_never_retried(_public_hosts):
    client = RefusingClient()
    be = make_backend(client)
    pr, why = be.resolve_to_bolt11("a@x.com", 5)          # nothing cached
    assert pr is None and why == "invoice fetch failed: invoice creation failed"
    assert len(client.gets) == 2                           # one lookup, one callback


def test_a_wrong_amount_from_a_reused_callback_is_refused_not_retried(_public_hosts):
    client = FakeClient(invoice="lnbc100n1dummypayload")  # 10 sats, not 5
    be = make_backend(client)
    be.resolve("a@x.com")
    pr, why = be.resolve_to_bolt11("a@x.com", 5)
    assert pr is None and "not the requested 5" in why
    assert sum(".well-known/lnurlp" in g["url"] for g in client.gets) == 1


# --------------------------------------------------------------------------- #
# The lookup phase shows progress                                             #
# --------------------------------------------------------------------------- #
def test_the_plan_counts_its_lookups_up():
    from kesa.planner import build_plan
    rows = [PayoutRow(address=f"u{i}@x.com", amount_sats=21, line_no=i + 2)
            for i in range(4)]
    seen = []
    build_plan(rows, FakeBackend(), resolve=True,
               progress=lambda d, n: seen.append((d, n)))
    assert seen == [(1, 4), (2, 4), (3, 4), (4, 4)]
    seen.clear()
    build_plan(rows, FakeBackend(), resolve=False,
               progress=lambda d, n: seen.append((d, n)))
    assert seen == []


def test_a_live_run_shows_each_rows_lookup_on_that_row(tmp_path):
    rows = _payout(tmp_path, [f"u{i}@x.com" for i in range(3)])
    told = []
    run(rows, Provider(), tmp_path / "res.csv", fee_buffer=0, confirm=True,
        working=lambda i, text: told.append((i, text)))
    assert [i for i, t in told if t == "Looking up…"] == [0, 1, 2]
    assert not any("Looking up addresses" in t for _, t in told)


def test_the_starting_page_shows_the_payout_and_the_step(tmp_path):
    from kesa.serve import render_starting_page
    rows = _payout(tmp_path, [f"u{i}@blink.sv" for i in range(3)])
    page = render_starting_page(rows, tmp_path / "res.csv",
                                working=(None, "Reading your wallet balance…"))
    assert "Reading your wallet balance…" in page
    assert page.count(">Pending<") == 3
    assert "STARTING" in page and ">LIVE<" not in page
    assert "nothing sent yet" in page
    assert 'http-equiv="refresh"' in page


def test_the_app_report_during_a_rows_lookup(tmp_path):
    """Over the app's own server: a run looks each address up just before its
    payment, so while row 2 is looked up the report is LIVE, row 1 is paid and
    row 2 shows its lookup; then every row is paid."""
    import threading
    import urllib.request
    from kesa import serve

    gate = threading.Event()
    halfway = threading.Event()

    class SlowLookups(FakeBackend):
        def resolve(self, address):
            if address.startswith("b@"):
                halfway.set()
                assert gate.wait(10), "never released"
            return super().resolve(address)

    mgr = serve.RunManager()
    httpd = serve.build_server(None, port=0, config_path=tmp_path / "kesa.toml",
                               key_file=tmp_path / "kesa.key.enc", run_manager=mgr)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()

    def get():
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/report", timeout=60) as r:
            return r.read().decode("utf-8")

    rows = _payout(tmp_path, ["a@blink.sv", "b@blink.sv", "c@blink.sv"])
    out = tmp_path / "res.csv"
    try:
        assert mgr.start(rows, SlowLookups(), out, fee_buffer=0, input_name="x")
        assert halfway.wait(10)
        page = get()
        assert out.exists() and "STARTING" not in page and ">LIVE<" in page
        assert "Looking up…" in page
        assert page.count("<span class=\"dot\"></span>Paid") == 1
        assert page.count(">Pending<") == 1                  # row 3 not reached
        gate.set()
        mgr._thread.join(10)
        page = get()
        assert mgr.state == "done" and "STARTING" not in page
        assert page.count("<span class=\"dot\"></span>Paid") == 3
    finally:
        gate.set()
        if mgr._thread is not None:
            mgr._thread.join(10)
        httpd.shutdown()
        httpd.server_close()
        th.join(timeout=5)
