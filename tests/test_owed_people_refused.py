"""People an unfinished run still owes are refused in a new payout (audit, 17 Dec 2026).

A run pays some people, then the wallet refuses the rest for balance: those
rows are owed, paid by resuming that run. A new payout with them in it was
only a note, so it paid them; resuming the old run later paid them again,
with no warning: a resume checks no other run, and the new payout's invoices
and row ids are its own. Now such a payout is refused in Review, at /send
and in `kesa pay`, until that run is resumed or its rows moved out with Fix
failed rows. Fakes only: no network, no key, no real wallet.
"""
from __future__ import annotations

import collections
import os
from pathlib import Path

import pytest

from conftest import FakeBackend, stand_in_key
from test_never_pay_twice import page_forms
from kesa import cli, runs
from kesa.csv_io import load_results
from kesa.models import Outcome, PayResult, PreparedPayment
from kesa.serve import RunManager, handle_review, handle_send, payout_rows_to_csv

PW = "a-password-1"
PREFS = {"fee_buffer": 0}
BROKE = "Not enough balance – top up and resume."

# Run R: built in the app (stamped ids), four people.
R = ("address,amount_sats,memo,id\r\n"
     "a@blink.sv,21,,p-20261201-0900-abcd-1\r\n"
     "b@blink.sv,22,,p-20261201-0900-abcd-2\r\n"
     "c@blink.sv,23,,p-20261201-0900-abcd-3\r\n"
     "d@blink.sv,24,,p-20261201-0900-abcd-4\r\n")
# P2: a NEW payout with only the two R still owes.
P2 = ("address,amount_sats,memo,id\r\n"
      "c@blink.sv,23,,p-20261202-1000-wxyz-1\r\n"
      "d@blink.sv,24,,p-20261202-1000-wxyz-2\r\n")
# An edited copy of R with no stamped ids (so ids_elsewhere can't see it).
R_IDLESS = ("address,amount_sats\r\n"
            "a@blink.sv,21\r\nb@blink.sv,22\r\nc@blink.sv,23\r\nd@blink.sv,24\r\n")
DROPPED = "address,amount_sats\r\nb@blink.sv,22\r\nc@blink.sv,23\r\nd@blink.sv,24\r\n"
CHANGED = ("address,amount_sats\r\n"
           "a@blink.sv,99\r\nb@blink.sv,22\r\nc@blink.sv,23\r\nd@blink.sv,24\r\n")


class Wallet(FakeBackend):
    """Two-step like Blink and NWC: every invoice is fresh (a new payment hash
    each time, as a payee's LNURL server mints one)."""

    def __init__(self, sent, broke=(), **kw):
        super().__init__(**kw)
        self.sent, self.broke = sent, set(broke)

    def prepare(self, address, amount_sats, memo=""):
        return PreparedPayment(bolt11=f"lnbc{amount_sats}0n1x",
                               payment_hash=os.urandom(32).hex()), ""

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        if address in self.broke:
            return PayResult(outcome=Outcome.FAILURE, error=BROKE)
        self.sent[address] += 1
        return PayResult(outcome=Outcome.SUCCESS, tx_id=f"tx-{prepared.payment_hash[:8]}",
                         fee_sats=0, settled_at="2026-12-01T09:00:00Z")


@pytest.fixture
def app(tmp_path):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    cfg.write_text('wallet_id = "w1"\nbackend = "blink"\n', encoding="utf-8")
    kf.write_bytes(b"not used: the send backend is injected")
    return cfg, kf


def review(cfg, kf, text):
    _, page = handle_review({"payout_csv": [text]}, cfg, kf, PREFS)
    return page


def send_form(page):
    sends = [f for a, f in page_forms(page) if a == "/send"]
    return sends[0] if sends else None


def post_send(cfg, kf, form, wallet):
    return handle_send({**form, "confirm": ["send"], "password": [PW]}, cfg, kf, PREFS,
                       RunManager(synchronous=True), backend_builder=lambda *a, **k: wallet)


def review_then_send(cfg, kf, text, wallet):
    page = review(cfg, kf, text)
    form = send_form(page)
    return (post_send(cfg, kf, form, wallet)[0] if form else None), page


def resume_csv(cfg, text):
    """What the report's "Resume this run" posts: the run rebuilt from its file."""
    path = runs.results_path_for_payout(cfg, text)
    return payout_rows_to_csv([r.row for r in load_results(path).values()])


def test_review_refuses_people_an_unfinished_run_still_owes(app):
    cfg, kf = app
    sent = collections.Counter()
    res, _ = review_then_send(cfg, kf, R, Wallet(sent, broke={"c@blink.sv", "d@blink.sv"}))
    assert res == "redirect" and sent == {"a@blink.sv": 1, "b@blink.sv": 1}

    rep = runs.find_repeat(cfg, P2, cli.parse_payouts(P2))
    assert rep["kind"] == "owed" and rep["count"] == 2 and runs.repeat_blocks(rep)
    page = review(cfg, kf, P2)
    assert "Of these, 2 are still owed in an unfinished run from" in page
    assert "Resume that run to pay what it owes" in page
    assert send_form(page) is None
    run_id = runs.run_id_for(runs.results_path_for_payout(cfg, R))
    assert f'href="/report/{run_id}"' in page                  # the way to that run

    # Resuming R pays c and d once each; then P2 is a note, not a refusal.
    res, _ = review_then_send(cfg, kf, resume_csv(cfg, R), Wallet(sent))
    assert res == "redirect"
    assert sent == {"a@blink.sv": 1, "b@blink.sv": 1, "c@blink.sv": 1, "d@blink.sv": 1}
    rep = runs.find_repeat(cfg, P2, cli.parse_payouts(P2))
    assert rep["kind"] == "overlap" and not runs.repeat_blocks(rep)


def test_send_refuses_a_review_made_before_the_run_owed_them(app):
    # A Review tab opened before R failed its rows: /send checks again.
    cfg, kf = app
    sent = collections.Counter()
    form = send_form(review(cfg, kf, P2))
    assert form is not None
    review_then_send(cfg, kf, R, Wallet(sent, broke={"c@blink.sv", "d@blink.sv"}))
    res, page = post_send(cfg, kf, form, Wallet(sent))
    assert res != "redirect" and "still owed in an unfinished run" in page
    assert sent == {"a@blink.sv": 1, "b@blink.sv": 1}


def test_kesa_pay_refuses_them_and_names_the_resume(app, tmp_path, monkeypatch, capsys):
    cfg, _kf = app
    sent = collections.Counter()
    stand_in_key(monkeypatch, Path(cfg).parent)

    def pay(path, wallet):
        monkeypatch.setattr(cli, "build_backend", lambda config: wallet)
        return cli.main(["pay", str(path), "--confirm", "--no-resolve", "--config",
                         str(cfg), "--fee-buffer", "0"])

    r_file, p2_file = tmp_path / "r.csv", tmp_path / "p2.csv"
    r_file.write_text(R, encoding="utf-8", newline="")
    p2_file.write_text(P2, encoding="utf-8", newline="")
    pay(r_file, Wallet(sent, broke={"c@blink.sv", "d@blink.sv"}))
    capsys.readouterr()
    assert pay(p2_file, Wallet(sent)) == 2
    err = capsys.readouterr().err
    assert "still owed in an unfinished run" in err and "Nothing was sent." in err
    assert "To resume it: kesa pay" in err
    assert sent == {"a@blink.sv": 1, "b@blink.sv": 1}
    # The resume pays them, once.
    assert pay(r_file, Wallet(sent)) == 0
    assert sent == {"a@blink.sv": 1, "b@blink.sv": 1, "c@blink.sv": 1, "d@blink.sv": 1}


@pytest.mark.parametrize("copy", [DROPPED, CHANGED], ids=["paid-row-dropped", "paid-row-changed"])
def test_an_edited_copy_with_owed_people_is_refused(app, copy):
    cfg, kf = app
    sent = collections.Counter()
    review_then_send(cfg, kf, R_IDLESS, Wallet(sent, broke={"c@blink.sv", "d@blink.sv"}))
    res, page = review_then_send(cfg, kf, copy, Wallet(sent))
    assert res is None and "still owed in an unfinished run" in page
    assert sent == {"a@blink.sv": 1, "b@blink.sv": 1}


def test_people_moved_out_with_fix_failed_rows_are_not_refused(app):
    # Fix failed rows marks the rows moved: that run can never pay them, so a
    # payout with them is a payout of its own again.
    from kesa.models import STATUS_MOVED
    from kesa.csv_io import write_results
    cfg, kf = app
    sent = collections.Counter()
    review_then_send(cfg, kf, R, Wallet(sent, broke={"c@blink.sv", "d@blink.sv"}))
    path = runs.results_path_for_payout(cfg, R)
    recs = list(load_results(path).values())
    for r in recs:
        if r.status == "failed":
            r.status, r.error = STATUS_MOVED, "moved to payout p-20261202-1000-wxyz"
    write_results(path, recs)
    rep = runs.find_repeat(cfg, P2, cli.parse_payouts(P2))
    assert not runs.repeat_blocks(rep)              # moved to P2 itself: nothing to say
    assert send_form(review(cfg, kf, P2)) is not None


# --------------------------------------------------------------------------- #
# A stopped run is never a dead end: its unsent rows can be moved             #
# --------------------------------------------------------------------------- #
class StopsAfterA(Wallet):
    """Pays a, then the Stop button is pressed: b, c and d are left unsent."""

    def __init__(self, sent, rm, **kw):
        super().__init__(sent, **kw)
        self.rm = rm

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        res = super().pay_prepared(prepared, address, amount_sats, known_tx_ids)
        if address == "a@blink.sv":
            self.rm._stop.set()
        return res


FIXED = ("address,amount_sats,memo,id\r\n"           # corrected amounts, a left out
         "b@blink.sv,220,,p-20261202-1000-wxyz-1\r\n"
         "c@blink.sv,230,,p-20261202-1000-wxyz-2\r\n"
         "d@blink.sv,240,,p-20261202-1000-wxyz-3\r\n")


def _stopped_run(cfg, kf, sent):
    rm = RunManager(synchronous=True)
    form = send_form(review(cfg, kf, R))
    handle_send({**form, "confirm": ["send"], "password": [PW]}, cfg, kf, PREFS, rm,
                backend_builder=lambda *a, **k: StopsAfterA(sent, rm))
    path = runs.results_path_for_payout(cfg, R)
    assert {r.row.address: r.status for r in load_results(path).values()} == {
        "a@blink.sv": "paid", "b@blink.sv": "", "c@blink.sv": "", "d@blink.sv": ""}
    return path


def test_a_stopped_runs_unsent_rows_move_out_so_a_corrected_payout_can_go(app):
    from kesa.serve import handle_fix, handle_fix_get
    cfg, kf = app
    sent = collections.Counter()
    path = _stopped_run(cfg, kf, sent)
    assert send_form(review(cfg, kf, FIXED)) is None             # refused: R owes them
    code, page = handle_fix_get(cfg, runs.run_id_for(path), PREFS, RunManager(synchronous=True))
    assert code == 200 and "not sent" in page
    form = [f for a, f in page_forms(page) if a == "/fix"][0]
    assert sorted(form["address"]) == ["b@blink.sv", "c@blink.sv", "d@blink.sv"]
    res, _ = handle_fix(form, cfg, PREFS, RunManager(synchronous=True))
    assert res == "redirect"                                     # into the builder
    assert {r.status for r in load_results(path).values()} == {"paid", "moved"}
    # The corrected payout now goes, and R has nothing left to pay.
    res, _ = review_then_send(cfg, kf, FIXED, Wallet(sent))
    assert res == "redirect"
    assert sent == {"a@blink.sv": 1, "b@blink.sv": 1, "c@blink.sv": 1, "d@blink.sv": 1}


def test_fix_refuses_while_another_kesa_is_sending_that_run(app):
    # kesa pay or kesa serve sending this very run holds its results file's
    # lock for the whole run: the move is refused, on every system.
    from kesa import runlock
    from kesa.serve import handle_fix, handle_fix_get
    cfg, kf = app
    path = _stopped_run(cfg, kf, collections.Counter())
    _, page = handle_fix_get(cfg, runs.run_id_for(path), PREFS, RunManager(synchronous=True))
    form = [f for a, f in page_forms(page) if a == "/fix"][0]
    with runlock.results_lock(path):
        res, page = handle_fix(form, cfg, PREFS, RunManager(synchronous=True))
    assert res != "redirect" and "Nothing changed." in page
    assert "moved" not in {r.status for r in load_results(path).values()}


# --------------------------------------------------------------------------- #
# A held payment counts as owed                                               #
# --------------------------------------------------------------------------- #
def test_a_held_payment_refuses_a_new_payout_with_that_person(app):
    # R holds c (outcome unknown). Paid here too, c is paid twice if R's payment
    # went through; and if it failed, resuming R pays c again.
    cfg, kf = app
    sent = collections.Counter()

    class HoldsC(Wallet):
        def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
            if address == "c@blink.sv":
                return PayResult(outcome=Outcome.UNKNOWN, error="timed out")
            return super().pay_prepared(prepared, address, amount_sats, known_tx_ids)

    review_then_send(cfg, kf, R, HoldsC(sent))
    only_c = "address,amount_sats\r\nc@blink.sv,23\r\n"
    rep = runs.find_repeat(cfg, only_c, cli.parse_payouts(only_c))
    assert rep["kind"] == "owed" and rep["held"] == 1 and rep["count"] == 0
    page = review(cfg, kf, only_c)
    assert "Of these, 1 has a held payment in an unfinished run from" in page
    assert "check them with your wallet, or answer yourself" in page
    assert "Resume that run" not in page                        # nothing owed, only held
    assert send_form(page) is None
    assert sent["c@blink.sv"] == 0


# --------------------------------------------------------------------------- #
# What each refusal names exists where it is read (second review, 17 Dec 2026) #
# --------------------------------------------------------------------------- #
HEAD = ("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error,"
        "payment_hash,invoice_expires_at,attempted_at\r\n")


def _results(cfg, payout, *rows):
    """A results file for ``payout`` written by hand: rows are (address,
    amount, id, status, attempted_at), with a settle time on paid rows."""
    path = runs.results_path_for_payout(cfg, payout)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for address, amount, rid, status, at in rows:
        paid = status == "paid"
        lines.append(f"{address},{amount},,{rid},{status},{'tx-' + rid if paid else ''},"
                     f"{0 if paid else ''},{at if paid else ''},"
                     f"{BROKE if status == 'failed' else ''},,,{at}\r\n")
    path.write_bytes((HEAD + "".join(lines)).encode("utf-8"))
    return path


def _r_owes_c_and_d(cfg, c_status="failed", d_status="failed"):
    return _results(cfg, R,
                    ("a@blink.sv", 21, "p-20261201-0900-abcd-1", "paid", "2026-12-01T09:00:00Z"),
                    ("b@blink.sv", 22, "p-20261201-0900-abcd-2", "paid", "2026-12-01T09:00:01Z"),
                    ("c@blink.sv", 23, "p-20261201-0900-abcd-3", c_status, "2026-12-01T09:00:02Z"),
                    ("d@blink.sv", 24, "p-20261201-0900-abcd-4", d_status, "2026-12-01T09:00:03Z"))


def test_a_status_kesa_doesnt_know_is_named_not_called_held(app):
    # A hand edit, or a file from a newer Kesa: maybe paid, so refused, but the
    # report offers no Check or Give up for it - the words say what will help.
    cfg, kf = app
    _r_owes_c_and_d(cfg, c_status="refunded", d_status="paid")
    only_c = "address,amount_sats\r\nc@blink.sv,23\r\n"
    rep = runs.find_repeat(cfg, only_c, cli.parse_payouts(only_c))
    assert rep["kind"] == "owed" and rep["strange"] == 1 and rep["held"] == 0
    words = runs.repeat_words(rep)
    assert "a status this version of Kesa doesn't know (refunded)" in words
    assert "Update Kesa, or correct that run's results file." in words
    assert "held" not in words and "Resume" not in words
    assert send_form(review(cfg, kf, only_c)) is None


def test_skipped_rows_are_moved_out_not_resumed(app):
    # Skipped rows only: the report has no Resume this run, only Fix failed rows.
    cfg, kf = app
    _r_owes_c_and_d(cfg, c_status="skipped", d_status="skipped")
    rep = runs.find_repeat(cfg, P2, cli.parse_payouts(P2))
    assert rep["kind"] == "owed" and rep["count"] == 0 and rep["skipped"] == 2
    words = runs.repeat_words(rep)
    assert "2 are still owed" in words
    assert "Move their rows out of it with Fix failed rows on its report." in words
    assert "Resume" not in words


def test_held_rows_are_settled_with_the_words_each_place_uses(app):
    cfg, kf = app
    _r_owes_c_and_d(cfg, c_status="unknown", d_status="paid")
    only_c = "address,amount_sats\r\nc@blink.sv,23\r\n"
    rep = runs.find_repeat(cfg, only_c, cli.parse_payouts(only_c))
    app_words, cli_words = runs.repeat_words(rep), runs.repeat_words(rep, cli=True)
    assert "on its report: check them with your wallet, or answer yourself" in app_words
    assert "kesa resolve" not in app_words
    assert "kesa resolve <its file> <row> sent|given-up" in cli_words
    assert "on its report" not in cli_words


# --------------------------------------------------------------------------- #
# A pair made before this version: the resume is refused                      #
# --------------------------------------------------------------------------- #
def test_a_resume_is_refused_when_another_run_paid_them_after_it_tried(app, tmp_path,
                                                                       monkeypatch, capsys):
    # Under 0.1.2: R failed c and d, then P2 paid them. Resuming R would pay
    # them twice: Review, /send and kesa pay refuse, naming Fix failed rows.
    cfg, kf = app
    sent = collections.Counter()
    r_path = _r_owes_c_and_d(cfg)
    _results(cfg, P2,
             ("c@blink.sv", 23, "p-20261202-1000-wxyz-1", "paid", "2026-12-02T10:00:00Z"),
             ("d@blink.sv", 24, "p-20261202-1000-wxyz-2", "unknown", "2026-12-02T10:00:01Z"))
    rows = [r.row for r in load_results(r_path).values()]
    rep = runs.paid_after(cfg, r_path, rows, load_results(r_path))
    assert rep["kind"] == "paid_after" and rep["count"] == 2 and runs.repeat_blocks(rep)

    page = review(cfg, kf, resume_csv(cfg, R))
    assert ("2 of the people this run would pay (c@blink.sv, d@blink.sv) were paid, "
            "or may have been") in page
    assert "Fix failed rows, on this run\u2019s report" in page
    assert send_form(page) is None

    stand_in_key(monkeypatch, Path(cfg).parent)
    monkeypatch.setattr(cli, "build_backend", lambda config: Wallet(sent))
    assert cli.main(["pay", str(r_path), "--confirm", "--no-resolve", "--config", str(cfg),
                     "--fee-buffer", "0"]) == 2
    err = capsys.readouterr().err
    assert "resuming would pay them twice" in err and "Fix failed rows in the app" in err
    assert "To resume it" not in err
    assert sent == {}


def test_a_stale_resume_review_is_refused_at_send(app):
    cfg, kf = app
    sent = collections.Counter()
    _r_owes_c_and_d(cfg)
    form = send_form(review(cfg, kf, resume_csv(cfg, R)))
    assert form is not None
    _results(cfg, P2,
             ("c@blink.sv", 23, "p-20261202-1000-wxyz-1", "paid", "2026-12-02T10:00:00Z"))
    res, page = post_send(cfg, kf, form, Wallet(sent))
    assert res != "redirect" and "resuming would pay them twice" in page
    assert sent == {}


def test_a_resume_goes_when_the_other_run_paid_them_before(app):
    # A weekly payroll: last week's run paid c and d before R tried them.
    cfg, kf = app
    sent = collections.Counter()
    _r_owes_c_and_d(cfg)
    earlier = ("address,amount_sats,memo,id\r\n"
               "c@blink.sv,23,,p-20261124-0900-efgh-1\r\n"
               "d@blink.sv,24,,p-20261124-0900-efgh-2\r\n")
    _results(cfg, earlier,
             ("c@blink.sv", 23, "p-20261124-0900-efgh-1", "paid", "2026-11-24T09:00:00Z"),
             ("d@blink.sv", 24, "p-20261124-0900-efgh-2", "paid", "2026-11-24T09:00:01Z"))
    res, _ = review_then_send(cfg, kf, resume_csv(cfg, R), Wallet(sent))
    assert res == "redirect" and sent == {"c@blink.sv": 1, "d@blink.sv": 1}


def test_a_fix_failed_rows_payout_of_this_run_is_not_a_repeat(app):
    # R paid c twice over two rows; one failed and moved to payout X, which paid
    # it. Resuming R's other c row is R's own payment, not a repeat of X's.
    cfg, kf = app
    pay_twice = ("address,amount_sats,memo,id\r\n"
                 "c@blink.sv,23,,p-20261201-0900-ijkl-1\r\n"
                 "c@blink.sv,23,,p-20261201-0900-ijkl-2\r\n")
    path = _results(cfg, pay_twice,
                    ("c@blink.sv", 23, "p-20261201-0900-ijkl-1", "moved", "2026-12-01T09:00:00Z"),
                    ("c@blink.sv", 23, "p-20261201-0900-ijkl-2", "failed", "2026-12-01T09:00:01Z"))
    recs = list(load_results(path).values())
    recs[0].error = "moved to payout p-20261202-1000-mnop"
    from kesa.csv_io import write_results
    write_results(path, recs)
    fix = ("address,amount_sats,memo,id\r\n"
           "c@blink.sv,23,,p-20261202-1000-mnop-1\r\n")
    _results(cfg, fix,
             ("c@blink.sv", 23, "p-20261202-1000-mnop-1", "paid", "2026-12-02T10:00:00Z"))
    prior = load_results(path)
    assert runs.paid_after(cfg, path, [r.row for r in prior.values()], prior) is None


# --------------------------------------------------------------------------- #
# The resume check's reference time and what it leaves out (third review)     #
# --------------------------------------------------------------------------- #
def test_a_move_or_resume_rewriting_the_file_doesnt_hide_a_later_payment(app):
    # Every row failed before a send (no attempt times); P2 paid c on 2 Dec.
    # Moving d out rewrites R's file: the check still dates R by its payout id.
    from kesa.csv_io import write_results
    cfg, kf = app
    path = _results(cfg, R, *[(f"{x}@blink.sv", 20 + i, f"p-20261201-0900-abcd-{i}", "failed", "")
                              for i, x in enumerate("abcd", 1)])
    _results(cfg, P2, ("c@blink.sv", 23, "p-20261202-1000-wxyz-1", "paid", "2026-12-02T10:00:00Z"))
    recs = list(load_results(path).values())
    recs[3].status, recs[3].error = "moved", "moved to payout p-20261217-2100-qrst"
    write_results(path, recs)
    prior = load_results(path)
    rep = runs.paid_after(cfg, path, [r.row for r in prior.values()], prior)
    assert rep["kind"] == "paid_after" and rep["who"] == ["c@blink.sv"]


def test_a_payment_held_elsewhere_counts_whenever_it_was_made(app):
    # P2 held c before R tried c: it may yet go through, so a resume is refused.
    cfg, kf = app
    _results(cfg, P2, ("c@blink.sv", 23, "p-20261202-1000-wxyz-1", "unknown",
                       "2026-11-30T08:00:00Z"))
    path = _r_owes_c_and_d(cfg)
    prior = load_results(path)
    rep = runs.paid_after(cfg, path, [r.row for r in prior.values()], prior)
    assert rep["kind"] == "paid_after" and rep["who"] == ["c@blink.sv"]


def test_a_fix_payout_of_this_run_leaves_out_only_the_rows_moved_there(app):
    # X is R's Fix failed rows payout (c moved there) but an older version also
    # paid d in it, whom R still owes: d is a repeat, c is not.
    cfg, kf = app
    from kesa.csv_io import write_results
    path = _r_owes_c_and_d(cfg)
    recs = list(load_results(path).values())
    recs[2].status, recs[2].error = "moved", "moved to payout p-20261202-1000-mnop"
    write_results(path, recs)
    x = ("address,amount_sats,memo,id\r\n"
         "c@blink.sv,23,,p-20261202-1000-mnop-1\r\nd@blink.sv,24,,p-20261202-1000-mnop-2\r\n")
    _results(cfg, x, ("c@blink.sv", 23, "p-20261202-1000-mnop-1", "paid", "2026-12-02T10:00:00Z"),
             ("d@blink.sv", 24, "p-20261202-1000-mnop-2", "paid", "2026-12-02T10:00:01Z"))
    prior = load_results(path)
    rep = runs.paid_after(cfg, path, [r.row for r in prior.values()], prior)
    assert rep["kind"] == "paid_after" and rep["who"] == ["d@blink.sv"]


# --------------------------------------------------------------------------- #
# Give up on a row you marked "It didn't go out" (17 Dec 2026)                #
# --------------------------------------------------------------------------- #
def _marked_c(cfg):
    """R holds c, then a person marks it "It didn't go out": failed, not
    movable, resent only by a resume after the wallet is asked."""
    from kesa import held as held_mod
    path = _r_owes_c_and_d(cfg, c_status="unknown")
    held_mod.mark_held_row(path, index=3, row_id="p-20261201-0900-abcd-3",
                           address="c@blink.sv", amount_sats=23,
                           outcome=held_mod.OUTCOME_NOT_SENT)
    rec = load_results(path)["p-20261201-0900-abcd-3"]
    assert rec.status == "failed" and held_mod.user_marked_not_sent(rec.error)
    assert not held_mod.movable(rec.status, rec.error)
    return path


def test_a_marked_row_paid_elsewhere_is_given_up_and_the_rest_resumes(app):
    # The dead end the third review found: an older Kesa paid c in P2 after
    # c was marked. The resume is refused, Fix can't move c - Give up can.
    from kesa import serve
    from kesa.serve import handle_resolve, handle_resolve_get, render_report_page
    cfg, kf = app
    sent = collections.Counter()
    path = _marked_c(cfg)
    _results(cfg, P2, ("c@blink.sv", 23, "p-20261202-1000-wxyz-1", "paid", "2026-12-02T10:00:00Z"))
    page = review(cfg, kf, resume_csv(cfg, R))
    assert "(c@blink.sv) was paid, or may have been" in page
    assert "Give up on it, on the report" in page and send_form(page) is None

    run_id = runs.run_id_for(path)
    report = render_report_page(path, held_run_id=run_id)
    assert f"/resolve/{run_id}/3?as=given-up" in report          # offered for c
    assert f"/resolve/{run_id}/4?as=given-up" not in report      # not for d (failed)
    code, confirm = handle_resolve_get(cfg, run_id, "3", "given-up", PREFS,
                                       RunManager(synchronous=True))
    assert code == 200 and "isn’t held" not in confirm
    form = {"run_id": [run_id], "outcome": ["given-up"], "row": ["3"], "amount": ["23"],
            "row_id": ["p-20261201-0900-abcd-3"], "address": ["c@blink.sv"],
            "confirm": [serve._RESOLVE_CONFIRM_VALUE], "password": [PW]}
    res, _ = handle_resolve(form, cfg, kf, PREFS, RunManager(synchronous=True),
                            password_check=lambda pw, kf: True)
    assert res == "redirect"
    assert load_results(path)["p-20261201-0900-abcd-3"].status == "given-up"

    # The rest of R resumes: d is paid, c never again.
    res, _ = review_then_send(cfg, kf, resume_csv(cfg, R), Wallet(sent))
    assert res == "redirect" and sent == {"d@blink.sv": 1}


def test_give_up_still_refuses_a_row_nobody_marked(app):
    # A failed row the wallet refused is no case for Give up (resume or move it);
    # and a marked row still takes only Give up, not "It went out".
    from kesa import held as held_mod
    cfg, kf = app
    path = _marked_c(cfg)
    with pytest.raises(held_mod.HeldError):
        held_mod.mark_held_row(path, index=4, row_id="p-20261201-0900-abcd-4",
                               address="d@blink.sv", amount_sats=24,
                               outcome=held_mod.OUTCOME_GIVEN_UP)
    with pytest.raises(held_mod.HeldError):
        held_mod.mark_held_row(path, index=3, row_id="p-20261201-0900-abcd-3",
                               address="c@blink.sv", amount_sats=23,
                               outcome=held_mod.OUTCOME_SENT)
    assert {r.status for r in load_results(path).values()} == {"paid", "failed"}
