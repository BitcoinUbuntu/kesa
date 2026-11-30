"""A live run looks each Lightning address up (LUD-16) just before that row's
payment, not every address in one burst before the first payment.

Why: a long run (a wait between payments, overnight) outlived the lookups'
5-minute reuse, so every row was looked up twice; and a burst of lookups
(198 to one provider in a minute) is hard on payees' servers.

What stays: the dry run (and Review's Check addresses) still looks every
address up; a failed lookup or an amount outside the address's limits skips
that row with the same reason as before, nothing sent, and the run carries on;
a resume retries it. The balance check counts every payable row. A stopped
run (Stop, the wallet refusing, a provider that kept refusing) asks no payee's
server anything, lookups included.

No network: scripted backends, and a real BlinkBackend over a fake client.
"""
from __future__ import annotations

import re
import threading

import pytest
from conftest import FakeBackend
from test_check_reuse import Payees, _backend
from test_provider_breaker import Provider, _payout

import kesa.backends.base as base
import kesa.cli as cli
import kesa.runner as runner_mod
from kesa.csv_io import load_results
from kesa.models import Outcome, PayResult, ResolveResult, is_not_tried
from kesa.planner import build_plan, format_plan
from kesa.report import report_path_for
from kesa.runner import PREFLIGHT_LOW_BALANCE, PreflightError, run

N = runner_mod.PROVIDER_REFUSALS_IN_A_ROW
BAD = ResolveResult(ok=False, detail="http 404")


@pytest.fixture(autouse=True)
def _public_hosts(monkeypatch):
    """The fake payees' hosts count as public: no DNS lookup, no network."""
    monkeypatch.setattr(base, "_host_is_public", lambda host: True)


class Logged(Provider):
    """Provider that logs every lookup, invoice request and payment in order."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.log = []

    def resolve(self, address):
        self.log.append(("resolve", address))
        return super().resolve(address)

    def prepare(self, address, amount_sats, memo=""):
        self.log.append(("prepare", address))
        return super().prepare(address, amount_sats, memo)

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        self.log.append(("pay", address))
        return super().pay_prepared(prepared, address, amount_sats, known_tx_ids)

    def looked(self):
        return [a for what, a in self.log if what == "resolve"]


def _statuses(out):
    return [(r.row.address, r.status) for r in load_results(out).values()]


# --------------------------------------------------------------------------- #
# Each lookup just before its own invoice                                     #
# --------------------------------------------------------------------------- #
def test_each_address_is_looked_up_just_before_its_invoice(tmp_path):
    rows = _payout(tmp_path, ["a@x.com", "b@y.com", "c@z.com"])
    be = Logged()
    _, s = run(rows, be, tmp_path / "res.csv", fee_buffer=0, confirm=True)
    assert be.log == [("resolve", "a@x.com"), ("prepare", "a@x.com"), ("pay", "a@x.com"),
                      ("resolve", "b@y.com"), ("prepare", "b@y.com"), ("pay", "b@y.com"),
                      ("resolve", "c@z.com"), ("prepare", "c@z.com"), ("pay", "c@z.com")]
    assert s.paid == 3


def test_the_wait_comes_before_the_lookup(tmp_path, monkeypatch):
    rows = _payout(tmp_path, ["a@x.com", "b@y.com"])
    be = Logged()
    monkeypatch.setattr(runner_mod, "_sleep", lambda s, _stop: be.log.append(("wait", s)))
    run(rows, be, tmp_path / "res.csv", fee_buffer=0, confirm=True, wait_seconds=60)
    assert be.log[3:] == [("wait", 60), ("resolve", "b@y.com"), ("prepare", "b@y.com"),
                          ("pay", "b@y.com")]


def test_a_long_run_looks_each_address_up_once(tmp_path, monkeypatch):
    # The case that asked for this: a wait longer than the 5-minute reuse.
    # Before, the plan's lookups had gone stale by each invoice, so every row
    # was looked up twice. Now: once per row, and its invoice reuses it.
    t = [1000.0]
    monkeypatch.setattr(base.time, "monotonic", lambda: t[0])

    def wait(seconds, _stop):
        t[0] += seconds
    monkeypatch.setattr(runner_mod, "_sleep", wait)
    client = Payees()
    be = _backend(client)
    rows = _payout(tmp_path, ["a@x.com", "b@y.com", "c@z.com"])
    out = tmp_path / "res.csv"
    _, s = run(rows, be, out, fee_buffer=0, confirm=True,
               wait_seconds=int(base.RESOLVE_REUSE_SECONDS) + 100)
    assert s.paid == 3
    assert client.lookups() == ["a@x.com", "b@y.com", "c@z.com"]
    assert len(client.callbacks()) == 3


def test_a_live_run_makes_no_lookup_before_the_balance_check(tmp_path):
    # The balance check counts every payable row (it can't know which will be
    # skipped), and no payee's server is asked anything before it passes.
    rows = _payout(tmp_path, ["a@x.com", "bad@y.com", "c@z.com"])   # 21 sats each
    be = Logged(resolves={"bad@y.com": BAD}, balance_sats=42)
    out = tmp_path / "res.csv"
    with pytest.raises(PreflightError) as err:
        run(rows, be, out, fee_buffer=0, confirm=True)
    assert err.value.kind == PREFLIGHT_LOW_BALANCE and err.value.need == 63
    assert str(err.value) == ("Not enough in your wallet: need 63 sats (63 + 0 fee buffer), "
                              "you have 42. Nothing was sent. Top up and run it again.")
    assert be.log == [] and not out.exists()


def test_the_fee_buffer_covers_every_payable_row(tmp_path):
    # The buffer is worked out from the plan the run sends: every payable row.
    from kesa.fees import FeeBuffer
    rows = _payout(tmp_path, ["a@x.com", "bad@y.com"])
    be = Logged(resolves={"bad@y.com": BAD}, balance_sats=10**6)
    lines = []
    run(rows, be, tmp_path / "res.csv", fee_buffer=FeeBuffer(per_payment=10, percent=0),
        confirm=True, progress=lines.append)
    assert "Fee buffer      : 20 sats held back" in "\n".join(lines)


# --------------------------------------------------------------------------- #
# A failed lookup: that row is skipped, the run carries on                    #
# --------------------------------------------------------------------------- #
def test_a_failed_lookup_skips_that_row_and_the_run_carries_on(tmp_path):
    rows = _payout(tmp_path, ["a@x.com", "bad@y.com", "c@z.com"])
    be = Logged(resolves={"bad@y.com": BAD})
    out = tmp_path / "res.csv"
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert ("prepare", "bad@y.com") not in be.log and ("pay", "bad@y.com") not in be.log
    assert _statuses(out) == [("a@x.com", "paid"), ("bad@y.com", "skipped"),
                              ("c@z.com", "paid")]
    rec = load_results(out)["r2"]
    assert rec.error == "unresolvable address: http 404"
    assert rec.payment_hash == "" and rec.attempted_at == ""     # never marked
    assert s.paid == 2 and s.skipped == 1 and s.failed == 0 and s.unknown == 0
    assert any(line.startswith("  skipped       : 1") for line in s.as_lines())
    html = report_path_for(out).read_text(encoding="utf-8")
    assert "1 SKIPPED" in html


def test_live_skips_give_the_dry_runs_reasons(tmp_path):
    resolves = {
        "low@x.com": ResolveResult(ok=True, detail="ok", min_sats=100, max_sats=10**6),
        "high@x.com": ResolveResult(ok=True, detail="ok", min_sats=1, max_sats=10),
        "gone@x.com": ResolveResult(ok=False, detail="no such user"),
    }
    rows = _payout(tmp_path, list(resolves) + ["ok@x.com"])
    dry = build_plan(rows, FakeBackend(resolves=resolves), resolve=True)
    want = {it.row.address: it.reason for it in dry.invalid}
    assert want == {"low@x.com": "amount 21 below min 100 sats",
                    "high@x.com": "amount 21 above max 10 sats",
                    "gone@x.com": "unresolvable address: no such user"}
    out = tmp_path / "res.csv"
    _, s = run(rows, Logged(resolves=resolves), out, fee_buffer=0, confirm=True)
    got = {r.row.address: r.error for r in load_results(out).values()
           if r.status == "skipped"}
    assert got == want and s.paid == 1


def test_a_lookup_that_raises_skips_the_row(tmp_path):
    class Odd(Logged):
        def resolve(self, address):
            if address.startswith("odd"):
                raise ValueError("a strange answer")
            return super().resolve(address)
    rows = _payout(tmp_path, ["odd@x.com", "b@y.com"])
    out = tmp_path / "res.csv"
    _, s = run(rows, Odd(), out, fee_buffer=0, confirm=True)
    assert load_results(out)["r1"].error == "unresolvable address: address check failed"
    assert s.skipped == 1 and s.paid == 1


def test_a_resume_retries_a_skipped_row(tmp_path):
    rows = _payout(tmp_path, ["a@x.com", "bad@y.com"])
    out = tmp_path / "res.csv"
    run(rows, Logged(resolves={"bad@y.com": BAD}), out, fee_buffer=0, confirm=True)
    be = Logged()                                    # the address works again
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert be.looked() == ["bad@y.com"]              # the paid row isn't looked up
    assert _statuses(out) == [("a@x.com", "paid"), ("bad@y.com", "paid")]
    assert s.paid == 1 and s.already_paid == 1


# --------------------------------------------------------------------------- #
# Lookups and the provider breaker / a stopped run                            #
# --------------------------------------------------------------------------- #
def test_failed_lookups_never_trip_the_provider_breaker(tmp_path):
    # Bad addresses at a big provider (typos, closed accounts) are about those
    # addresses: they must never stop the provider's other payees.
    bad = [f"gone{i}@blink.sv" for i in range(N + 2)]
    rows = _payout(tmp_path, bad + ["a@blink.sv", "b@blink.sv"])
    be = Logged(resolves={a: BAD for a in bad})
    _, s = run(rows, be, tmp_path / "res.csv", fee_buffer=0, confirm=True)
    assert s.skipped == N + 2 and s.paid == 2 and s.not_tried == {}


def test_a_failed_lookup_neither_counts_nor_resets_the_refusals(tmp_path):
    # Invoices refused in a row: u0, u1, (u2's lookup fails: skipped), u3 -> the
    # third refusal; u4 is not tried, and not looked up either.
    rows = _payout(tmp_path, [f"u{i}@blink.sv" for i in range(5)])
    be = Logged(refusing={"blink.sv"}, resolves={"u2@blink.sv": BAD})
    out = tmp_path / "res.csv"
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert be.prepares == ["u0@blink.sv", "u1@blink.sv", "u3@blink.sv"]
    assert be.looked() == ["u0@blink.sv", "u1@blink.sv", "u2@blink.sv", "u3@blink.sv"]
    recs = list(load_results(out).values())
    assert recs[2].status == "skipped"
    assert is_not_tried(recs[4].status, recs[4].error)
    assert s.not_tried == {"blink.sv": 1}


def test_a_provider_that_kept_refusing_is_not_looked_up_again(tmp_path):
    rows = _payout(tmp_path, [f"u{i}@blink.sv" for i in range(6)] + ["w@other.com"])
    be = Logged(refusing={"blink.sv"})
    _, s = run(rows, be, tmp_path / "res.csv", fee_buffer=0, confirm=True)
    assert be.looked() == [f"u{i}@blink.sv" for i in range(N)] + ["w@other.com"]
    assert s.not_tried == {"blink.sv": 6 - N} and s.paid == 1


def test_after_the_wallet_refuses_no_payee_is_looked_up(tmp_path):
    class Refuses(Logged):
        stopped_reason = ""

        def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
            res = super().pay_prepared(prepared, address, amount_sats, known_tx_ids)
            if address == "b@y.com":
                self.stopped_reason = "Your wallet's balance is too low."
                return PayResult(outcome=Outcome.FAILURE, error=self.stopped_reason)
            return res
    rows = _payout(tmp_path, ["a@x.com", "b@y.com", "c@z.com", "bad@q.com"])
    be = Refuses(resolves={"bad@q.com": BAD})
    out = tmp_path / "res.csv"
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert be.looked() == ["a@x.com", "b@y.com"]
    recs = list(load_results(out).values())
    assert [r.status for r in recs] == ["paid", "failed", "failed", "failed"]
    assert all(r.error.startswith("Not sent: the wallet refused") for r in recs[2:])


def test_a_stop_before_a_rows_lookup_looks_nothing_up(tmp_path):
    stop = threading.Event()

    class StopAfterFirst(Logged):
        def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
            stop.set()
            return super().pay_prepared(prepared, address, amount_sats, known_tx_ids)
    rows = _payout(tmp_path, ["a@x.com", "b@y.com", "c@z.com"])
    be = StopAfterFirst()
    _, s = run(rows, be, tmp_path / "res.csv", fee_buffer=0, confirm=True, stop=stop)
    assert be.looked() == ["a@x.com"] and s.stopped_unsent == 2


# --------------------------------------------------------------------------- #
# Review's Check addresses: reused by the row's lookup while fresh            #
# --------------------------------------------------------------------------- #
def _seeded(at):
    return {a: (at, ResolveResult(ok=True, detail="ok", min_sats=1, max_sats=10**8,
                                  callback=f"https://{a.split('@')[1]}/cb/{a.split('@')[0]}"))
            for a in ("a@x.com", "b@y.com")}


def test_a_fresh_check_lookup_is_used_and_a_stale_one_looked_up_once(tmp_path, monkeypatch):
    # The check was made 200 s before the send; the wait pushes row 2 past
    # 300 s from it, so row 2 is looked up afresh - once - and its invoice
    # reuses that.
    t = [1000.0]
    monkeypatch.setattr(base.time, "monotonic", lambda: t[0])

    def wait(seconds, _stop):
        t[0] += seconds
    monkeypatch.setattr(runner_mod, "_sleep", wait)
    client = Payees()
    be = _backend(client)
    rows = _payout(tmp_path, ["a@x.com", "b@y.com"])
    out = tmp_path / "res.csv"
    _, s = run(rows, be, out, fee_buffer=0, confirm=True, lookups=_seeded(t[0] - 200),
               wait_seconds=200)
    assert s.paid == 2
    assert client.lookups() == ["b@y.com"]
    assert len(client.callbacks()) == 2


def test_a_seeded_lookup_never_skips_a_row_on_its_own(tmp_path, monkeypatch):
    # Only a success is ever seeded or reused: an address the check found fine
    # whose amount is out of its limits is still skipped by that lookup.
    client = Payees()
    be = _backend(client)
    rows = _payout(tmp_path, ["a@x.com"])
    lk = {"a@x.com": (base.time.monotonic(),
                      ResolveResult(ok=True, detail="ok", min_sats=100, max_sats=10**8,
                                    callback="https://x.com/cb/a"))}
    out = tmp_path / "res.csv"
    _, s = run(rows, be, out, fee_buffer=0, confirm=True, lookups=lk)
    assert client.lookups() == [] and client.callbacks() == []
    assert load_results(out)["r1"].error == "amount 21 below min 100 sats"
    assert s.skipped == 1


# --------------------------------------------------------------------------- #
# The dry run still looks everything up                                       #
# --------------------------------------------------------------------------- #
def test_the_dry_run_looks_every_address_up(tmp_path):
    rows = _payout(tmp_path, ["a@x.com", "bad@y.com", "c@z.com"])
    be = Logged(resolves={"bad@y.com": BAD})
    plan, summary = run(rows, be, tmp_path / "res.csv", fee_buffer=0, confirm=False)
    assert summary is None
    assert be.looked() == ["a@x.com", "bad@y.com", "c@z.com"]
    assert [it.row.address for it in plan.invalid] == ["bad@y.com"]
    assert [it.row.address for it in plan.lookup_failed] == ["bad@y.com"]
    assert be.prepares == []


def test_a_live_plan_does_not_look_up_but_keeps_exclusions(tmp_path):
    rows = _payout(tmp_path, ["a@x.com", "b@y.com"])
    be = Logged()
    out = tmp_path / "res.csv"
    _, s = run(rows, be, out, fee_buffer=0, confirm=True,
               exclude={"r2": "unresolvable address: http 404"})
    assert be.looked() == ["a@x.com"]                   # the excluded row: never
    assert load_results(out)["r2"].error == "unresolvable address: http 404"
    assert s.skipped == 1 and s.paid == 1


def test_format_plan_says_what_a_live_run_will_need(tmp_path):
    rows = _payout(tmp_path, ["a@x.com", "bad@y.com"])
    plan = build_plan(rows, FakeBackend(resolves={"bad@y.com": BAD}), resolve=True)
    text = format_plan(plan, live=False, fee_buffer=10, live_needed=62)
    assert "Needed (incl. buffer): 31 sats" in text
    assert ("A live run looks up again the 1 row(s) whose lookup failed, so it needs "
            "62 sats") in text
    # Not when nothing more is needed, and never in a live run's plan.
    assert "A live run" not in format_plan(plan, live=False, fee_buffer=10, live_needed=31)
    assert "A live run" not in format_plan(plan, live=True, fee_buffer=10, live_needed=62)
    assert "A live run" not in format_plan(plan, live=False, fee_buffer=10)


def test_cli_dry_run_shows_what_the_live_run_needs(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("BLINK_API_KEY", raising=False)
    monkeypatch.delenv("BLINK_WALLET_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "build_backend",
                        lambda _cfg: FakeBackend(resolves={"bad@y.com": BAD}))
    csv = tmp_path / "in.csv"
    csv.write_text("address,amount_sats,memo,id\na@x.com,1000,,r1\nbad@y.com,2000,,r2\n",
                   encoding="utf-8")
    assert cli.main(["pay", str(csv)]) == 0
    out = capsys.readouterr().out
    from kesa.config import load_config
    fee = load_config(None).fee_policy
    needed = int(re.search(r"Needed \(incl\. buffer\): ([\d,]+)", out)[1].replace(",", ""))
    live = int(re.search(r"so it needs ([\d,]+) sats", out)[1].replace(",", ""))
    assert needed == 1000 + fee.compute(1, 1000)
    assert live == 3000 + fee.compute(2, 3000)       # what the live precheck asks


# --------------------------------------------------------------------------- #
# After the review: rate limits at the lookup, repeats, waits, --no-resolve   #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("detail", ["http 429", "http 503", "http 500"])
def test_a_provider_refusing_lookups_trips_the_breaker(tmp_path, detail):
    # A provider that starts rate-limiting mid-run answers the lookup, not the
    # invoice: it must still not be asked for every row.
    rows = _payout(tmp_path, [f"u{i}@blink.sv" for i in range(8)] + ["w@other.com"])
    limited = ResolveResult(ok=False, detail=detail)
    be = Logged(resolves={f"u{i}@blink.sv": limited for i in range(1, 8)})
    out = tmp_path / "res.csv"
    _, s = run(rows, be, out, fee_buffer=0, confirm=True)
    assert be.looked() == [f"u{i}@blink.sv" for i in range(N + 1)] + ["w@other.com"]
    assert s.paid == 2 and s.skipped == N and s.not_tried == {"blink.sv": 8 - 1 - N}
    recs = list(load_results(out).values())
    assert [r.error for r in recs[1:N + 1]] == [f"unresolvable address: {detail}"] * N


def test_unreachable_lookups_never_trip_the_breaker(tmp_path):
    # The user's own connection may be down: a provider that wasn't reached
    # is never blamed.
    down = ResolveResult(ok=False, detail="host not allowed / unreachable")
    rows = _payout(tmp_path, [f"u{i}@blink.sv" for i in range(N + 2)] + ["ok@blink.sv"])
    be = Logged(resolves={f"u{i}@blink.sv": down for i in range(N + 2)})
    _, s = run(rows, be, tmp_path / "res.csv", fee_buffer=0, confirm=True)
    assert s.not_tried == {} and s.paid == 1 and s.skipped == N + 2


def test_a_lookup_refusal_and_an_invoice_refusal_count_together(tmp_path):
    # u0's lookup is rate-limited, u1 and u2's invoices refused: three in a row.
    rows = _payout(tmp_path, [f"u{i}@blink.sv" for i in range(5)])
    be = Logged(refusing={"blink.sv"},
                resolves={"u0@blink.sv": ResolveResult(ok=False, detail="http 429")})
    _, s = run(rows, be, tmp_path / "res.csv", fee_buffer=0, confirm=True)
    assert be.prepares == ["u1@blink.sv", "u2@blink.sv"]
    assert s.not_tried == {"blink.sv": 2}


def test_an_address_that_failed_is_not_asked_again_or_waited_for(tmp_path, monkeypatch):
    rows = _payout(tmp_path, ["bad@y.com", "a@x.com", "bad@y.com", "bad@y.com", "c@z.com"])
    be = Logged(resolves={"bad@y.com": BAD})
    monkeypatch.setattr(runner_mod, "_sleep", lambda s, _stop: be.log.append(("wait", s)))
    out = tmp_path / "res.csv"
    _, s = run(rows, be, out, fee_buffer=0, confirm=True, wait_seconds=60)
    assert be.looked() == ["bad@y.com", "a@x.com", "c@z.com"]
    # One wait before each row that asks after the first: a@ and c@ only.
    assert [x for x in be.log if x[0] == "wait"] == [("wait", 60)] * 2
    assert [st for _, st in _statuses(out)] == ["skipped", "paid", "skipped", "skipped",
                                                "paid"]
    errs = [r.error for r in load_results(out).values()]
    assert errs[0] == errs[2] == errs[3] == "unresolvable address: http 404"


def test_a_failed_address_is_asked_again_once_its_failure_is_old(tmp_path, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(base.time, "monotonic", lambda: t[0])

    def wait(seconds, _stop):
        t[0] += seconds
    monkeypatch.setattr(runner_mod, "_sleep", wait)
    rows = _payout(tmp_path, ["bad@y.com", "a@x.com", "bad@y.com"])
    be = Logged(resolves={"bad@y.com": BAD})
    run(rows, be, tmp_path / "res.csv", fee_buffer=0, confirm=True,
        wait_seconds=int(base.RESOLVE_REUSE_SECONDS) + 1)
    assert be.looked() == ["bad@y.com", "a@x.com", "bad@y.com"]


def test_a_fresh_lookup_out_of_limits_skips_without_a_wait(tmp_path, monkeypatch):
    # Review's check found the address but this amount is under its minimum:
    # nothing to ask, so no wait before that row.
    waits = []
    monkeypatch.setattr(runner_mod, "_sleep", lambda s, _stop: waits.append(s))
    client = Payees()
    be = _backend(client)
    rows = _payout(tmp_path, ["a@x.com", "b@y.com", "c@z.com"])
    lk = {"b@y.com": (base.time.monotonic(),
                      ResolveResult(ok=True, detail="ok", min_sats=100, max_sats=10**8,
                                    callback="https://y.com/cb/b"))}
    out = tmp_path / "res.csv"
    _, s = run(rows, be, out, fee_buffer=0, confirm=True, lookups=lk, wait_seconds=30)
    assert waits == [30]                                  # before c@ only
    assert client.lookups() == ["a@x.com", "c@z.com"]
    assert load_results(out)["r2"].error == "amount 21 below min 100 sats"
    assert s.paid == 2 and s.skipped == 1


def test_a_repeated_address_reuses_the_runs_own_lookup(tmp_path):
    client = Payees()
    be = _backend(client)
    rows = _payout(tmp_path, ["a@x.com", "b@y.com", "a@x.com"])
    _, s = run(rows, be, tmp_path / "res.csv", fee_buffer=0, confirm=True)
    assert s.paid == 3
    assert client.lookups() == ["a@x.com", "b@y.com"]
    assert len(client.callbacks()) == 3


def test_a_stop_during_a_failing_lookup_leaves_that_row_unsent(tmp_path):
    stop = threading.Event()

    class StopsMidLookup(Logged):
        def resolve(self, address):
            if address == "bad@y.com":
                stop.set()
            return super().resolve(address)
    rows = _payout(tmp_path, ["a@x.com", "bad@y.com", "c@z.com"])
    be = StopsMidLookup(resolves={"bad@y.com": BAD})
    out = tmp_path / "res.csv"
    _, s = run(rows, be, out, fee_buffer=0, confirm=True, stop=stop)
    assert _statuses(out) == [("a@x.com", "paid"), ("bad@y.com", ""), ("c@z.com", "")]
    assert be.looked() == ["a@x.com", "bad@y.com"]
    assert s.stopped_unsent == 2 and s.skipped == 0


def test_no_resolve_makes_no_lookup_step(tmp_path):
    # --no-resolve: no per-row lookup; the invoice request looks up itself.
    rows = _payout(tmp_path, ["a@x.com", "b@y.com"])
    be = Logged(resolves={"b@y.com": BAD})
    _, s = run(rows, be, tmp_path / "res.csv", fee_buffer=0, confirm=True, resolve=False)
    assert be.looked() == [] and be.prepares == ["a@x.com", "b@y.com"]
    assert s.paid == 2
