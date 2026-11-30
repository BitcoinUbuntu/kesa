"""`kesa split` stamps a payout id, as the app's Build does: each build is a
payout of its own. Mock backends only: ZERO real sends, no real key."""

from __future__ import annotations

import re

from kesa import cli, runs
from kesa.split import unstamp_row_id
import kesa.serve as serve_mod

from test_repeat_payouts import _connect, _send

_ROSTER = "name,address,amount_sats,id\nAlice,a@blink.sv,21,r1\nBob,b@blink.sv,50,r2\n"
_PID = r"p-\d{8}-\d{4}-[a-z0-9]{4}"


def _split(tmp_path, roster_text=_ROSTER, *extra):
    roster = tmp_path / "roster.csv"
    roster.write_text(roster_text, encoding="utf-8")
    before = set(tmp_path.glob("roster.p-*.csv"))
    assert cli.main(["split", str(roster), *extra]) == 0
    (out,) = set(tmp_path.glob("roster.p-*.csv")) - before
    return out


def test_every_split_is_its_own_payout(tmp_path, capsys):
    first = _split(tmp_path)
    second = _split(tmp_path)
    assert first != second                       # last month's file is never overwritten
    a, b = (p.read_text(encoding="utf-8") for p in (first, second))
    rows_a, rows_b = (serve_mod._rows_from_csv_text(t) for t in (a, b))
    assert {r.row_id[:20] for r in rows_a} != {r.row_id[:20] for r in rows_b}
    assert all(re.fullmatch(_PID + r"-r\d", r.row_id) for r in rows_a + rows_b)
    cfg = tmp_path / "kesa.toml"
    assert runs.results_path_for_payout(cfg, a) != runs.results_path_for_payout(cfg, b)
    out = capsys.readouterr().out
    assert re.search(r"Payout " + _PID + r": wrote 2 recipients", out)


def test_next_months_split_is_a_new_payout_not_already_paid(tmp_path):
    # The reason for the stamp: splitting the same roster next month used to
    # give the same CSV, which resumed last month's run ("already paid").
    cfg, kf = _connect(tmp_path)
    this_month = _split(tmp_path).read_text(encoding="utf-8")
    _send(cfg, kf, this_month)
    next_month = _split(tmp_path).read_text(encoding="utf-8")
    rows = serve_mod._rows_from_csv_text(next_month)
    assert not runs.results_path_for_payout(cfg, next_month).exists()
    rep = runs.find_repeat(cfg, next_month, rows)
    assert rep["kind"] == "overlap" and rep["count"] == 2   # the one line says who was paid
    assert not runs.repeat_blocks(rep)


def test_the_same_file_run_again_still_resumes(tmp_path):
    cfg, kf = _connect(tmp_path)
    text = _split(tmp_path).read_text(encoding="utf-8")
    _send(cfg, kf, text)
    status, page = serve_mod.handle_review({"payout_csv": [text]}, cfg, kf, {"fee_buffer": 0})
    assert "<b>Already paid</b>" in page and 'action="/send"' not in page


def test_splitting_a_payout_file_makes_a_new_payout_from_it(tmp_path):
    # The command line's "Make a new payout from this": a payout CSV through
    # `kesa split` (no --pot keeps every amount) gets a fresh id, not two.
    old = _split(tmp_path).read_text(encoding="utf-8")
    fresh = _split(tmp_path, old).read_text(encoding="utf-8")
    old_rows, new_rows = (serve_mod._rows_from_csv_text(t) for t in (old, fresh))
    assert [unstamp_row_id(r.row_id) for r in new_rows] == ["r1", "r2"]
    assert all(re.fullmatch(_PID + r"-r\d", r.row_id) for r in new_rows)
    assert new_rows[0].row_id[:20] != old_rows[0].row_id[:20]
    assert [(r.address, r.amount_sats, r.name) for r in new_rows] == \
        [(r.address, r.amount_sats, r.name) for r in old_rows]
