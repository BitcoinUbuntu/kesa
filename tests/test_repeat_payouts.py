"""Repeat payouts: builder payout ids (A), "Pay these people again" for a fully
paid payout (B), no confirm form when there is nothing to send (C), and a report
that reads as a payroll record (payout id + paid date).

The money path (handle_send, RunManager, the runner)
is unchanged by this work; these tests drive it as-is. Every send goes through a
MOCK backend (conftest.FakeBackend or a tripwire). ZERO real sends.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from html import unescape

import pytest

from kesa import runs  # noqa: E402
from kesa import timefmt  # noqa: E402
from conftest import FakeBackend, reviewed

import kesa.serve as serve_mod
from kesa.csv_io import ResultRecord, load_results
from kesa.models import Outcome, PayResult, PayoutRow
from kesa.planner import build_plan
from kesa.report import render_report
from kesa.serve import (HOST, RunManager, _rows_from_csv_text, build_payout_from_form, build_server,
                        handle_review, handle_send,
                        payout_rows_to_csv, render_report_page, restamp_payout)
from kesa.split import (PayoutLine, new_payout_id, payout_id_of, stamp_payout_id,
                        unstamp_row_id)

_ROSTER = ("name,address,amount_sats\n"
           "Alice,a@blink.sv,21\n"
           "Bob,b@blink.sv,21\n"
           "Carol,c@blink.sv,21\n")

# An un-stamped payout with its own ids (an imported CSV).
_PAYOUT = ("address,amount_sats,memo,id\n"
           "a@blink.sv,21,first,r1\n"
           "b@blink.sv,50,second,r2\n"
           "c@blink.sv,100,third,r3\n")

_KEY = "blink_secret_key_never_logged_REPEAT"
_PID_RE = r"p-\d{8}-\d{4}-[a-z0-9]{4}"


def _form(**kw):
    return {k: [v] for k, v in kw.items()}


def _connect(tmp_path, password="pw"):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    _, res = serve_mod.handle_setup(
        {"api_key": _KEY, "wallet_id": "w1", "backend": "blink",
         "api_url": "https://api.blink.sv/graphql", "password": password}, cfg, kf)
    assert res["ok"] is True
    return cfg, kf


class _NowBackend(FakeBackend):
    """FakeBackend whose successes settle "now"."""

    def pay(self, address, amount_sats, memo="", known_tx_ids=frozenset()):
        res = super().pay(address, amount_sats, memo, known_tx_ids)
        if res.outcome is Outcome.SUCCESS and address not in self._pays:
            res.settled_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return res


def _send(cfg, kf, csv_text, *, backend=None, builder=None):
    """Drive the UNCHANGED money route exactly as the review form does."""
    be = backend if backend is not None else _NowBackend()
    mgr = RunManager(synchronous=True)
    result, page = handle_send(
        reviewed(_form(payout_csv=csv_text, password="pw", confirm="send"), cfg),
        cfg, kf, {"fee_buffer": 0}, mgr,
        backend_builder=builder or (lambda *a, **k: be))
    return result, page, be, mgr


def _review(cfg, kf, csv_text):
    status, page = handle_review(_form(payout_csv=csv_text), cfg, kf, {"fee_buffer": 0})
    assert status == 200
    return page


def _forms(page, action):
    """Every <form ... action=ACTION> on a page, as {field: value} dicts."""
    out = []
    pat = rf'<form method="post" action="{re.escape(action)}"[^>]*>(.*?)</form>'
    for m in re.finditer(pat, page, re.S):
        body = m.group(1)
        fields = dict((n, unescape(v)) for n, v in re.findall(
            r'<input type="hidden" name="([^"]+)" value="([^"]*)"', body))
        t = re.search(r'<textarea name="payout_csv" hidden>(.*?)</textarea>', body, re.S)
        if t:
            fields["payout_csv"] = unescape(t.group(1))
        out.append(fields)
    return out


def _runs(tmp_path):
    """The runs/ folder beside the test config (made, for hand-written files)."""
    d = tmp_path / "runs"
    d.mkdir(exist_ok=True)
    return d


def _build(roster=_ROSTER, **kw):
    return build_payout_from_form(_form(roster=roster, mode="payroll"), {}, **kw)


def _ids(csv_text):
    return [r.row_id for r in _rows_from_csv_text(csv_text)]


# =========================================================================== #
# A. The builder stamps a unique payout id.                                   #
# =========================================================================== #
def test_new_payout_id_format():
    pid = new_payout_id(datetime(2026, 11, 25, 16, 35, tzinfo=timezone.utc))
    assert re.fullmatch(r"p-20261125-1635-[a-z0-9]{4}", pid)
    assert len({new_payout_id() for _ in range(50)}) > 1      # random part varies


def test_stamp_uses_roster_id_or_position():
    lines = [PayoutLine("a@x.io", 1, row_id="alice"), PayoutLine("b@x.io", 2)]
    out = stamp_payout_id(lines, "p-20261125-1635-ab2c")
    assert [l.row_id for l in out] == ["p-20261125-1635-ab2c-alice",
                                      "p-20261125-1635-ab2c-2"]
    assert [l.row_id for l in lines] == ["alice", ""]         # input untouched


def test_stamp_falls_back_to_positions_on_a_collision():
    # A roster id "2" beside an id-less second row would collide.
    lines = [PayoutLine("a@x.io", 1, row_id="2"), PayoutLine("b@x.io", 2)]
    out = stamp_payout_id(lines, "p-20261125-1635-ab2c")
    assert [l.row_id for l in out] == ["p-20261125-1635-ab2c-1",
                                      "p-20261125-1635-ab2c-2"]


def test_stamp_rejects_a_malformed_payout_id():
    with pytest.raises(ValueError):
        stamp_payout_id([PayoutLine("a@x.io", 1)], "../../evil")


def test_payout_id_of():
    pid = "p-20261125-1635-ab2c"
    assert payout_id_of([f"{pid}-1", f"{pid}-bob"]) == pid
    assert payout_id_of([f"{pid}-1", "r2"]) is None              # not every row
    assert payout_id_of([pid]) is None                          # needs a suffix
    assert payout_id_of(["r1", "r2"]) is None
    assert payout_id_of(['p-20261125-1635-ab2"-1']) is None     # unsafe char
    assert payout_id_of([]) is None


def test_unstamp_row_id():
    assert unstamp_row_id("p-20261125-1635-ab2c-7") == "7"
    assert unstamp_row_id("p-20261125-1635-ab2c-r1") == "r1"
    assert unstamp_row_id("r1") == "r1"
    assert unstamp_row_id("") == ""


def test_two_builds_of_the_same_roster_are_distinct_jobs(tmp_path):
    cfg = tmp_path / "kesa.toml"
    lines1, csv1 = _build()
    lines2, csv2 = _build()
    assert csv1 != csv2
    pid1, pid2 = payout_id_of(_ids(csv1)), payout_id_of(_ids(csv2))
    assert pid1 and pid2 and pid1 != pid2
    assert runs.results_path_for_payout(cfg, csv1) != runs.results_path_for_payout(cfg, csv2)
    assert [l.row_id for l in lines1] == [f"{pid1}-1", f"{pid1}-2", f"{pid1}-3"]


def test_second_build_is_not_reviewed_as_a_resume(tmp_path):
    # The dogfood bug: building the same payroll twice resumed the first run.
    cfg, kf = _connect(tmp_path)
    _, csv1 = _build()
    _send(cfg, kf, csv1)
    _, csv2 = _build()
    page = _review(cfg, kf, csv2)
    assert "Resuming" not in page and "Already paid" not in page
    assert len(_forms(page, "/send")) == 1 and "Send 3 payments," in page
    r, _, be, _ = _send(cfg, kf, csv2)
    assert r == "redirect" and len(be.pay_calls) == 3


def test_stamped_ids_are_the_resume_keys(tmp_path):
    cfg, kf = _connect(tmp_path)
    _, csv_text = _build(payout_id="p-20261125-1635-ab2c")
    be = FakeBackend(pays={"b@blink.sv": PayResult(outcome=Outcome.FAILURE, error="x")})
    _send(cfg, kf, csv_text, backend=be)
    loaded = load_results(runs.results_path_for_payout(cfg, csv_text))
    assert set(loaded) == {"p-20261125-1635-ab2c-1", "p-20261125-1635-ab2c-2",
                           "p-20261125-1635-ab2c-3"}
    assert loaded["p-20261125-1635-ab2c-2"].status == "failed"


def test_stamped_ids_keep_per_address_aggregation():
    roster = "address,amount_sats\na@blink.sv,10\na@blink.sv,15\nb@blink.sv,5\n"
    _, csv_text = _build(roster=roster)
    plan = build_plan(_rows_from_csv_text(csv_text), backend=None, resolve=False)
    assert plan.per_address_totals() == {"a@blink.sv": 25, "b@blink.sv": 5}
    assert len(plan.to_pay) == 3                               # each row paid once


def test_built_csv_is_canonical_so_the_download_is_byte_identical():
    # A memo template with stray whitespace: the reader strips it, so the built
    # text must already be what /build/download would hand back.
    lines, csv_text = build_payout_from_form(
        _form(roster=_ROSTER, mode="payroll", memo_template="  Nov pay  "), {})
    assert payout_rows_to_csv(_rows_from_csv_text(csv_text)) == csv_text
    assert [l.memo for l in lines] == ["Nov pay"] * 3          # what is shown == file


def test_resubmitting_the_downloaded_file_resumes(tmp_path):
    cfg, kf = _connect(tmp_path)
    _, csv_text = _build()
    be = FakeBackend(pays={"b@blink.sv": PayResult(outcome=Outcome.FAILURE, error="x")})
    _send(cfg, kf, csv_text, backend=be)
    downloaded = payout_rows_to_csv(_rows_from_csv_text(csv_text))  # /build/download
    page = _review(cfg, kf, downloaded)
    assert "Resuming" in page and "Send 1 payment," in page
    _, _, be2, _ = _send(cfg, kf, downloaded)
    assert [c["address"] for c in be2.pay_calls] == ["b@blink.sv"]


# =========================================================================== #
# B. A fully paid payout: "Already paid" + "Pay these people again".     #
# =========================================================================== #
def test_fully_paid_review_offers_only_a_new_payout(tmp_path):
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    page = _review(cfg, kf, _PAYOUT)
    assert re.search(r"<b>Already paid</b> \d{1,2} [A-Z][a-z]{2} \d{4}, \d\d:\d\d \(UTC", page)
    rid = runs.run_id_for(runs.results_path_for_payout(cfg, _PAYOUT))
    assert f'href="/report/{rid}"' in page
    (form,) = _forms(page, "/review")
    assert form["new_payout"] == "1" and form["payout_csv"] == _PAYOUT
    assert "Pay these people again" in page
    assert 'action="/send"' not in page                     # C: no confirm form
    assert "Send 0 payments" not in page and 'type="password"' not in page


def test_new_payout_from_a_paid_one_is_a_fresh_stamped_csv(tmp_path):
    cfg, kf = _connect(tmp_path)
    _, csv1 = _build()
    _send(cfg, kf, csv1)
    status, page = handle_review(_form(payout_csv=csv1, new_payout="1"), cfg, kf,
                                 {"fee_buffer": 0})
    assert status == 200 and "<h1>Review and send</h1>" in page
    (send_form,) = _forms(page, "/send")
    csv2 = send_form["payout_csv"]
    assert csv2 != csv1
    pid1, pid2 = payout_id_of(_ids(csv1)), payout_id_of(_ids(csv2))
    assert pid2 and pid2 != pid1
    assert _ids(csv2) == [f"{pid2}-1", f"{pid2}-2", f"{pid2}-3"]   # stamp replaced
    old = [(r.address, r.amount_sats, r.memo) for r in _rows_from_csv_text(csv1)]
    new = [(r.address, r.amount_sats, r.memo) for r in _rows_from_csv_text(csv2)]
    assert old == new
    # Review offers the download of the new CSV and makes no network call.
    (dl,) = _forms(page, "/build/download")
    assert dl["payout_csv"] == csv2
    assert 'name="new_payout"' not in page                   # no repeat loop


def test_new_payout_keeps_imported_ids_under_the_new_stamp():
    rows = _rows_from_csv_text(_PAYOUT)
    csv2 = restamp_payout(rows, "p-20261125-1700-zz22")
    assert _ids(csv2) == ["p-20261125-1700-zz22-r1", "p-20261125-1700-zz22-r2",
                          "p-20261125-1700-zz22-r3"]
    csv3 = restamp_payout(_rows_from_csv_text(csv2), "p-20261126-0900-yy33")
    assert _ids(csv3) == ["p-20261126-0900-yy33-r1", "p-20261126-0900-yy33-r2",
                          "p-20261126-0900-yy33-r3"]
    idless = restamp_payout(_rows_from_csv_text("address,amount_sats\na@x.io,1\nb@x.io,2\n"),
                            "p-20261125-1700-zz22")
    assert _ids(idless) == ["p-20261125-1700-zz22-1", "p-20261125-1700-zz22-2"]


def test_new_payout_is_an_ordinary_new_send(tmp_path):
    # The whole repeat flow through the UNCHANGED money route: the new CSV is a
    # new job with its own results file; the paid run is never touched.
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    rp1 = runs.results_path_for_payout(cfg, _PAYOUT)
    before = rp1.read_text(encoding="utf-8")
    _, page = handle_review(_form(payout_csv=_PAYOUT, new_payout="1"), cfg, kf, {})
    csv2 = _forms(page, "/send")[0]["payout_csv"]
    page = _review(cfg, kf, csv2)
    # Repeating a finished payout is the user's call: no warning at all.
    assert "Unfinished" not in page
    assert "Already paid" not in page and "Resuming" not in page
    assert len(_forms(page, "/send")) == 1                    # normal confirm form
    r, _, be, mgr = _send(cfg, kf, csv2)
    assert r == "redirect" and mgr.state == "done" and len(be.pay_calls) == 3
    assert rp1.read_text(encoding="utf-8") == before
    assert all(v.status == "paid"
               for v in load_results(runs.results_path_for_payout(cfg, csv2)).values())


def test_resending_the_paid_csv_still_just_resumes(tmp_path):
    # Unchanged behaviour of the money route: the same CSV never pays twice.
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    r, _, be, mgr = _send(cfg, kf, _PAYOUT)
    assert be.pay_calls == [] and mgr.summary.already_paid == 3


def test_incomplete_payout_never_offers_a_new_payout(tmp_path):
    cfg, kf = _connect(tmp_path)
    be = FakeBackend(pays={"b@blink.sv": PayResult(outcome=Outcome.FAILURE, error="x")})
    _send(cfg, kf, _PAYOUT, backend=be)
    page = _review(cfg, kf, _PAYOUT)
    assert "Pay these people again" not in page and "Already paid" not in page
    assert not [f for f in _forms(page, "/review") if "new_payout" in f]
    assert len(_forms(page, "/send")) == 1 and "Send 1 payment," in page   # resume only


@pytest.mark.parametrize("status", ["unknown", "sending"])
def test_held_rows_block_a_new_payout_and_show_no_confirm(tmp_path, status):
    cfg, kf = _connect(tmp_path)
    _runs(tmp_path)
    runs.results_path_for_payout(cfg, _PAYOUT).write_text(
        "address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
        "a@blink.sv,21,first,r1,paid,tx1,0,2026-11-25T14:35:00Z,\n"
        f"b@blink.sv,50,second,r2,{status},,,,\n"
        "c@blink.sv,100,third,r3,paid,tx3,0,2026-11-25T14:35:01Z,\n", encoding="utf-8")
    page = _review(cfg, kf, _PAYOUT)
    assert "Nothing to send." in page and "1 held" in page and "2 paid" in page
    assert "Pay these people again" not in page
    assert not [f for f in _forms(page, "/review") if "new_payout" in f]
    assert _forms(page, "/send") == []
    rid = runs.run_id_for(runs.results_path_for_payout(cfg, _PAYOUT))
    assert f'href="/report/{rid}"' in page


def test_failed_only_rows_are_retried_not_offered_as_new(tmp_path):
    cfg, kf = _connect(tmp_path)
    be = FakeBackend(pays={a: PayResult(outcome=Outcome.FAILURE, error="x")
                           for a in ("a@blink.sv", "b@blink.sv", "c@blink.sv")})
    _send(cfg, kf, _PAYOUT, backend=be)
    page = _review(cfg, kf, _PAYOUT)
    assert "Pay these people again" not in page and "Send 3 payments," in page


def test_new_payout_flag_on_an_unpaid_csv_is_refused(tmp_path):
    # /review never sends; a crafted new_payout on a CSV with no fully paid
    # run is refused (can_pay_again), and no run file is written.
    cfg, kf = _connect(tmp_path)
    status, page = handle_review(_form(payout_csv=_PAYOUT, new_payout="1"), cfg, kf, {})
    assert status == 400 and 'action="/send"' not in page
    assert not list(tmp_path.rglob("kesa-run-*"))


# --------------------------------------------------------------------------- #
# The unfinished-run guard. Kesa only speaks up when an earlier run of these  #
# people is unfinished or unknown; a finished run is never mentioned.          #
# --------------------------------------------------------------------------- #
def test_rebuilding_a_finished_payout_says_so_without_blocking(tmp_path):
    # Sending the same batch again (even the same day, even five times) is the
    # user's call: one line says who was paid before, no extra step.
    cfg, kf = _connect(tmp_path)
    _, csv1 = _build()
    _send(cfg, kf, csv1)
    for _ in range(3):
        _, again = _build()                                   # new id, same people
        page = _review(cfg, kf, again)
        assert re.search(r"3 of these were paid in a run from \d{1,2} [A-Z][a-z]{2} \d{4}, \d\d:\d\d \(UTC", page)
        assert "Unfinished" not in page and "<details" not in page
        assert len(_forms(page, "/send")) == 1
        _send(cfg, kf, again)


def test_rebuild_after_a_partial_run_points_back_to_resume(tmp_path):
    # Review finding: rebuilding to "retry" a partly paid run is a NEW job that
    # would pay the already-paid rows again. Review says so, offers to resume
    # the original, and offers no send: finish that run first.
    cfg, kf = _connect(tmp_path)
    _, csv1 = _build()
    be = FakeBackend(pays={"a@blink.sv": PayResult(outcome=Outcome.FAILURE, error="x")})
    _send(cfg, kf, csv1, backend=be)                          # only 2 of 3 paid
    _, csv2 = _build()
    page = _review(cfg, kf, csv2)
    assert "Unfinished run with these rows" in page and "2 paid, 1 not paid" in page
    rid1 = runs.run_id_for(runs.results_path_for_payout(cfg, csv1))
    assert f'href="/report/{rid1}"' in page
    # (Review's own "Check addresses" form posts to /review too; it is read-only.)
    (resume,) = [f for f in _forms(page, "/review") if "resolve" not in f]
    assert resume["payout_csv"] == csv1                       # the original job
    assert 'action="/send"' not in page
    # Resuming it pays only the failed row.
    assert "Resuming" in _review(cfg, kf, resume["payout_csv"])
    _, _, be2, _ = _send(cfg, kf, resume["payout_csv"])
    assert [c["address"] for c in be2.pay_calls] == ["a@blink.sv"]
    # Now that run is complete, the rebuild is an ordinary new payout.
    page = _review(cfg, kf, csv2)
    assert "Unfinished run" not in page
    assert "<details" not in page and len(_forms(page, "/send")) == 1


def test_rebuild_after_an_interrupted_run_shows_held_rows(tmp_path):
    # The audit scenario: the app died mid-batch (a row left 'sending').
    cfg, kf = _connect(tmp_path)
    _, csv1 = _build(payout_id="p-20261125-1635-ab2c")
    rp1 = runs.results_path_for_payout(cfg, csv1)
    _runs(tmp_path)
    rp1.write_text(
        "address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
        "a@blink.sv,21,,p-20261125-1635-ab2c-1,paid,tx1,0,2026-11-25T14:35:00Z,\n"
        "b@blink.sv,21,,p-20261125-1635-ab2c-2,sending,,,,\n"
        "c@blink.sv,21,,p-20261125-1635-ab2c-3,,,,,\n", encoding="utf-8")
    _, csv2 = _build()
    page = _review(cfg, kf, csv2)
    assert "Unfinished run with these rows" in page
    assert "1 paid, 1 held, 1 not paid" in page
    # The same payout as csv1 (its run file was written before names were kept).
    (resume,) = [f["payout_csv"] for f in _forms(page, "/review") if "resolve" not in f]
    assert runs.payout_identity(resume) == runs.payout_identity(csv1)
    assert 'action="/send"' not in page


def test_partial_overlap_with_a_finished_run_is_mentioned(tmp_path):
    # Paying some of the same people again after a FINISHED run is normal (the
    # same merchants, another reason): one line, a plain send form.
    cfg, kf = _connect(tmp_path)
    _, csv1 = _build()
    _send(cfg, kf, csv1)
    _, csv2 = _build(roster=_ROSTER + "Dan,d@blink.sv,21\n")
    page = _review(cfg, kf, csv2)
    assert re.search(r"3 of these were paid in a run from \d{1,2} [A-Z][a-z]{2} \d{4}, \d\d:\d\d \(UTC", page)
    assert "Unfinished" not in page and "<details" not in page
    assert len(_forms(page, "/send")) == 1


def test_a_changed_roster_over_an_unfinished_run_waits_for_it(tmp_path):
    # A roster changed (one more person) and rebuilt while the run with
    # everyone else in it is unfinished: finish that run first.
    cfg, kf = _connect(tmp_path)
    _, csv1 = _build()
    be = _NowBackend(pays={"c@blink.sv": PayResult(outcome=Outcome.FAILURE, error="x")})
    _send(cfg, kf, csv1, backend=be)                          # 2 of 3 paid
    _, csv2 = _build(roster=_ROSTER + "Dan,d@blink.sv,21\n")
    page = _review(cfg, kf, csv2)
    assert re.search(r"Unfinished run with these rows from \d{1,2} [A-Z][a-z]{2} \d{4}, \d\d:\d\d \(UTC", page)
    assert "Finish that run first." in page and 'action="/send"' not in page
    assert f'href="/report/{runs.run_id_for(runs.results_path_for_payout(cfg, csv1))}"' in page
    # Without one of the people it paid, it's still refused while it holds
    # someone that run owes (Carol): resuming the run would pay her again
    # (audit, 17 Dec 2026).
    _, csv4 = _build(roster="name,address,amount_sats\nAlice,a@blink.sv,21\n"
                            "Carol,c@blink.sv,21\nDan,d@blink.sv,21\n")
    page = _review(cfg, kf, csv4)
    assert (re.search(r"Of these, 1 is still owed in an unfinished run from \d{1,2} [A-Z][a-z]{2} \d{4}, \d\d:\d\d \(UTC", page)
            and "Resume that run to pay what it owes" in page)
    assert len(_forms(page, "/send")) == 0
    # Singular wording.
    _, csv3 = _build(roster="name,address,amount_sats\nAlice,a@blink.sv,21\n"
                            "Erin,e@blink.sv,21\n")
    assert "1 of these was paid in a run from" in _review(cfg, kf, csv3)


def _age(path, hours):
    t = time.time() - hours * 3600
    os.utime(path, (t, t))


def test_weekly_payroll_is_mentioned_never_gated(tmp_path):
    # Same people, same amounts, a week apart: last week's fully paid run is
    # one line on Review, never an extra step - for a rebuild and for "Make a
    # new payout".
    cfg, kf = _connect(tmp_path)
    _, last_week = _build()
    _send(cfg, kf, last_week)
    _age(runs.results_path_for_payout(cfg, last_week), 7 * 24 - 1)   # just under a week
    _, this_week = _build()
    page = _review(cfg, kf, this_week)
    assert "3 of these were paid in a run from" in page and "<details" not in page
    assert len(_forms(page, "/send")) == 1
    _, page = handle_review(_form(payout_csv=last_week, new_payout="1"), cfg, kf, {})
    remade = _forms(page, "/send")[0]["payout_csv"]
    page = _review(cfg, kf, remade)
    assert "3 of these were paid in a run from" in page and "<details" not in page


def test_last_weeks_unresolved_held_row_still_guards_this_week(tmp_path):
    # Weekly payroll where last week left a held row nobody checked: this
    # week's identical rebuild can't be sent until last week's run is
    # finished (at any age).
    cfg, kf = _connect(tmp_path)
    _, last_week = _build()
    be = FakeBackend(pays={"b@blink.sv": PayResult(outcome=Outcome.UNKNOWN, error="t")})
    _send(cfg, kf, last_week, backend=be)
    rp = runs.results_path_for_payout(cfg, last_week)
    _age(rp, 6 * 24)
    _, this_week = _build()
    page = _review(cfg, kf, this_week)
    assert "Unfinished run with these rows" in page and "1 held" in page
    assert 'action="/send"' not in page
    _age(rp, 60 * 24)                                         # two months on
    page = _review(cfg, kf, this_week)
    assert "Unfinished run with these rows" in page and 'action="/send"' not in page


def test_any_results_file_in_runs_counts(tmp_path):
    # Any *.results.csv in runs/ is scanned, whatever its name (e.g. a CLI run
    # deliberately written there with --out runs/...).
    cfg, kf = _connect(tmp_path)
    (_runs(tmp_path) / "payroll-nov.results.csv").write_text(
        "address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
        "a@blink.sv,21,,,paid,tx1,0,2026-11-25T14:35:00Z,\n"
        "b@blink.sv,21,,,unknown,,,,timeout\n"
        "c@blink.sv,21,,,paid,tx3,0,2026-11-25T14:35:00Z,\n", encoding="utf-8")
    _, csv2 = _build()
    page = _review(cfg, kf, csv2)
    assert "Unfinished run with these rows" in page and "2 paid, 1 held" in page
    assert "View report" not in page                          # no GUI run id to link
    assert "Resume that run" not in page                      # not a GUI job to resume


def test_repeat_warning_counts_old_runs_never_its_own(tmp_path):
    cfg, kf = _connect(tmp_path)
    _, csv1 = _build()
    _send(cfg, kf, csv1)
    old = time.time() - 30 * 24 * 3600
    os.utime(runs.results_path_for_payout(cfg, csv1), (old, old))
    _, csv2 = _build()
    assert "3 of these were paid in a run from" in _review(cfg, kf, csv2)   # a month on
    # A payout's own results never count as "a repeat" of itself.
    _, csv3 = _build()
    _send(cfg, kf, csv3)
    page = _review(cfg, kf, csv3)
    assert "Already paid" in page and "of these were paid" not in page


def test_repeat_scan_never_opens_the_in_flight_run(tmp_path, monkeypatch):
    # On Windows a reader holding the live results file open can make the
    # runner's atomic replace fail; the review scan skips the busy file.
    cfg, kf = _connect(tmp_path)
    _, csv1 = _build()
    _send(cfg, kf, csv1)
    busy = runs.results_path_for_payout(cfg, csv1)
    opened = []
    real = serve_mod.load_results
    monkeypatch.setattr(serve_mod, "load_results",
                        lambda p: (opened.append(Path(p)), real(p))[1])
    _, csv2 = _build()
    _, page = handle_review(_form(payout_csv=csv2), cfg, kf, {}, busy_path=busy)
    assert busy not in opened
    # ...and, blind to that run, it offers no send until reviewed again.
    assert 'action="/send"' not in page and "A run is in progress" in page
    _, page = handle_review(_form(payout_csv=csv2), cfg, kf, {})
    assert len(_forms(page, "/send")) == 1                    # run over: normal


def test_a_held_row_in_an_earlier_run_refuses_a_new_payout_with_them(tmp_path):
    # A payout of its own (not everyone that run paid) with someone that run
    # holds: the held row ends up paid (then this pays twice) or failed (then a
    # resume does). Was said in red with the usual send form; refused since the
    # audit of 17 Dec 2026, until that row is settled.
    cfg, kf = _connect(tmp_path)
    _, csv1 = _build()
    be = FakeBackend(pays={"b@blink.sv": PayResult(outcome=Outcome.UNKNOWN, error="t")})
    _send(cfg, kf, csv1, backend=be)
    _, csv2 = _build(roster="name,address,amount_sats\nBob,b@blink.sv,21\n"
                            "Dan,d@blink.sv,21\n")
    page = _review(cfg, kf, csv2)
    assert '<div class="err">Of these, 1 has a held payment in an unfinished run from' in page
    assert "on its report: check them with your wallet, or answer yourself" in page
    assert len(_forms(page, "/send")) == 0


def test_odd_settled_dates_never_crash_review_or_report(tmp_path):
    cfg, kf = _connect(tmp_path)
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    _runs(tmp_path)
    rp.write_text(
        "address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
        "a@blink.sv,21,first,r1,paid,tx1,0,0001-01-01T00:00:00+14:00,\n"
        "b@blink.sv,50,second,r2,paid,tx2,0,not-a-date,\n"
        "c@blink.sv,100,third,r3,paid,tx3,0,9999-12-31T23:59:59-14:00,\n",
        encoding="utf-8")
    assert "Already paid" in _review(cfg, kf, _PAYOUT)
    assert "a@blink.sv" in render_report_page(rp)
    # The same odd dates in an unfinished run another payout overlaps.
    (_runs(tmp_path) / "odd.results.csv").write_text(
        rp.read_text(encoding="utf-8").replace("r3,paid,tx3,0", "r3,unknown,,"),
        encoding="utf-8")
    _, csv2 = build_payout_from_form(
        _form(roster="address,amount_sats,memo\na@blink.sv,21,first\n"
                     "b@blink.sv,50,second\nc@blink.sv,100,third\n", mode="payroll"), {})
    assert "Unfinished run with these rows" in _review(cfg, kf, csv2)


def test_payout_id_patterns_are_ascii_only():
    assert payout_id_of(["p-١١١١١١١١-1111-abcd-1"]) is None
    assert unstamp_row_id("p-١١١١١١١١-1111-abcd-1") \
        .startswith("p-")


def test_browser_crlf_round_trip_lands_on_one_results_file(tmp_path):
    # A browser submits a <textarea> with CRLF line ends. Build -> Review ->
    # send, then re-upload of the (LF-edited) download, all land on
    # one results file.
    cfg, kf = _connect(tmp_path)
    _, built = _build()
    crlf = built.replace("\r\n", "\n").replace("\n", "\r\n")   # what a browser posts
    assert crlf == built                                         # builder already CRLF
    _, page = handle_review(_form(payout_csv=crlf), cfg, kf, {})
    posted = _forms(page, "/send")[0]["payout_csv"].replace("\r\n", "\n").replace("\n", "\r\n")
    _send(cfg, kf, posted,
          backend=FakeBackend(pays={"a@blink.sv": PayResult(outcome=Outcome.FAILURE)}))
    # An uploaded LF copy of the file goes through Review's textarea, which
    # the browser then posts as CRLF: the same job, so it resumes.
    lf_upload = built.replace("\r\n", "\n")
    via_browser = lf_upload.replace("\n", "\r\n")
    assert "Resuming" in _review(cfg, kf, via_browser)
    assert len(list(_runs(tmp_path).glob("kesa-run-*.results.csv"))) == 1


def test_nothing_to_send_states_drop_the_confirm_copy(tmp_path):
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    page = _review(cfg, kf, _PAYOUT)
    assert "Already paid" in page
    assert 'action="/send"' not in page and "CONFIRM TO SEND" not in page


def test_sent_at_label():
    rec = ResultRecord(row=PayoutRow("a@x.io", 1), status="paid",
                       settled_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert runs.sent_at_label([rec], None) == timefmt.stamp(datetime.now(timezone.utc))
    rec.settled_at = "2026-01-02T10:00:00Z"
    assert runs.sent_at_label([rec], None) == timefmt.stamp(
        datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc))
    rec.settled_at = ""
    assert runs.sent_at_label([rec], None) == "earlier"


# =========================================================================== #
# C. No confirm form when there is nothing to send.                           #
# =========================================================================== #
def test_fully_paid_without_a_wallet_shows_no_send_form(tmp_path):
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    kf.unlink()
    page = _review(cfg, kf, _PAYOUT)
    assert "Already paid" in page and 'action="/send"' not in page


def test_new_job_warning_only_when_some_rows_went_out(tmp_path):
    # Round 4a (finding 14): never on a brand-new payout; once on a resume with
    # paid (or held) rows, where an edited CSV really could pay people twice.
    cfg, kf = _connect(tmp_path)
    assert "An edited CSV is a new payout" not in _review(cfg, kf, _PAYOUT)
    _send(cfg, kf, _PAYOUT,
          backend=FakeBackend(pays={"a@blink.sv": PayResult(outcome=Outcome.FAILURE)}))
    page = _review(cfg, kf, _PAYOUT)
    assert page.count("An edited CSV is a new payout and can pay people twice.") == 1


def test_review_escapes_csv_derived_content_in_the_paid_state(tmp_path):
    cfg, kf = _connect(tmp_path)
    nasty = "address,amount_sats,memo\na@blink.sv,21,</textarea><script>x</script>\n"
    _send(cfg, kf, nasty)
    page = _review(cfg, kf, nasty)
    assert "Already paid" in page
    assert "<script>x</script>" not in page and "</textarea><script>" not in page


# =========================================================================== #
# The report as a payroll record.                                             #
# =========================================================================== #
def test_report_names_the_payout_id_and_paid_date(tmp_path):
    cfg, kf = _connect(tmp_path)
    _, csv_text = _build(payout_id="p-20261125-1635-ab2c")
    _send(cfg, kf, csv_text, backend=FakeBackend())           # settles 2026-11-24
    page = render_report_page(runs.results_path_for_payout(cfg, csv_text))
    assert "Payout p-20261125-1635-ab2c" in page
    assert "Paid " + timefmt.stamp(datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc)) in page
    assert "<title>Kesa – Payout p-20261125-1635-ab2c</title>" in page


def test_report_falls_back_to_the_file_name_for_unstamped_runs():
    recs = [ResultRecord(row=PayoutRow("a@x.io", 1, row_id="r1"), status="paid",
                         settled_at="2026-11-24T10:00:00Z")]
    out = render_report(recs, input_name="payouts.csv", live=True, running=False)
    assert "payouts.csv" in out
    assert "Paid " + timefmt.stamp(datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc)) in out
    live = render_report(recs, input_name="payouts.csv", live=True, running=True)
    assert "Paid " not in live                                 # still running: now
    recs.append(ResultRecord(row=PayoutRow("b@x.io", 1, row_id="r2"), status="failed"))
    part = render_report(recs, input_name="payouts.csv", live=True, running=False)
    assert "Last paid " + timefmt.stamp(datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc)) in part  # 1 failed


# =========================================================================== #
# Where run files live: runs/ beside kesa.toml, and only there.               #
# =========================================================================== #
def test_run_files_live_in_the_runs_folder_only(tmp_path):
    cfg, kf = _connect(tmp_path)
    assert not (tmp_path / "runs").exists()                  # made on first send
    _send(cfg, kf, _PAYOUT)
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    assert rp.parent == tmp_path / "runs" and rp.exists()
    assert (tmp_path / "runs" / rp.name.replace(".results.csv", ".report.html")).exists()
    beside = sorted(p.name for p in tmp_path.iterdir())
    assert beside == ["kesa.key.enc", "kesa.toml", "runs"]   # the app folder stays tidy
    assert runs.results_path_for_run_id(cfg, runs.run_id_for(rp)) == rp


def test_a_file_named_runs_is_refused_at_review(tmp_path):
    cfg, kf = _connect(tmp_path)
    (tmp_path / "runs").write_text("not a folder", encoding="utf-8")
    status, page = handle_review(_form(payout_csv=_PAYOUT), cfg, kf, {})
    assert status == 500 and "is not a folder" in page
    assert 'action="/send"' not in page


def test_a_results_file_beside_the_config_is_not_used(tmp_path):
    # No fallback: the old location is never read, for resume or the scan.
    # (CLI results kept beside the config are deliberately out of scope too.)
    cfg, kf = _connect(tmp_path)
    old = tmp_path / runs.results_path_for_payout(cfg, _PAYOUT).name
    old.write_text(
        "address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
        "a@blink.sv,21,first,r1,paid,tx1,0,,\n", encoding="utf-8")
    page = _review(cfg, kf, _PAYOUT)
    assert "Resuming" not in page and "Already paid" not in page


# =========================================================================== #
# Run ids in URLs (read-only report + results for one past run).              #
# =========================================================================== #
def test_run_id_round_trip(tmp_path):
    cfg = tmp_path / "kesa.toml"
    p = runs.results_path_for_payout(cfg, _PAYOUT)
    digest = hashlib.sha256(runs.payout_identity(_PAYOUT).encode("utf-8")).hexdigest()[:32]
    assert runs.run_id_for(p) == digest
    assert runs.results_path_for_run_id(cfg, digest) == p
    good = "0123456789abcdef" * 2
    for bad in ("", "..", "../kesa", "abc", good.upper(), good + ".2", good + "/x",
                good + "a", good[:31] + "\x00", good[:12]):
        assert runs.results_path_for_run_id(cfg, bad) is None, bad


@pytest.fixture
def app(tmp_path, monkeypatch):
    import kesa.backends as backends
    monkeypatch.setattr(backends, "build_backend", lambda *a, **k: _NowBackend())
    cfg, kf = _connect(tmp_path)
    httpd = build_server(None, port=0, config_path=cfg, key_file=kf,
                         run_manager=RunManager(synchronous=True))
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://{HOST}:{httpd.server_address[1]}", cfg
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


# Generous: a synchronous /send unlocks the key (argon2id, 64 MiB) and runs the whole
# payout before it answers, which took over 5 s on GitHub's Windows runner.
_HTTP_TIMEOUT = 60


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=_HTTP_TIMEOUT) as r:
            return r.status, r.read().decode("utf-8"), dict(r.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8"), dict(exc.headers)


def _post(url, fields, token):
    data = urllib.parse.urlencode({**fields, "csrf_token": token}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as r:
            return r.status, r.read().decode("utf-8"), dict(r.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8"), dict(exc.headers)


def _token(base):
    _, body, _ = _get(base + "/")
    return re.search(r'name="csrf-token" content="([^"]+)"', body).group(1)


def test_download_filename_carries_the_payout_id(app):
    base, _ = app
    tok = _token(base)
    _, csv_text = _build(payout_id="p-20261125-1635-ab2c")
    status, body, headers = _post(base + "/build/download", {"payout_csv": csv_text}, tok)
    assert status == 200
    assert ('filename="kesa-payout-p-20261125-1635-ab2c.csv"'
            in headers["Content-Disposition"])
    assert body == csv_text                                   # byte-identical
    _, _, headers = _post(base + "/build/download", {"payout_csv": _PAYOUT}, tok)
    assert 'filename="payout.csv"' in headers["Content-Disposition"]


def test_build_over_server_stamps_the_payout(app):
    base, _ = app
    _, page, _ = _post(base + "/build", {"roster": _ROSTER, "mode": "payroll"},
                       _token(base))
    m = re.search(r'<textarea name="payout_csv" hidden>(.*?)</textarea>', page, re.S)
    csv_text = unescape(m.group(1))
    assert csv_text.splitlines()[0] == "name,address,amount_sats,memo,id"
    assert payout_id_of(_ids(csv_text))


def test_full_repeat_flow_over_server(app):
    base, cfg = app
    tok = _token(base)
    # 1. Review + send (the review page's own form, unchanged route).
    _, page, _ = _post(base + "/review", {"payout_csv": _PAYOUT}, tok)
    (f1,) = _forms(page, "/send")
    status, _, _ = _post(base + "/send", {**f1, "confirm": "send", "password": "pw"}, tok)
    assert status == 200
    rp1 = runs.results_path_for_payout(cfg, _PAYOUT)
    # 2. Review again: Already paid, the report link works, no confirm form.
    _, page, _ = _post(base + "/review", {"payout_csv": _PAYOUT}, tok)
    assert "Already paid" in page and 'action="/send"' not in page
    rid = runs.run_id_for(rp1)
    status, report, _ = _get(f"{base}/report/{rid}")
    assert status == 200 and "a@blink.sv" in report and f"/results/{rid}.csv" in report
    status, results, headers = _get(f"{base}/results/{rid}.csv")
    assert status == 200 and "status" in results.splitlines()[0]
    assert f'kesa-results-{rid}.csv' in headers["Content-Disposition"]
    assert _KEY not in report and _KEY not in results
    # 3. Make a new payout from it -> Review -> send as normal.
    (nf,) = _forms(page, "/review")
    assert nf["new_payout"] == "1"
    _, page, _ = _post(base + "/review", nf, tok)
    assert "<h1>Review and send</h1>" in page and "Unfinished" not in page
    (f2,) = _forms(page, "/send")
    assert f2["payout_csv"] != _PAYOUT
    status, _, _ = _post(base + "/send", {**f2, "confirm": "send", "password": "pw"}, tok)
    assert status == 200
    rp2 = runs.results_path_for_payout(cfg, f2["payout_csv"])
    assert rp2 != rp1 and all(v.status == "paid" for v in load_results(rp2).values())


@pytest.mark.parametrize("path", ["/report/zz", "/report/..%2f..%2fkesa",
                                  "/report/" + "0" * 32, "/results/" + "0" * 32 + ".csv",
                                  "/results/zz.csv", "/results/" + "0" * 32,
                                  "/report/0123456789ab", "/report/" + "0" * 32 + "/../../kesa.toml"])
def test_bad_or_missing_run_ids_are_404(app, path):
    base, _ = app
    status, _, _ = _get(base + path)
    assert status == 404
