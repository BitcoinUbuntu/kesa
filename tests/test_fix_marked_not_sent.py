""""Fix failed rows" never moves a row a person marked "It didn't go out".

Such a row is ``failed`` but the wallet never confirmed it: its payment may
still be on its way. A resume of its own payout asks the wallet first (runner
``_confirm_not_sent``); a new payout would pay it with a fresh invoice and no
wallet check - twice, if the first payment lands. So the Fix page, its links
and ``held.move_rows`` all leave it out, and only a definite failure moves.
A resume asks the wallet first. Once that check has released the row (the
wallet confirmed it never went out, or the 30-day limit has passed), the mark
has done its job: if the row's address lookup then fails, it is skipped like
any row, and can be moved. A marked row excluded before any check (Check
addresses on Review) keeps its mark.
Mock backends only: no network, no real key, nothing really sent.
"""
from __future__ import annotations

import collections

import pytest

from kesa import held as held_mod
from kesa import runs
from kesa import runner
from kesa.csv_io import load_results, read_payouts
from kesa.drafts import load_draft
from kesa.models import STATUS_MOVED, Outcome, ResolveResult, WalletStatus
from kesa.serve import RunManager, handle_fix_get, handle_send
from test_double_pay_hunt import _Wallet
from test_round4a import (_PID, _backdate, _canon, _checked_review, _connect, _fix,
                          _fresh_review, _send_form_of, _write,
                          client)  # noqa: F401  (client is a fixture)

H = "c" * 64
MARKED = "marked not sent after wallet check 2026-11-26 10:05 UTC (was sending)"
PAYOUT = _canon(("a@blink.sv", 21, "first", f"{_PID}-1"),
                ("b@blink.sv", 22, "second", f"{_PID}-2"),
                ("c@blink.sv", 23, "third", f"{_PID}-3"))
HEADER = ("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error,"
          "payment_hash,invoice_expires_at,attempted_at\r\n")
PAID = f"a@blink.sv,21,first,{_PID}-1,paid,tx-a,0,2026-11-26T09:00:00Z,,,,\r\n"
MARKED_ROW = (f"b@blink.sv,22,second,{_PID}-2,failed,,,,{MARKED},{H},,"
              "2026-11-26T10:00:00Z\r\n")
DEFINITE = f"c@blink.sv,23,third,{_PID}-3,failed,,,,no route,,,\r\n"
PAID_C = f"c@blink.sv,23,third,{_PID}-3,paid,tx-c,0,2026-11-26T09:00:00Z,,,,\r\n"
B = (2, f"{_PID}-2", "b@blink.sv", 22)
C = (3, f"{_PID}-3", "c@blink.sv", 23)


def _write_run(cfg, *rows):
    rp = runs.results_path_for_payout(cfg, PAYOUT)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_bytes((HEADER + "".join(rows)).encode("utf-8"))
    _backdate(rp)
    return rp, rp.name[len("kesa-run-"):-len(".results.csv")]


def _run(tmp_path, *rows):
    cfg, kf = _connect(tmp_path)
    rp, rid = _write_run(cfg, *rows)
    return cfg, kf, rp, rid


def _no_drafts(cfg):
    d = cfg.parent / "drafts"
    return not d.exists() or not any(d.glob("p-*.json"))


# --------------------------------------------------------------------------- #
def test_movable_only_for_a_definite_failure():
    assert held_mod.movable("failed", "no route")             # the wallet said failed
    assert held_mod.movable("skipped", "unresolvable address")
    assert held_mod.movable("", "")                           # never reached (17 Dec 2026)
    assert not held_mod.movable("failed", MARKED)             # a person said so: no,
    for status in ("paid", "unknown", "sending", STATUS_MOVED):  # hash or not
        assert not held_mod.movable(status, "")


def test_the_fix_page_leaves_out_a_marked_row(tmp_path):
    cfg, _, _, rid = _run(tmp_path, PAID, MARKED_ROW, DEFINITE)
    status, page = handle_fix_get(cfg, rid, {}, RunManager(synchronous=True))
    assert status == 200 and "<h1>Fix failed rows</h1>" in page
    assert "c@blink.sv" in page and "b@blink.sv" not in page


def test_a_crafted_move_of_a_marked_row_is_refused_and_nothing_changes(tmp_path):
    cfg, _, rp, rid = _run(tmp_path, PAID, MARKED_ROW, DEFINITE)
    before = rp.read_bytes()
    with pytest.raises(held_mod.HeldError) as exc:
        held_mod.move_rows(rp, [B], payout_id="p-20261127-0900-zzzz")
    assert "It didn't go out" in str(exc.value) and "resume this payout" in str(exc.value)
    assert "Nothing changed." in str(exc.value)
    with pytest.raises(held_mod.HeldError):           # all or nothing: with C too
        held_mod.move_rows(rp, [C, B], payout_id="p-20261127-0900-zzzz")
    assert rp.read_bytes() == before
    status, page = _fix(cfg, rid, rows=[B])            # the same, posted to /fix
    assert status == 200 and "Nothing changed." in page
    assert rp.read_bytes() == before and _no_drafts(cfg)


def test_a_definite_failure_still_moves(tmp_path):
    cfg, _, rp, rid = _run(tmp_path, PAID, MARKED_ROW, DEFINITE)
    r, where = _fix(cfg, rid, rows=[C])
    assert r == "redirect"
    st = {k: v.status for k, v in load_results(rp).items()}
    assert st[f"{_PID}-3"] == STATUS_MOVED and st[f"{_PID}-2"] == "failed"
    roster = load_draft(cfg, where.split("=", 1)[1]).builder["roster"]
    assert "c@blink.sv" in roster and "b@blink.sv" not in roster


def test_a_marked_row_with_no_hash_is_not_moved_either(tmp_path):
    # An older results file: no hash to look the payment up by. The mark is
    # still a person's word, not the wallet's: its payment may be on its way.
    no_hash = f"b@blink.sv,22,second,{_PID}-2,failed,,,,{MARKED},,,\r\n"
    cfg, _, rp, rid = _run(tmp_path, PAID, no_hash, PAID_C)
    before = rp.read_bytes()
    _, page = handle_fix_get(cfg, rid, {}, RunManager(synchronous=True))
    assert "b@blink.sv" not in page and "Resume this payout instead" in page
    status, page = _fix(cfg, rid, rows=[B])
    assert status == 200 and "Nothing changed." in page
    assert rp.read_bytes() == before and _no_drafts(cfg)
    with pytest.raises(held_mod.HeldError):
        held_mod.move_rows(rp, [B], payout_id="p-20261127-0900-zzzz")


def test_only_marked_rows_left_says_why_and_offers_no_fix(client):  # noqa: F811
    cfg, kf = client.cfg, client.kf
    _, rid = _write_run(cfg, PAID, MARKED_ROW, PAID_C)
    _, page = handle_fix_get(cfg, rid, {}, RunManager(synchronous=True))
    assert "No failed rows in this run." not in page
    assert "Resume this payout instead" in page and "go out" in page
    review = _fresh_review(cfg, kf, PAYOUT)
    assert "<h1>Review and send</h1>" in review
    assert f'href="/fix/{rid}"' not in review           # Review: no Fix link
    report = client.get(f"/report/{rid}")
    assert f'href="/fix/{rid}"' not in report           # Report: no Fix link
    assert "Resume this run" in report                  # the safe way: resume


def test_the_fix_links_still_show_for_a_definite_failure(client):  # noqa: F811
    cfg, kf = client.cfg, client.kf
    _, rid = _write_run(cfg, PAID, MARKED_ROW, DEFINITE)
    link = f'<a href="/fix/{rid}">Fix failed rows</a>'
    assert link in _fresh_review(cfg, kf, PAYOUT)
    assert link in client.get(f"/report/{rid}")


# --------------------------------------------------------------------------- #
# A failed address check during a resume must not wipe the mark.              #
# --------------------------------------------------------------------------- #
PENDING = WalletStatus(outcome=Outcome.UNKNOWN, detail="Still pending in Blink.")
NO_RECORD = WalletStatus(outcome=Outcome.UNKNOWN, detail="none", not_found=True)


def _record(rp, rid):
    r = load_results(rp)[rid]
    return r.status, r.error, r.payment_hash


def test_an_address_that_fails_after_the_wallet_check_can_then_be_moved(tmp_path):
    cfg, _, rp, rid = _run(tmp_path, PAID, MARKED_ROW, DEFINITE)
    rows = read_payouts(_write(tmp_path, PAYOUT, "p.csv"))
    paid = collections.Counter()
    down = {a: ResolveResult(ok=False, detail="timeout") for a in ("b@blink.sv", "c@blink.sv")}
    # The wallet is asked first (no record: Blink's is complete, so "send"),
    # then b's lookup, just before its invoice, fails.
    be = _Wallet(paid, NO_RECORD, resolves=down)
    runner.run(rows, be, rp, fee_buffer=0, confirm=True, report=False)
    status, error, _h = _record(rp, f"{_PID}-2")
    assert status == "skipped" and not held_mod.user_marked_not_sent(error)
    assert load_results(rp)[f"{_PID}-3"].status == "skipped"      # a definite one: as before
    assert not paid and be.asked == [H]
    _, page = handle_fix_get(cfg, rid, {}, RunManager(synchronous=True))
    assert "b@blink.sv" in page and "c@blink.sv" in page          # the way out
    r, _ = _fix(cfg, rid, rows=[B])
    assert r == "redirect" and load_results(rp)[f"{_PID}-2"].status == STATUS_MOVED


def test_a_pending_payment_is_held_before_its_address_is_looked_up(tmp_path):
    # The wallet check (read-only, no payee asked) comes before the row's
    # lookup: the wallet shows b's payment pending, so b is held and its
    # payee's server is never asked anything.
    cfg, _, rp, rid = _run(tmp_path, PAID, MARKED_ROW, DEFINITE)
    rows = read_payouts(_write(tmp_path, PAYOUT, "p.csv"))
    paid = collections.Counter()
    looked = []

    class Looks(_Wallet):
        def resolve(self, address):
            looked.append(address)
            return super().resolve(address)
    be = Looks(paid, PENDING)
    runner.run(rows, be, rp, fee_buffer=0, confirm=True, report=False)
    assert be.asked == [H] and "b@blink.sv" not in looked
    assert load_results(rp)[f"{_PID}-2"].status == "unknown"      # held, not resent
    assert paid == {"c@blink.sv": 1} and looked == ["c@blink.sv"]


def test_check_addresses_on_review_leaves_a_marked_row_to_the_wallet_check(tmp_path,
                                                                         monkeypatch):
    # Check addresses found b's address failing, but b is marked: it is not
    # excluded (that would keep the mark with no check, Review after Review).
    # The send asks the wallet first, which shows it pending: held.
    cfg, kf, rp, rid = _run(tmp_path, PAID, MARKED_ROW, DEFINITE)
    page = _checked_review(cfg, kf, PAYOUT, monkeypatch, bad=("b@blink.sv",))
    assert "All addresses valid" not in page
    assert "1 of 3 addresses failed." in page and "checked with your wallet first" in page
    paid = collections.Counter()
    be = _Wallet(paid, PENDING)
    r, _ = handle_send(_send_form_of(page), cfg, kf, {"fee_buffer": 0},
                       RunManager(synchronous=True), backend_builder=lambda *a, **k: be)
    assert r == "redirect"
    assert load_results(rp)[f"{_PID}-2"].status == "unknown"      # held, not resent
    assert paid == {"c@blink.sv": 1} and be.asked == [H]
    _, fix = handle_fix_get(cfg, rid, {}, RunManager(synchronous=True))
    assert "b@blink.sv" not in fix
