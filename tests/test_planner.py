from __future__ import annotations

from conftest import FakeBackend

from kesa.csv_io import ResultRecord
from kesa.models import PayoutRow, ResolveResult
from kesa.planner import build_plan, format_plan


def rows():
    return [
        PayoutRow("a@blink.sv", 21, "first", "r1", 1),
        PayoutRow("b@blink.sv", 50, "second", "r2", 2),
        PayoutRow("a@blink.sv", 29, "third", "r3", 3),  # same address as r1
    ]


def test_all_valid_plan_totals(fake_backend):
    plan = build_plan(rows(), fake_backend)
    assert len(plan.to_pay) == 3
    assert plan.total_to_pay_sats == 100
    # aggregated per address: a@ = 50, b@ = 50
    totals = plan.per_address_totals()
    assert totals["a@blink.sv"] == 50
    assert totals["b@blink.sv"] == 50


def test_amount_below_min_is_invalid():
    be = FakeBackend(resolves={"a@blink.sv": ResolveResult(ok=True, min_sats=100, max_sats=1000)})
    plan = build_plan([PayoutRow("a@blink.sv", 21, "", "r1", 1)], be)
    assert not plan.items[0].valid
    assert "below min" in plan.items[0].reason
    assert plan.total_to_pay_sats == 0


def test_amount_above_max_is_invalid():
    be = FakeBackend(resolves={"a@blink.sv": ResolveResult(ok=True, min_sats=1, max_sats=50)})
    plan = build_plan([PayoutRow("a@blink.sv", 100, "", "r1", 1)], be)
    assert not plan.items[0].valid
    assert "above max" in plan.items[0].reason


def test_unresolvable_address_is_invalid():
    be = FakeBackend(resolves={"bad@nowhere": ResolveResult(ok=False, detail="http 404")})
    plan = build_plan([PayoutRow("bad@nowhere", 21, "", "r1", 1)], be)
    assert not plan.items[0].valid
    assert "unresolvable" in plan.items[0].reason


def test_prior_paid_is_skipped(fake_backend):
    prior = {"r1": ResultRecord(row=PayoutRow("a@blink.sv", 21, "", "r1", 1), status="paid")}
    plan = build_plan([PayoutRow("a@blink.sv", 21, "", "r1", 1)], fake_backend, prior=prior)
    assert plan.items[0].will_pay is False
    assert plan.already_paid


def test_prior_unknown_is_held_not_paid(fake_backend):
    prior = {"r1": ResultRecord(row=PayoutRow("a@blink.sv", 21, "", "r1", 1), status="unknown")}
    plan = build_plan([PayoutRow("a@blink.sv", 21, "", "r1", 1)], fake_backend, prior=prior)
    assert plan.items[0].will_pay is False
    assert plan.held


def test_prior_failed_is_resendable(fake_backend):
    prior = {"r1": ResultRecord(row=PayoutRow("a@blink.sv", 21, "", "r1", 1), status="failed")}
    plan = build_plan([PayoutRow("a@blink.sv", 21, "", "r1", 1)], fake_backend, prior=prior)
    assert plan.items[0].will_pay is True


def test_changed_input_under_resume_is_invalid(fake_backend):
    # Prior record at key r1 was a different address/amount — must not be treated as same row.
    prior = {"r1": ResultRecord(row=PayoutRow("OLD@blink.sv", 999, "", "r1", 1), status="paid")}
    plan = build_plan([PayoutRow("a@blink.sv", 21, "", "r1", 1)], fake_backend, prior=prior)
    assert not plan.items[0].valid
    assert "input changed" in plan.items[0].reason


def test_no_resolve_skips_network(fake_backend):
    plan = build_plan(rows(), fake_backend, resolve=False)
    assert all(it.valid for it in plan.items)


def test_format_plan_contains_total(fake_backend):
    plan = build_plan(rows(), fake_backend)
    text = format_plan(plan, live=False, fee_buffer=1000, balance=500000)
    assert "DRY RUN" in text
    assert "100" in text  # grand total
    assert "Fee buffer" in text
