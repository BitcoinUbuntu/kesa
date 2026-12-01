from __future__ import annotations

from pathlib import Path

from kesa.csv_io import ResultRecord
from kesa.models import PayoutRow
from kesa.report import render_report, report_path_for, write_report


def _rec(addr, amt, status="", tx="", fee="", err=""):
    return ResultRecord(row=PayoutRow(addr, amt, "memo", "", 1),
                        status=status, tx_id=tx, fee_sats=fee, error=err)


def test_report_path_derivation():
    assert report_path_for("x/foo.results.csv").name == "foo.report.html"
    assert report_path_for("bar.csv").name == "bar.report.html"


def test_render_contains_stats_and_rows():
    recs = [
        _rec("a@blink.sv", 100, "paid", "txABC12345678", "10"),
        _rec("b@blink.sv", 50, "failed", err="no route"),
        _rec("c@8333.mobi", 100, "unknown", err="timeout"),
        _rec("d@blink.sv", 5),  # pending
    ]
    out = render_report(recs, input_name="payouts.csv", live=True, running=True,
                        fee_buffer=500)
    assert "Kesa" in out and "payouts.csv" in out
    assert "a@blink.sv" in out and "c@8333.mobi" in out
    assert "Paid" in out and "Failed" in out and "Held" in out and "Pending" in out
    assert "no route" in out            # error surfaced
    # running => auto-refresh present
    assert 'http-equiv="refresh"' in out


def test_render_done_has_no_refresh():
    out = render_report([_rec("a@blink.sv", 1, "paid", "tx")], input_name="x",
                        live=True, running=False)
    assert 'http-equiv="refresh"' not in out and "data-poll" not in out.split("<script>")[0]
    assert "Run complete" in out


def test_render_escapes_html():
    recs = [_rec("a@blink.sv", 1, "failed", err="<script>alert(1)</script>")]
    out = render_report(recs, input_name="x", live=True, running=False)
    assert "<script>alert(1)</script>" not in out
    assert "&lt;script&gt;" in out


def test_write_report_creates_file(tmp_path):
    p = tmp_path / "r.html"
    write_report(p, [_rec("a@blink.sv", 1, "paid", "tx")], input_name="x",
                 live=True, running=False)
    assert p.exists() and "<!doctype html>" in p.read_text(encoding="utf-8").lower()


# --------------------------------------------------------------------------- #
# Held rows: a finished run with a held row must not read as all-clear.        #
# --------------------------------------------------------------------------- #
def _gb23_like():
    # A resumed run: row 1 left ``sending`` by an earlier interrupted run, 2-3 paid.
    return [_rec("a@blink.sv", 21, "sending"),
            _rec("b@blink.sv", 21, "paid", "tx-b", "0"),
            _rec("c@blink.sv", 21, "paid", "tx-c", "0")]


def test_finished_run_with_a_held_sending_row():
    out = render_report(_gb23_like(), input_name="x", live=True, running=False)
    assert "Held – check your wallet" in out
    assert ">Sending<" not in out and "st sending" not in out
    assert "COMPLETE" not in out and "Run complete" not in out
    assert "FINISHED &middot; 1 HELD" in out
    assert "Run finished &middot; 1 held – check your wallet" in out
    assert '<span class="lbl">Held</span><span class="val">1</span>' in out
    # Processed, not a "100%" that reads as all done; held in its own colour.
    assert '<span class="pct"><b>3</b> of 3 processed</span>' in out
    assert '<span class="k-held"><b>1</b> held</span>' in out


def test_in_flight_sending_row_stays_sending():
    out = render_report(_gb23_like(), input_name="x", live=True, running=True)
    assert "Sending" in out and "Held – check your wallet" not in out
    assert '<span class="lbl">Held</span><span class="val">0</span>' in out
    assert "LIVE" in out and "FINISHED" not in out


def test_unknown_rows_count_as_held():
    recs = [_rec("a@blink.sv", 1, "unknown", err="timeout"),
            _rec("b@blink.sv", 1, "paid", "tx", "0")]
    out = render_report(recs, input_name="x", live=True, running=False)
    assert "Held – check your wallet" in out and "timeout" in out
    assert "FINISHED &middot; 1 HELD" in out
    assert '<span class="lbl">Held</span><span class="val">1</span>' in out


def test_all_paid_is_still_complete():
    out = render_report([_rec("a@blink.sv", 1, "paid", "tx")], input_name="x",
                        live=True, running=False)
    assert "COMPLETE" in out and "HELD" not in out


def test_stopped_run_with_held_row_says_so():
    recs = [_rec("a@blink.sv", 1, "sending"), _rec("b@blink.sv", 1)]
    out = render_report(recs, input_name="x", live=True, running=False)
    assert "STOPPED" in out and "Run stopped &middot; 1 held" in out


def test_saved_receipt_is_branded_and_standalone():
    # The saved report carries the B1 wordmark inline (no file needed) and none
    # of the app's chrome; the old diamond + tagline are gone.
    html = render_report([_rec("a@blink.sv", 21, "paid", "tx1", "0")],
                         input_name="x.csv", live=True, running=False)
    assert '<span class="logo"><svg' in html and 'aria-label="Kesa"' in html
    assert "Lightning batch payouts" not in html and 'class="mark"' not in html
    assert 'class="nav"' not in html and 'class="acts' not in html
    assert "#0D1420" in html and "IBM Plex Sans" in html
    assert "max-width:900px" in html


def test_report_in_the_app_gets_the_nav_and_actions():
    html = render_report([_rec("a@blink.sv", 21, "paid", "tx1", "0")],
                         input_name="x.csv", live=True, running=False,
                         app_nav='<nav class="nav"><a class="on" href="/report">Report</a></nav>',
                         app_actions='<a href="/results.csv">Download results CSV</a>')
    assert '<a class="logo" href="/"><svg' in html
    assert '<nav class="nav">' in html and "Download results CSV" in html


def test_complete_badge_is_an_outline_not_a_block():
    html = render_report([_rec("a@blink.sv", 21, "paid", "tx1", "0")],
                         input_name="x.csv", live=True, running=False)
    assert '<span class="mode done">COMPLETE</span>' in html
    assert "background:var(--green-2)" not in html


def test_failed_rows_mean_finished_not_complete():
    html = render_report([_rec("a@blink.sv", 21, "paid", "tx1", "0"),
                          _rec("b@blink.sv", 50, "failed", err="no route")],
                         input_name="x.csv", live=True, running=False)
    assert "COMPLETE" not in html and "Run complete" not in html
    assert "FINISHED &middot; 1 FAILED" in html and "resume to retry" in html


def test_memo_and_error_sit_under_the_address_full_width():
    html = render_report([_rec("a@blink.sv", 21, "failed", err="no route here")],
                         input_name="x.csv", live=True, running=False)
    assert "Memo / error" not in html
    assert ('<div class="a" title="a@blink.sv">a@<wbr>blink.<wbr>sv</div>'
            '<div class="note">') in html
    assert "no route here" in html


def test_columns_keep_their_width_as_statuses_change():
    """A row's status changing mid-run ("Getting invoice…" -> "Paid") must
    never move a column: fixed table layout, every column's width set on a
    <col>, and a status too long for its column wraps inside it."""
    import re

    from kesa.report import _CSS
    recs = [_rec("a@blink.sv", 21, "paid", "f94c8cf3ab" + "0" * 48 + "301b23", "0"),
            _rec("b@blink.sv", 21), _rec("c@blink.sv", 21)]
    pages = [render_report(recs, input_name="x", live=True, running=True,
                           working=(1, text))
             for text in ("Checking wallet…", "Looking up…",
                          "Getting invoice…")]
    pages.append(render_report(recs, input_name="x", live=True, running=True))
    assert "Getting invoice…" in pages[2]
    cols = {re.search(r"<colgroup>.*?</colgroup>", p, re.S).group(0) for p in pages}
    assert len(cols) == 1                       # the same columns in every state
    # One <col> per header cell, in the header's order; the address column
    # (no width) takes the rest.
    heads = re.search(r'<tr class="cols">(.*?)</tr>', pages[0], re.S).group(1)
    head_cls = [(m or "").split()[-1] if m else ""
                for m in re.findall(r'<th(?: class="([^"]*)")?[^>]*>', heads)]
    col_cls = re.findall(r'<col(?: class="([\w-]+)")?>', cols.pop())
    assert col_cls == head_cls == ["num", "st-col", "amt", "", "fee", "tx"]
    wide = _CSS.split("@media(max-width:860px){", 1)[0]
    assert "table-layout:fixed" in wide.split("\ntable{", 1)[1].split("}", 1)[0]
    for rule in (".num{width:56px", ".st-col{width:156px", ".amt{width:104px",
                 ".fee{width:78px", ".tx{width:160px",
                 "td.st-col span.st{white-space:normal"):
        assert rule in wide, rule
    # Narrower windows stack the rows instead: no columns, so no <col> widths.
    narrow = _CSS.split("@media(max-width:860px){", 1)[1]
    assert "colgroup{display:none}" in narrow
    assert "table,thead,tbody,thead tr{display:block}" in narrow


def test_run_step_texts_fit_the_status_column():
    """The status column is sized for the runner's step texts on one line
    ("Getting invoice…" measures about 114px of the column's 130px): every
    step text stays 16 characters or fewer, the wait at its longest."""
    import re

    from kesa import runner
    from kesa.config import MAX_WAIT_SECONDS
    src = Path(runner.__file__).read_text(encoding="utf-8")
    texts = [t.replace("{wait_seconds}", str(MAX_WAIT_SECONDS))
             for t in re.findall(r'\b_?show\(idx, f?"([^"]*)"[,)]', src)]
    assert len(texts) >= 5 and "Getting invoice…" in texts
    assert all(len(t) <= 16 for t in texts), texts
