"""A run file a spreadsheet re-saved still stops a second payment to its people.

A run stops part way: some people paid, some still owed. Its results file in
``runs/`` is opened in a spreadsheet and saved - with ``;`` between columns
(what Excel writes where the decimal mark is a comma), or unsplit as one
column, or as UTF-16. Read leniently that file is rows with no address and no
status, so the scans of who other runs paid saw nobody there: a NEW payout to
the same people got no refusal and no note, and paid the ones already paid a
second time. The same with the header line left whole and only the rows saved
as one cell each (what such an Excel does to a line that held a quoted cell). (Resuming the run itself was refused all along: "This is not a
Kesa results file".) Now such a file counts as one that can't be read, which
refuses the payout - in Review, at /send and in ``kesa pay`` - and the message
names it. Fakes only: no network, no key, no real wallet.
"""
from __future__ import annotations

import collections
import csv
import io
import os
from pathlib import Path

import pytest

from conftest import stand_in_key
from test_owed_people_refused import (P2, R, R_IDLESS, Wallet, post_send, review,
                                      review_then_send, send_form)
from kesa import cli, runs
from kesa.csv_io import NotResultsFile, load_results
from kesa.serve import payout_rows_to_csv

DAMAGED = "so it can't see who that run paid"
PAID = {"a@blink.sv": 1, "b@blink.sv": 1}
# Other people, in a run of their own.
Q = ("address,amount_sats,memo,id\r\n"
     "x@blink.sv,31,,p-20261203-1100-qrst-1\r\n"
     "y@blink.sv,32,,p-20261203-1100-qrst-2\r\n")

HOW = ["semicolon", "one-column", "rows-one-cell", "tab", "utf-16", "empty"]


def resave(path: Path, how: str) -> None:
    """Rewrite a results file as a spreadsheet's Save would, a moment later."""
    before = path.stat()
    try:
        _resave(path, how)
    finally:
        # Saved later than Kesa wrote it. Set, not waited for: a ``;`` re-save
        # is the same size, and this machine's clock may not have ticked.
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))


def _resave(path: Path, how: str) -> None:
    rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8"), newline="")))
    buf = io.StringIO(newline="")
    if how == "semicolon":          # Excel, where the decimal mark is a comma
        csv.writer(buf, delimiter=";", lineterminator="\r\n").writerows(rows)
    elif how == "one-column":       # opened unsplit (all in column A), saved again
        for r in rows:
            csv.writer(buf, lineterminator="\r\n").writerow([",".join(r)])
    elif how == "rows-one-cell":    # the header left whole, each row one quoted cell
        csv.writer(buf, lineterminator="\r\n").writerow(rows[0])
        for r in rows[1:]:
            csv.writer(buf, lineterminator="\r\n").writerow([",".join(r)])
    elif how == "empty":            # cut to nothing
        pass
    elif how == "tab":              # "Text (Tab delimited)" over the same name
        csv.writer(buf, delimiter="\t", lineterminator="\r\n").writerows(rows)
    elif how == "utf-16":           # "Unicode Text"
        csv.writer(buf, delimiter="\t", lineterminator="\r\n").writerows(rows)
        path.write_bytes(buf.getvalue().encode("utf-16"))
        return
    elif how == "comma":            # a spreadsheet that keeps commas: BOM, CRLF
        csv.writer(buf, lineterminator="\r\n").writerows(rows)
        path.write_bytes(b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8"))
        return
    path.write_bytes(buf.getvalue().encode("utf-8"))


@pytest.fixture
def app(tmp_path):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    cfg.write_text('wallet_id = "w1"\nbackend = "blink"\n', encoding="utf-8")
    kf.write_bytes(b"not used: the send backend is injected")
    return cfg, kf


def half_paid_run(cfg, kf, sent, text=R):
    """Run ``text``: a and b paid, c and d refused for balance. Its results file."""
    res, _ = review_then_send(cfg, kf, text,
                              Wallet(sent, broke={"c@blink.sv", "d@blink.sv"}))
    assert res == "redirect" and sent == PAID
    return runs.results_path_for_payout(cfg, text)


# --------------------------------------------------------------------------- #
# The scans                                                                   #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("how", HOW)
def test_a_resaved_run_file_counts_as_one_that_cant_be_read(app, how):
    cfg, kf = app
    path = half_paid_run(cfg, kf, collections.Counter())
    rows = cli.parse_payouts(R_IDLESS)
    assert runs.find_repeat(cfg, R_IDLESS, rows)["kind"] == "unfinished"   # as it was

    resave(path, how)
    rep = runs.find_repeat(cfg, R_IDLESS, rows)
    assert rep["kind"] == "unreadable" and rep["damaged"] is True
    assert rep["file"] == path.name and runs.repeat_blocks(rep)
    words = runs.repeat_words(rep)
    assert path.name in words and DAMAGED in words
    assert runs.repeat_words(rep, cli=True) == words


@pytest.mark.parametrize("how", HOW)
def test_review_and_send_refuse_a_new_payout_to_its_people(app, how):
    cfg, kf = app
    sent = collections.Counter()
    # A Review tab of the new payout, opened before the run existed.
    early = send_form(review(cfg, kf, R_IDLESS))
    assert early is not None
    path = half_paid_run(cfg, kf, sent)
    resave(path, how)

    for payout in (R_IDLESS, P2):          # everyone again; only the two still owed
        page = review(cfg, kf, payout)
        assert DAMAGED in page.replace("&#x27;", "'") and path.name in page
        assert send_form(page) is None
    res, page = post_send(cfg, kf, early, Wallet(sent))
    assert res != "redirect" and path.name in page
    assert sent == PAID                    # a and b were not paid a second time


@pytest.mark.parametrize("how", HOW)
def test_kesa_pay_refuses_it_too(app, how, tmp_path, monkeypatch, capsys):
    cfg, kf = app
    sent = collections.Counter()
    path = half_paid_run(cfg, kf, sent)
    resave(path, how)
    stand_in_key(monkeypatch, Path(cfg).parent)
    monkeypatch.setattr(cli, "build_backend", lambda config: Wallet(sent))
    new = tmp_path / "new.csv"
    new.write_text(R_IDLESS, encoding="utf-8", newline="")

    assert cli.main(["pay", str(new), "--no-resolve", "--config", str(cfg)]) == 0   # dry run
    assert "A send would be refused." in capsys.readouterr().out
    assert cli.main(["pay", str(new), "--confirm", "--no-resolve", "--config", str(cfg),
                     "--fee-buffer", "0"]) == 2
    err = capsys.readouterr().err
    assert path.name in err and DAMAGED in err and "Nothing was sent." in err
    assert sent == PAID


def test_a_resume_of_another_run_is_refused_while_it_cant_be_read(app):
    # A resume checks who other runs paid since it began: it can't tell either.
    cfg, kf = app
    sent = collections.Counter()
    path = half_paid_run(cfg, kf, sent)
    res, _ = review_then_send(cfg, kf, Q, Wallet(sent, broke={"y@blink.sv"}))
    assert res == "redirect" and sent["x@blink.sv"] == 1
    q_path = runs.results_path_for_payout(cfg, Q)
    rows = cli.parse_payouts(Q)
    assert runs.paid_after(cfg, q_path, rows, load_results(q_path)) is None
    resume = payout_rows_to_csv([r.row for r in load_results(q_path).values()])
    early = send_form(review(cfg, kf, resume))     # a Resume tab opened before the damage
    assert early is not None

    resave(path, "semicolon")
    rep = runs.paid_after(cfg, q_path, rows, load_results(q_path))
    assert rep["kind"] == "unreadable" and rep["damaged"] is True and rep["file"] == path.name
    assert runs.repeat_blocks(rep)
    # In the app: Review offers no Send, and /send refuses the earlier tab's.
    page = review(cfg, kf, resume)
    assert DAMAGED in page.replace("&#x27;", "'") and path.name in page
    assert send_form(page) is None
    before = dict(sent)
    res, page = post_send(cfg, kf, early, Wallet(sent))
    assert res != "redirect" and path.name in page and dict(sent) == before


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("text", [R, R_IDLESS], ids=["ids", "no-ids"])
def test_the_damaged_runs_own_payout_pays_nobody_again(app, text, how):
    # Its own payout reaches the same file, which the scans leave out (it is
    # this payout's own). The run itself refuses a file that isn't a results
    # file, as it did before this change: whatever Review offers, a send of it
    # pays nobody.
    cfg, kf = app
    sent = collections.Counter()
    path = half_paid_run(cfg, kf, sent, text)
    resave(path, how)
    form = send_form(review(cfg, kf, text))
    if form is not None:
        post_send(cfg, kf, form, Wallet(sent))
    assert sent == PAID


# --------------------------------------------------------------------------- #
# What still reads                                                            #
# --------------------------------------------------------------------------- #
def test_a_resave_that_keeps_its_columns_still_reads(app):
    # Commas kept (a BOM, other line endings): the same run, the same refusal.
    cfg, kf = app
    path = half_paid_run(cfg, kf, collections.Counter())
    resave(path, "comma")
    rep = runs.find_repeat(cfg, R_IDLESS, cli.parse_payouts(R_IDLESS))
    assert rep["kind"] == "unfinished" and rep["paid"] == 2
    rep = runs.find_repeat(cfg, P2, cli.parse_payouts(P2))
    assert rep["kind"] == "owed" and rep["count"] == 2


def test_a_file_locked_by_another_program_keeps_its_own_message(app, monkeypatch):
    cfg, kf = app
    path = half_paid_run(cfg, kf, collections.Counter())

    def locked(_path):
        raise PermissionError("in use")
    monkeypatch.setattr(runs, "read_records", locked)
    rep = runs.find_repeat(cfg, R_IDLESS, cli.parse_payouts(R_IDLESS))
    assert rep["kind"] == "unreadable" and rep["damaged"] is False
    assert runs.repeat_words(rep) == runs.IDS_UNREADABLE_MESSAGE.format(name=path.name)


def test_the_strict_read_takes_every_header_kesa_reads(tmp_path):
    # The header spellings load_results accepts are all still results files.
    for header in ("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error",
                   "name,lightning_address,sats,Status",
                   "addr,amount,status"):
        f = tmp_path / "ok.results.csv"
        cells = ["paid" if h.lower() == "status" else "21" if h in ("amount_sats", "sats", "amount")
                 else "a@blink.sv" if h in ("address", "lightning_address", "addr") else ""
                 for h in header.split(",")]
        f.write_text(header + "\n" + ",".join(cells) + "\n", encoding="utf-8")
        (rec,) = load_results(f, must_be_results=True).values()
        assert (rec.row.address, rec.row.amount_sats, rec.status) == ("a@blink.sv", 21, "paid")


@pytest.mark.parametrize("text", [
    "address;amount_sats;memo;id;status\na@blink.sv;21;;;paid\n",      # ; between columns
    '"address,amount_sats,memo,id,status"\n"a@blink.sv,21,,,paid"\n',   # one column
    "address,amount_sats,memo,id\na@blink.sv,21,,\n",                   # a payout, no status
    "amount_sats,status\n21,paid\n",                                    # no address
    "address,status\na@blink.sv,paid\n",                                # no amount
    "a@blink.sv,21,,,paid\nb@blink.sv,22,,,paid\n",                     # the header line gone
    'address,amount_sats,memo,id,status\n"a@blink.sv,21,,,paid"\n',     # a row as one cell
    "address,amount_sats,memo,id,status\na@blink.sv,21,,\n",            # a row cut short
    "address,amount_sats,memo,id,status\na@blink.sv,21,,,paid,x\n",     # a cell too many
    "",                                                                 # cut to nothing
    "\r\n\r\n",                                                         # blank lines only
])
def test_the_strict_read_refuses_what_is_not_a_results_file(tmp_path, text):
    f = tmp_path / "kesa-run-x.results.csv"
    f.write_text(text, encoding="utf-8")
    with pytest.raises(NotResultsFile):
        load_results(f, must_be_results=True)
    load_results(f)                 # the lenient read (the run's own) is unchanged


def test_a_run_file_with_no_rows_is_nobodys_payment(tmp_path):
    # Its header alone (a payout with no rows) reads; rows of empty cells too.
    f = tmp_path / "kesa-run-x.results.csv"
    f.write_text("address,amount_sats,memo,id,status\n", encoding="utf-8")
    assert load_results(f, must_be_results=True) == {}
    f.write_text("address,amount_sats,memo,id,status\n,,,,\n\n", encoding="utf-8")
    assert load_results(f, must_be_results=True) == {}


def test_every_file_kesa_writes_reads_strictly(tmp_path):
    # With and without names, every status, text a CSV must quote: no file
    # Kesa wrote may ever be taken for a damaged one (it would block payouts).
    from kesa.csv_io import ResultRecord, write_results
    from kesa.models import PayoutRow
    f = tmp_path / "kesa-run-x.results.csv"
    for named in (False, True):
        recs = [ResultRecord(row=PayoutRow(address=f"u{i}@blink.sv", amount_sats=21 + i,
                                           memo='a "quoted", memo; with\nall of it',
                                           row_id=f"r{i}", line_no=i + 1,
                                           name="N, the 1st" if named else ""),
                             status=status, error="route; not found, sorry")
                for i, status in enumerate(["", "sending", "paid", "failed", "unknown",
                                            "skipped", "moved", "given-up"])]
        write_results(f, recs)
        got = list(load_results(f, must_be_results=True).values())
        assert [r.status for r in got] == [r.status for r in recs]
        assert [r.row.address for r in got] == [r.row.address for r in recs]
