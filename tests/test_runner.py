from __future__ import annotations

import pytest
from conftest import FakeBackend

from kesa.csv_io import load_results, read_payouts
from kesa.models import Outcome, PayResult
from kesa.runner import PreflightError, run


def _rows(sample_rows):
    return read_payouts(sample_rows)


def test_dry_run_sends_nothing(sample_rows, tmp_path, fake_backend):
    out = tmp_path / "res.csv"
    plan, summary = run(_rows(sample_rows), fake_backend, out,
                        fee_buffer=0, confirm=False)
    assert summary is None
    assert fake_backend.pay_calls == []
    assert not out.exists()  # dry run writes no results file


def test_live_run_pays_all_and_writes_results(sample_rows, tmp_path, fake_backend):
    out = tmp_path / "res.csv"
    plan, summary = run(_rows(sample_rows), fake_backend, out,
                        fee_buffer=0, confirm=True)
    assert summary.paid == 3
    assert len(fake_backend.pay_calls) == 3
    loaded = load_results(out)
    assert all(r.status == "paid" for r in loaded.values())
    assert all(r.tx_id for r in loaded.values())


def test_resume_skips_paid_rows(sample_rows, tmp_path):
    out = tmp_path / "res.csv"
    be1 = FakeBackend()
    run(_rows(sample_rows), be1, out, fee_buffer=0, confirm=True)
    assert len(be1.pay_calls) == 3

    # Second run: everything already paid → nothing sent again.
    be2 = FakeBackend()
    _, summary = run(_rows(sample_rows), be2, out, fee_buffer=0, confirm=True)
    assert be2.pay_calls == []
    assert summary.already_paid == 3
    assert summary.paid == 0


def test_unknown_outcome_is_not_resent_on_resume(sample_rows, tmp_path):
    out = tmp_path / "res.csv"
    # First run: b@ returns UNKNOWN.
    be1 = FakeBackend(pays={"b@blink.sv": PayResult(outcome=Outcome.UNKNOWN,
                                                     error="timeout")})
    _, s1 = run(_rows(sample_rows), be1, out, fee_buffer=0, confirm=True)
    assert s1.unknown == 1
    assert load_results(out)["r2"].status == "unknown"

    # Second run: the ❓ row must NOT be retried, even though a human hasn't resolved it.
    be2 = FakeBackend()
    _, s2 = run(_rows(sample_rows), be2, out, fee_buffer=0, confirm=True)
    assert all(c["address"] != "b@blink.sv" for c in be2.pay_calls)
    assert s2.held == 1


def test_failed_outcome_is_resent_on_resume(sample_rows, tmp_path):
    out = tmp_path / "res.csv"
    be1 = FakeBackend(pays={"b@blink.sv": PayResult(outcome=Outcome.FAILURE,
                                                    error="no route")})
    _, s1 = run(_rows(sample_rows), be1, out, fee_buffer=0, confirm=True)
    assert s1.failed == 1
    assert load_results(out)["r2"].status == "failed"

    # Second run: the failed row is eligible and now succeeds.
    be2 = FakeBackend()
    _, s2 = run(_rows(sample_rows), be2, out, fee_buffer=0, confirm=True)
    assert [c["address"] for c in be2.pay_calls] == ["b@blink.sv"]
    assert s2.paid == 1
    assert load_results(out)["r2"].status == "paid"


def test_balance_precheck_fails_closed_when_unreadable(sample_rows, tmp_path):
    out = tmp_path / "res.csv"
    be = FakeBackend(balance_sats=None)
    with pytest.raises(PreflightError):
        run(_rows(sample_rows), be, out, fee_buffer=0, confirm=True)
    assert be.pay_calls == []


def test_balance_precheck_refuses_insufficient(sample_rows, tmp_path):
    out = tmp_path / "res.csv"
    be = FakeBackend(balance_sats=50)  # total is 171 sats
    with pytest.raises(PreflightError):
        run(_rows(sample_rows), be, out, fee_buffer=0, confirm=True)
    assert be.pay_calls == []


def test_fee_buffer_included_in_precheck(sample_rows, tmp_path):
    out = tmp_path / "res.csv"
    # total 171, balance 200, buffer 100 -> need 271 -> refuse
    be = FakeBackend(balance_sats=200)
    with pytest.raises(PreflightError):
        run(_rows(sample_rows), be, out, fee_buffer=100, confirm=True)


def test_invalid_row_marked_skipped_not_sent(tmp_path):
    from kesa.models import ResolveResult
    csv = tmp_path / "in.csv"
    csv.write_text("address,amount_sats,id\nbad@x,21,r1\ngood@blink.sv,50,r2\n", encoding="utf-8")
    out = tmp_path / "res.csv"
    be = FakeBackend(resolves={"bad@x": ResolveResult(ok=False, detail="http 404")})
    _, summary = run(read_payouts(csv), be, out, fee_buffer=0, confirm=True)
    assert summary.skipped == 1
    assert summary.paid == 1
    loaded = load_results(out)
    assert loaded["r1"].status == "skipped"
    assert loaded["r2"].status == "paid"
    assert [c["address"] for c in be.pay_calls] == ["good@blink.sv"]


def test_report_shows_no_wallet_balance(tmp_path):
    # A wallet's spendable figure (NWC: the lower of balance and budget) less
    # fees it may misreport is not its balance: the report doesn't claim one.
    from kesa.report import report_path_for
    csv = tmp_path / "in.csv"
    csv.write_text("address,amount_sats,id\na@blink.sv,10,r1\nb@blink.sv,20,r2\n", encoding="utf-8")
    out = tmp_path / "res.csv"
    be = FakeBackend(balance_sats=1000)  # pays with fee 0
    run(read_payouts(csv), be, out, fee_buffer=0, confirm=True)
    report = report_path_for(out).read_text(encoding="utf-8")
    assert "Wallet balance" not in report
    assert "970" not in report and "1,000" not in report


def test_known_tx_ids_passed_to_pay(sample_rows, tmp_path):
    out = tmp_path / "res.csv"
    be = FakeBackend()
    run(_rows(sample_rows), be, out, fee_buffer=0, confirm=True)
    # By the 3rd pay call, the first two tx ids are known (for reconciliation).
    assert len(be.pay_calls[2]["known"]) == 2


def test_exit_state_reflects_sending_marker_on_crash(sample_rows, tmp_path):
    """If the process dies mid-row, the 'sending' marker is already on disk → held on resume."""
    out = tmp_path / "res.csv"

    class Killed(BaseException):
        """The process killed mid-send (never caught by the runner)."""

    class Boom(FakeBackend):
        def pay(self, address, amount_sats, memo="", known_tx_ids=frozenset()):
            if address == "b@blink.sv":
                raise Killed("process killed mid-send")
            return super().pay(address, amount_sats, memo, known_tx_ids)

    be = Boom()
    with pytest.raises(Killed):
        run(_rows(sample_rows), be, out, fee_buffer=0, confirm=True)

    loaded = load_results(out)
    assert loaded["r1"].status == "paid"
    assert loaded["r2"].status == "sending"  # marker persisted before the crash

    # Resume: the 'sending' row is held, never auto-resent.
    be2 = FakeBackend()
    _, s2 = run(_rows(sample_rows), be2, out, fee_buffer=0, confirm=True)
    assert all(c["address"] != "b@blink.sv" for c in be2.pay_calls)
    assert s2.held >= 1
