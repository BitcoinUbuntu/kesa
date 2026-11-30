"""A payout with a given-up row says so: on its report (never "COMPLETE") and in
the warning a new payout to the same person gets (found clicking through it)."""

from __future__ import annotations

from kesa import runs
from kesa.csv_io import ResultRecord, parse_payouts, write_results
from kesa.models import PayoutRow
from kesa.report import render_report

B = "b@example.com"


def _records():
    return [ResultRecord(row=PayoutRow(address=B, amount_sats=13, row_id="p-1", line_no=1),
                         status="paid", tx_id="t1", fee_sats="0",
                         settled_at="2026-11-27T09:43:00Z"),
            ResultRecord(row=PayoutRow(address=B, amount_sats=14, row_id="p-2", line_no=2),
                         status="given-up", error="given up by you 2026-11-27 15:31 UTC")]


def test_the_report_says_finished_with_given_up_not_complete():
    page = render_report(_records(), input_name="x", live=True, running=False)
    assert "COMPLETE" not in page and "Run complete" not in page
    assert "FINISHED &middot; 1 GIVEN UP" in page
    assert "<b>1</b> given up" in page and "Run finished &middot; 1 given up" in page


def test_a_fully_paid_run_is_still_complete():
    recs = _records()[:1]
    page = render_report(recs, input_name="x", live=True, running=False)
    assert "COMPLETE" in page and "given up" not in page


def test_a_new_payout_to_someone_given_up_on_is_told_so(tmp_path):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text("", encoding="utf-8")
    (tmp_path / "runs").mkdir()
    write_results(tmp_path / "runs" / ("kesa-run-" + "a" * 32 + ".results.csv"), _records())
    text = f"address,amount_sats\n{B},14\n"
    repeat = runs.find_repeat(cfg, text, parse_payouts(text))
    words = runs.repeat_words(repeat)
    assert "paid" in words and "also gave up on a payment to the same person" in words
    assert "pays them twice" in words
