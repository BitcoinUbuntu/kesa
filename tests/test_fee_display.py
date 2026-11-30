"""The report shows the fee a wallet reported, never a 0 it wasn't told.

NIP-47 makes ``fees_paid`` optional (Minibits leaves it out), so a paid row can
have no fee: it shows as "–" with a hover, and the totals say how many weren't
reported instead of adding them up as 0. Offline.
"""
from __future__ import annotations

from kesa.csv_io import ResultRecord
from kesa.models import PayoutRow, STATUS_PAID
from kesa.report import FEE_HINT, FEE_NOTE, NO_FEE_HINT, render_report
from kesa.runner import RunSummary


def _paid(*fees):
    return [ResultRecord(row=PayoutRow(address=f"r{i}@blink.sv", amount_sats=21,
                                       row_id=f"r{i}"),
                         status=STATUS_PAID, tx_id=f"tx{i}", fee_sats=fee)
            for i, fee in enumerate(fees, start=1)]


def _page(*fees):
    return render_report(_paid(*fees), input_name="x", live=True, running=False)


def test_no_fee_reported_shows_a_dash_not_zero():
    page = _page("", "", "", "")
    assert f'<span class="dash" title="{NO_FEE_HINT}">–</span>' in page
    assert '<span class="dash">0</span>' not in page
    assert "4 not reported" in page and "fees not reported" in page
    assert "<b>0</b> sats fees" not in page            # no claimed total


def test_some_fees_missing_the_total_says_so():
    page = _page("3", "", "2", "")
    assert "<b>5</b> sats fees reported (2 not reported)" in page
    assert '<span class="fn">2 not reported</span>' in page


def test_reported_fees_unchanged_and_the_header_says_whose_figure():
    page = _page("0", "3")
    assert '<span class="dash">0</span>' in page        # a reported 0 stays 0
    assert "<b>3</b> sats fees reported" in page and "Fees reported" in page and "not reported" not in page
    assert f'<th class="r fee" title="{FEE_HINT}">Fee</th>' in page


def test_cli_summary_doesnt_claim_unreported_fees():
    s = RunSummary(paid=4, total_paid_sats=84, fees_unreported=4)
    assert "(84 sats, fees not reported)" in "\n".join(s.as_lines())
    s = RunSummary(paid=4, total_paid_sats=84, total_fees_sats=5, fees_unreported=2)
    assert "(84 sats, 5 sats fees reported, 2 not reported)" in "\n".join(s.as_lines())
    s = RunSummary(paid=1, total_paid_sats=21, total_fees_sats=3)
    assert "(21 sats, 3 sats fees reported)" in "\n".join(s.as_lines())


# --- The NWC fee note: Kesa can't tell a wrongly reported fee from a real one
# (Primal sends sats in a millisat field), so an NWC run says where the record is.

def _from(wallet, status=STATUS_PAID):
    return [ResultRecord(row=PayoutRow(address="a@x.y", amount_sats=21, row_id="r1"),
                         status=status, tx_id="tx1", fee_sats="0", wallet=wallet)]


def test_nwc_run_report_says_the_wallet_history_is_the_record():
    page = render_report(_from("nwc:0123456789ab"), input_name="x", live=True, running=False)
    assert f'<p class="feenote">{FEE_NOTE}</p>' in page
    assert "report them wrong" in FEE_NOTE and "use your wallet's own history" in FEE_NOTE


def test_no_fee_note_for_blink_a_dry_run_or_an_unpaid_nwc_row():
    for recs, live in ((_from("blink:0123456789ab"), True),
                       (_from(""), True),                       # older rows: Blink
                       (_from("nwc:0123456789ab"), False),      # dry run
                       (_from("nwc:0123456789ab", "failed"), True)):
        page = render_report(recs, input_name="x", live=live, running=False)
        assert FEE_NOTE not in page


def test_cli_summary_carries_the_note_only_for_nwc(tmp_path):
    from kesa.models import Outcome, PayResult
    from kesa.runner import run

    def wallet(kind):
        class W:
            name = kind
            wallet_identity = "pub-1"

            def balance(self):
                return 10_000

            def pay(self, address, amount_sats, memo="", known_tx_ids=frozenset()):
                return PayResult(outcome=Outcome.SUCCESS, tx_id="ab" * 32, fee_sats=1)
        return W()

    for kind, want in (("nwc", True), ("blink", False)):
        row = PayoutRow(address="a@x.y", amount_sats=10, row_id="r1", line_no=1)
        _, summary = run([row], wallet(kind), tmp_path / f"{kind}.results.csv",
                         fee_buffer=0, confirm=True, resolve=False, report=False)
        assert summary.paid == 1 and summary.fee_note is want
        assert (f"({FEE_NOTE})" in "\n".join(summary.as_lines())) is want
