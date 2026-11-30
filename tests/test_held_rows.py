"""Settling a HELD row by hand after a wallet check (POST /resolve, `kesa resolve`).

A held row (``sending`` / ``unknown``) is never resent by the runner. These tests
prove the way out keeps every guard:

  * only a held row can change; paid / failed / skipped / unsent rows refuse;
  * the row is matched by id (or position + address + amount) and the file is
    located by run id only - path or run-id tampering refuses;
  * "didn't go out" needs the confirm tick AND the wallet password; a wrong or
    missing password, or no tick, changes nothing;
  * a run in flight (or a file still being written) refuses;
  * the next resume after "didn't go out" retries exactly that row and still
    holds every other held row; after "went out" the row is skipped;
  * the route is guarded by the session token + Origin + Host like every POST;
  * nothing here ever builds a backend or sends.

Mock backend only: zero real sends.
"""

from __future__ import annotations

import builtins
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from kesa import runs  # noqa: E402
from conftest import FakeBackend, app_cookie

import kesa.backends as backends
import kesa.serve as serve_mod
from kesa import cli, held
from kesa.csv_io import load_results
from kesa.runner import run as run_batch
from kesa.serve import (HOST, RunManager, build_server,
                        handle_resolve, handle_resolve_get, handle_review)

_KEY = "blink_secret_key_never_logged_ABC123"
_PW = "correct horse"
_NOW = datetime(2026, 11, 25, 21, 5, tzinfo=timezone.utc)

# Canonical payout CSV (CRLF, as the builder writes it), so the run's rows
# rebuild to this exact text and "Resume this run" is offered.
_PAYOUT = (
    "address,amount_sats,memo,id\r\n"
    "a@blink.sv,21,first,p-1\r\n"
    "b@blink.sv,22,second,p-2\r\n"
    "c@blink.sv,23,third,p-3\r\n"
    "d@blink.sv,24,fourth,p-4\r\n"
    "e@blink.sv,25,fifth,p-5\r\n"
    "f@blink.sv,26,sixth,p-6\r\n"
)
# The results file as a run left it: 1 sending (held), 2 unknown (held),
# 3 unsent, 4 paid, 5 failed, 6 skipped.
_RESULTS = (
    "address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\r\n"
    "a@blink.sv,21,first,p-1,sending,,,,\r\n"
    "b@blink.sv,22,second,p-2,unknown,,,,timed out\r\n"
    "c@blink.sv,23,third,p-3,,,,,\r\n"
    "d@blink.sv,24,fourth,p-4,paid,tx-d,0,2026-11-25T20:30:00Z,\r\n"
    "e@blink.sv,25,fifth,p-5,failed,,,,no route\r\n"
    "f@blink.sv,26,sixth,p-6,skipped,,,,bad address\r\n"
)


def _backdate(path: Path, seconds: int = 3600) -> None:
    old = time.time() - seconds
    os.utime(path, (old, old))


def _connect(tmp_path):
    cfg = tmp_path / "kesa.toml"
    kf = tmp_path / "kesa.key.enc"
    status, res = serve_mod.handle_setup(
        {"api_key": _KEY, "wallet_id": "w1", "backend": "blink",
         "api_url": "https://api.blink.sv/graphql", "password": _PW}, cfg, kf)
    assert res["ok"] is True
    return cfg, kf


@pytest.fixture
def held_run(tmp_path):
    """A connected wallet and a run in runs/ with held rows, quiet for an hour."""
    cfg, kf = _connect(tmp_path)
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_bytes(_RESULTS.encode("utf-8"))
    _backdate(rp)
    rid = rp.name[len("kesa-run-"):-len(".results.csv")]
    return cfg, kf, rp, rid


def _statuses(path):
    return {r.row.row_id: r.status for r in load_results(path).values()}


def _form(rid, row, outcome, *, confirm=True, password=None, over=None, **extra):
    f = {"run_id": [rid], "row": [str(row["index"])], "row_id": [row["row_id"]],
         "address": [row["address"]], "amount": [str(row["amount"])],
         "outcome": [outcome]}
    if confirm:
        f["confirm"] = ["checked"]
    if password is not None:
        f["password"] = [password]
    for k, v in {**(over or {}), **extra}.items():
        f[k] = [v]
    return f


ROW1 = {"index": 1, "row_id": "p-1", "address": "a@blink.sv", "amount": 21}
ROW2 = {"index": 2, "row_id": "p-2", "address": "b@blink.sv", "amount": 22}


@pytest.fixture(autouse=True)
def no_backend(monkeypatch):
    """Tripwires: nothing in this file may build a backend or send."""
    def boom(*a, **k):
        raise AssertionError("a backend was built on a resolve path")
    monkeypatch.setattr(backends, "build_backend", boom)
    monkeypatch.setattr(serve_mod, "build_send_backend", boom)
    monkeypatch.setattr(serve_mod, "run_batch", boom)


# --------------------------------------------------------------------------- #
# 1. The core: held.mark_held_row                                              #
# --------------------------------------------------------------------------- #
def test_sent_marks_paid_with_note_and_keeps_every_other_row(held_run):
    _, _, rp, _ = held_run
    before = {k: v.to_dict() for k, v in load_results(rp).items()}
    out = held.mark_held_row(rp, index=1, row_id="p-1", address="a@blink.sv",
                             amount_sats=21, outcome="sent", now=_NOW)
    assert out.status == "paid"
    after = {k: v.to_dict() for k, v in load_results(rp).items()}
    assert after["p-1"]["status"] == "paid"
    assert after["p-1"]["tx_id"] == ""
    assert after["p-1"]["error"] == ("marked paid after wallet check "
                                     "2026-11-25 21:05 UTC (was sending)")
    for k in before:
        if k != "p-1":
            assert after[k] == before[k]


def test_not_sent_marks_failed_and_keeps_the_old_reason(held_run):
    _, _, rp, _ = held_run
    held.mark_held_row(rp, index=2, row_id="p-2", address="b@blink.sv",
                       amount_sats=22, outcome="not-sent", now=_NOW)
    rec = load_results(rp)["p-2"]
    assert rec.status == "failed"
    assert rec.error == ("marked not sent after wallet check 2026-11-25 21:05 UTC "
                         "(was unknown: timed out)")


@pytest.mark.parametrize("idx,rid,addr,amt", [
    (3, "p-3", "c@blink.sv", 23),   # unsent
    (4, "p-4", "d@blink.sv", 24),   # paid
    (5, "p-5", "e@blink.sv", 25),   # failed
    (6, "p-6", "f@blink.sv", 26),   # skipped
])
@pytest.mark.parametrize("outcome", ["sent", "not-sent"])
def test_only_held_rows_can_change(held_run, idx, rid, addr, amt, outcome):
    _, _, rp, _ = held_run
    raw = rp.read_bytes()
    with pytest.raises(held.HeldError, match="Only held rows"):
        held.mark_held_row(rp, index=idx, row_id=rid, address=addr,
                           amount_sats=amt, outcome=outcome)
    assert rp.read_bytes() == raw


@pytest.mark.parametrize("over", [
    {"address": "x@blink.sv"},          # wrong address
    {"amount_sats": 2100},              # wrong amount
    {"row_id": "p-9"},                  # unknown id
    {"row_id": "p-2"},                  # another row's id
    {"row_id": ""},                     # id dropped: position 1 has an id
])
def test_row_identity_must_match(held_run, over):
    _, _, rp, _ = held_run
    raw = rp.read_bytes()
    kw = dict(index=1, row_id="p-1", address="a@blink.sv", amount_sats=21,
              outcome="not-sent")
    kw.update(over)
    with pytest.raises(held.HeldError):
        held.mark_held_row(rp, **kw)
    assert rp.read_bytes() == raw


def test_bad_outcome_refuses(held_run):
    _, _, rp, _ = held_run
    with pytest.raises(held.HeldError):
        held.mark_held_row(rp, index=1, row_id="p-1", address="a@blink.sv",
                           amount_sats=21, outcome="paid")


def test_idless_rows_match_by_position_address_and_amount(tmp_path):
    rp = tmp_path / "r.results.csv"
    rp.write_text("address,amount_sats,memo,status,tx_id,fee_sats,settled_at,error\n"
                  "a@blink.sv,21,,sending,,,,\n"
                  "a@blink.sv,21,,unknown,,,,\n", encoding="utf-8")
    _backdate(rp)
    with pytest.raises(held.HeldError):        # right row content, wrong position
        held.mark_held_row(rp, index=3, row_id="", address="a@blink.sv",
                           amount_sats=21, outcome="sent")
    held.mark_held_row(rp, index=2, row_id="", address="a@blink.sv",
                       amount_sats=21, outcome="sent", now=_NOW)
    recs = list(load_results(rp).values())
    assert [r.status for r in recs] == ["sending", "paid"]


def test_duplicate_id_refuses(tmp_path):
    rp = tmp_path / "r.results.csv"
    rp.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
                  "a@blink.sv,21,,x,sending,,,,\n"
                  "b@blink.sv,22,,x,paid,t,0,,\n", encoding="utf-8")
    _backdate(rp)
    with pytest.raises(held.HeldError):
        held.mark_held_row(rp, index=1, row_id="x", address="a@blink.sv",
                           amount_sats=21, outcome="not-sent")


def test_not_a_results_file_refuses(tmp_path):
    rp = tmp_path / "payout.csv"
    rp.write_text("address,amount_sats,memo\na@blink.sv,21,\n", encoding="utf-8")
    _backdate(rp)
    with pytest.raises(held.HeldError, match="not a Kesa results file"):
        held.mark_held_row(rp, index=1, row_id="", address="a@blink.sv",
                           amount_sats=21, outcome="sent")


def test_file_changed_between_read_and_write_refuses(held_run):
    _, _, rp, _ = held_run
    raw = rp.read_bytes()
    with pytest.raises(held.HeldError, match="changed while"):
        held._atomic_replace(rp, b"new", expect=raw + b"x")
    assert rp.read_bytes() == raw
    assert not [p for p in rp.parent.iterdir() if p.name.endswith(".tmp")]


# --------------------------------------------------------------------------- #
# 2. The next resume (the real runner, a mock backend)                         #
# --------------------------------------------------------------------------- #
def _resume(rp, monkeypatch):
    monkeypatch.setattr(serve_mod, "run_batch", run_batch)  # the real runner here
    fake = FakeBackend()
    rows = serve_mod._rows_from_csv_text(_PAYOUT)
    run_batch(rows, fake, rp, fee_buffer=0, confirm=True, report=False)
    return [c["address"] for c in fake.pay_calls]


def test_resume_after_not_sent_retries_exactly_that_row(held_run, monkeypatch):
    _, _, rp, _ = held_run
    # These rows have no payment hash: a "didn't go out" mark can't be checked
    # with the wallet, so the 30-day limit decides it - here from a send that
    # started 31 days ago (recorded in an ``attempted_at`` column).
    long_ago = (datetime.now(timezone.utc) - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = rp.read_bytes().decode("utf-8").split("\r\n")
    lines = [lines[0] + ",attempted_at"] + [
        line + ("," + long_ago if ",p-1," in line else ",") for line in lines[1:] if line]
    rp.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))
    _backdate(rp)
    held.mark_held_row(rp, index=1, row_id="p-1", address="a@blink.sv",
                       amount_sats=21, outcome="not-sent")
    paid = _resume(rp, monkeypatch)
    # Row 1 (now failed) is resent; row 2 is still held; 3 unsent, 5 failed and
    # 6 skipped (re-validated, now fine) are the normal resume set; 4 paid is not.
    assert "a@blink.sv" in paid
    assert "b@blink.sv" not in paid
    assert "d@blink.sv" not in paid
    assert sorted(paid) == ["a@blink.sv", "c@blink.sv", "e@blink.sv", "f@blink.sv"]
    st = _statuses(rp)
    assert st["p-1"] == "paid" and st["p-2"] == "unknown"


def test_resume_after_not_sent_with_no_send_time_holds_the_row(held_run, monkeypatch):
    _, _, rp, _ = held_run
    held.mark_held_row(rp, index=1, row_id="p-1", address="a@blink.sv",
                       amount_sats=21, outcome="not-sent")
    paid = _resume(rp, monkeypatch)
    # No hash and no send time: nothing can say when it can no longer go
    # through, so it is held with the way out (Give up on it), never resent.
    assert "a@blink.sv" not in paid
    rec = load_results(rp)["p-1"]
    assert rec.status == "unknown" and "record of when" in rec.error
    assert "give up on it" in rec.error


def test_resume_after_sent_skips_the_row(held_run, monkeypatch):
    _, _, rp, _ = held_run
    held.mark_held_row(rp, index=1, row_id="p-1", address="a@blink.sv",
                       amount_sats=21, outcome="sent")
    paid = _resume(rp, monkeypatch)
    assert "a@blink.sv" not in paid and "b@blink.sv" not in paid
    assert _statuses(rp)["p-1"] == "paid"


def test_without_resolving_held_rows_are_never_resent(held_run, monkeypatch):
    _, _, rp, _ = held_run
    paid = _resume(rp, monkeypatch)
    assert "a@blink.sv" not in paid and "b@blink.sv" not in paid


# --------------------------------------------------------------------------- #
# 3. handle_resolve (the POST handler, no socket)                              #
# --------------------------------------------------------------------------- #
def _post(held_run, row, outcome, mgr=None, **kw):
    cfg, kf, rp, rid = held_run
    return handle_resolve(_form(rid, row, outcome, **kw), cfg, kf, {}, mgr or RunManager(),
                          now=_NOW)


def test_handler_not_sent_with_tick_and_password(held_run):
    _, _, rp, rid = held_run
    result, where = _post(held_run, ROW1, "not-sent", password=_PW)
    assert (result, where) == ("redirect", f"/report/{rid}")
    assert _statuses(rp)["p-1"] == "failed"


def test_handler_sent_needs_only_the_tick(held_run):
    _, _, rp, _ = held_run
    result, _ = _post(held_run, ROW2, "sent")
    assert result == "redirect"
    assert _statuses(rp)["p-2"] == "paid"


@pytest.mark.parametrize("outcome", ["sent", "not-sent"])
def test_handler_no_tick_changes_nothing(held_run, outcome):
    _, _, rp, _ = held_run
    raw = rp.read_bytes()
    status, page = _post(held_run, ROW1, outcome, confirm=False, password=_PW)
    assert status == 200 and "Tick the box" in page
    assert rp.read_bytes() == raw


def test_handler_wrong_password_changes_nothing(held_run):
    _, _, rp, _ = held_run
    raw = rp.read_bytes()
    status, page = _post(held_run, ROW1, "not-sent", password="wrong")
    assert status == 200 and "Wrong password" in page
    assert "wrong" not in page.replace("Wrong password", "")
    assert rp.read_bytes() == raw


def test_handler_missing_password_changes_nothing(held_run):
    _, _, rp, _ = held_run
    raw = rp.read_bytes()
    status, page = _post(held_run, ROW1, "not-sent")
    assert status == 200 and "Enter your password" in page
    assert rp.read_bytes() == raw


def test_handler_no_key_file_refuses_not_sent(held_run):
    cfg, kf, rp, rid = held_run
    kf.unlink()
    raw = rp.read_bytes()
    status, page = handle_resolve(_form(rid, ROW1, "not-sent", password=_PW),
                                  cfg, kf, {}, RunManager())
    assert status == 200 and "No wallet" in page
    assert rp.read_bytes() == raw


def test_handler_password_goes_through_the_keystore_unlock(held_run, monkeypatch):
    seen = []
    real = serve_mod.read_credential

    def spy(path, password):
        seen.append(Path(path))
        return real(path, password)
    monkeypatch.setattr(serve_mod, "read_credential", spy)
    cfg, kf, _, _ = held_run
    assert _post(held_run, ROW1, "not-sent", password=_PW)[0] == "redirect"
    assert seen == [kf]


@pytest.mark.parametrize("row,status", [
    ({"index": 4, "row_id": "p-4", "address": "d@blink.sv", "amount": 24}, "paid"),
    ({"index": 5, "row_id": "p-5", "address": "e@blink.sv", "amount": 25}, "failed"),
])
def test_handler_paid_and_failed_rows_refuse(held_run, row, status):
    _, _, rp, _ = held_run
    raw = rp.read_bytes()
    code, page = _post(held_run, row, "not-sent", password=_PW)
    assert code == 200 and "Only held rows" in page
    assert rp.read_bytes() == raw


def test_handler_refuses_while_a_run_is_in_flight(held_run):
    _, _, rp, _ = held_run
    mgr = RunManager()
    assert mgr._lock.acquire(blocking=False)   # a run holds the lock
    mgr.state = "running"
    try:
        raw = rp.read_bytes()
        status, page = _post(held_run, ROW2, "sent", mgr=mgr)
        assert status == 200 and "in progress" in page
        assert rp.read_bytes() == raw
    finally:
        mgr._lock.release()


def test_handler_holds_the_run_lock_while_writing(held_run, monkeypatch):
    mgr = RunManager()
    seen = []
    real = held.mark_held_row

    def spy(*a, **k):
        seen.append(mgr._lock.locked())
        return real(*a, **k)
    monkeypatch.setattr(held, "mark_held_row", spy)
    assert _post(held_run, ROW2, "sent", mgr=mgr)[0] == "redirect"
    assert seen == [True] and not mgr._lock.locked()


def test_handler_settles_a_file_another_process_just_wrote(held_run):
    # No waiting after another process's run (e.g. kesa pay): every writer
    # takes the results file's lock, so none can be mid-send now.
    _, _, rp, _ = held_run
    os.utime(rp, None)
    status, _page = _post(held_run, ROW2, "sent")
    assert status == "redirect"


@pytest.mark.parametrize("bad_id", [
    "", "../kesa", "..%2f..%2fkesa", "ABCDEF12" * 4, "abcdef12" * 4 + "3",
    ("abcdef12" * 4)[:31], "0" * 32, "/etc/passwd", "C:\\Windows",
    ("abcdef12" * 4)[:31] + "\u0661",
    "0123456789ab",                                       # the old 12-character form
])
def test_handler_run_id_tampering_refuses(held_run, bad_id):
    cfg, kf, rp, _ = held_run
    raw = rp.read_bytes()
    status, _ = handle_resolve(_form(bad_id, ROW2, "sent"), cfg, kf, {}, RunManager())
    assert status == 404
    assert rp.read_bytes() == raw


def test_handler_ignores_any_client_supplied_path(held_run, tmp_path):
    cfg, kf, rp, rid = held_run
    outside = tmp_path / "elsewhere.results.csv"
    outside.write_bytes(_RESULTS.encode("utf-8"))
    _backdate(outside)
    raw = outside.read_bytes()
    form = _form(rid, ROW2, "sent", path=str(outside), results_path=str(outside))
    assert handle_resolve(form, cfg, kf, {}, RunManager())[0] == "redirect"
    assert outside.read_bytes() == raw              # never touched
    assert _statuses(rp)["p-2"] == "paid"           # only the run-id file


def test_handler_a_results_file_outside_runs_is_unreachable(tmp_path):
    cfg, kf = _connect(tmp_path)
    # The same file name, but beside the config instead of in runs/.
    beside = tmp_path / runs.results_path_for_payout(cfg, _PAYOUT).name
    beside.write_bytes(_RESULTS.encode("utf-8"))
    rid = beside.name[len("kesa-run-"):-len(".results.csv")]
    status, _ = handle_resolve(_form(rid, ROW2, "sent"), cfg, kf, {}, RunManager())
    assert status == 404


@pytest.mark.parametrize("over", [{"row": "1; drop"}, {"row": "-1"}, {"amount": "abc"},
                                  {"amount": "-21"}, {"outcome": "paid"}, {"row": ""}])
def test_handler_malformed_fields_refuse(held_run, over):
    cfg, kf, rp, rid = held_run
    raw = rp.read_bytes()
    status, _ = handle_resolve(_form(rid, ROW1, "sent", over=over), cfg, kf, {},
                               RunManager())
    assert status == 400
    assert rp.read_bytes() == raw


def test_handler_tampered_row_fields_refuse(held_run):
    _, _, rp, _ = held_run
    raw = rp.read_bytes()
    row = dict(ROW1, amount=2100)
    status, page = _post(held_run, row, "sent")
    assert status == 200 and "does not match" in page
    assert rp.read_bytes() == raw


def test_handler_updates_the_saved_receipt(held_run):
    _, _, rp, _ = held_run
    from kesa.report import report_path_for
    receipt = report_path_for(rp)
    receipt.write_text("old", encoding="utf-8")
    _post(held_run, ROW2, "sent")
    assert "marked paid after wallet check" in receipt.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 4. Pages: the links, the confirm page, the report                            #
# --------------------------------------------------------------------------- #
def test_review_shows_the_wallet_check_links_on_held_rows(held_run):
    cfg, kf, _, rid = held_run
    status, page = handle_review({"payout_csv": [_PAYOUT]}, cfg, kf, {"fee_buffer": 0})
    assert status == 200
    assert page.count("Checked your wallet?") == 2
    assert f'href="/resolve/{rid}/1?as=sent"' in page
    assert f'href="/resolve/{rid}/2?as=not-sent"' in page


def test_review_hides_the_links_while_a_run_is_in_flight(held_run, tmp_path):
    cfg, kf, _, _ = held_run
    status, page = handle_review({"payout_csv": [_PAYOUT]}, cfg, kf, {"fee_buffer": 0},
                                 busy_path=tmp_path / "other.results.csv")
    assert "Checked your wallet?" not in page


def test_confirm_page_not_sent_asks_for_tick_and_password(held_run):
    cfg, _, _, rid = held_run
    status, page = handle_resolve_get(cfg, rid, "1", "not-sent", {}, RunManager())
    assert status == 200
    assert "can&rsquo;t look this payment up" in page and "30 days" in page  # no hash
    assert 'name="password"' in page and 'name="confirm"' in page
    assert 'action="/resolve"' in page and "a@blink.sv" in page


def test_confirm_page_sent_has_no_password(held_run):
    cfg, _, _, rid = held_run
    status, page = handle_resolve_get(cfg, rid, "2", "sent", {}, RunManager())
    assert status == 200 and 'name="password"' not in page
    assert "It won&rsquo;t be paid again." in page


def test_confirm_page_for_a_row_that_is_not_held(held_run):
    cfg, _, _, rid = held_run
    status, page = handle_resolve_get(cfg, rid, "4", "sent", {}, RunManager())
    assert status == 200 and "isn’t held (paid)" in page and "<form" not in page


@pytest.mark.parametrize("rid,idx,outcome", [
    ("../x", "1", "sent"), ("zzzzzzzzzzzz", "1", "sent"), (None, "x", "sent"),
    (None, "1", "maybe")])
def test_confirm_page_bad_requests_are_404(held_run, rid, idx, outcome):
    cfg, _, _, real = held_run
    status, _ = handle_resolve_get(cfg, rid or real, idx, outcome, {}, RunManager())
    assert status == 404


def test_confirm_page_while_running_offers_no_form(held_run):
    cfg, _, _, rid = held_run
    mgr = RunManager()
    mgr.state = "running"
    status, page = handle_resolve_get(cfg, rid, "1", "sent", {}, mgr)
    assert "<form" not in page and "in progress" in page


def test_no_em_dashes_in_new_copy(held_run):
    cfg, kf, _, rid = held_run
    pages = [handle_resolve_get(cfg, rid, "1", o, {}, RunManager())[1]
             for o in ("sent", "not-sent")]
    pages.append(handle_review({"payout_csv": [_PAYOUT]}, cfg, kf, {"fee_buffer": 0})[1])
    for p in pages:
        assert "\u2014" not in p and "&mdash;" not in p


# --------------------------------------------------------------------------- #
# 5. Over a real loopback server: guards, the report, the full flow            #
# --------------------------------------------------------------------------- #
def _raw(port, method, path, headers, body=b""):
    s = socket.create_connection((HOST, port), timeout=5)
    cookie = app_cookie(port)
    if cookie and not any(k.lower() == 'cookie' for k in headers):
        headers = {**headers, 'Cookie': cookie}
    try:
        lines = [f"{method} {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in headers.items()]
        lines += [f"Content-Length: {len(body)}", "Connection: close"]
        s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body)
        buf = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    head, _, payload = buf.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), head.decode("latin-1"), payload.decode("utf-8")


@pytest.fixture
def server(held_run):
    cfg, kf, rp, rid = held_run
    mgr = RunManager(synchronous=True)
    httpd = build_server(None, port=0, config_path=cfg, key_file=kf, run_manager=mgr)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield port, rp, rid, mgr
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


def _token(port):
    _, _, body = _raw(port, "GET", "/", {"Host": f"127.0.0.1:{port}"})
    return re.search(r'name="csrf-token" content="([^"]+)"', body).group(1)


def _body(rid, row, outcome, **extra):
    f = {k: v[0] for k, v in _form(rid, row, outcome).items()}
    f.update(extra)
    return urllib.parse.urlencode(f).encode("utf-8")


_FORM_CT = "application/x-www-form-urlencoded"


def test_http_post_without_token_is_403(server):
    port, rp, rid, _ = server
    raw = rp.read_bytes()
    status, _, _ = _raw(port, "POST", "/resolve",
                        {"Host": f"127.0.0.1:{port}", "Content-Type": _FORM_CT},
                        _body(rid, ROW2, "sent"))
    assert status == 403 and rp.read_bytes() == raw


def test_http_post_with_wrong_token_is_403(server):
    port, rp, rid, _ = server
    raw = rp.read_bytes()
    status, _, _ = _raw(port, "POST", "/resolve",
                        {"Host": f"127.0.0.1:{port}", "Content-Type": _FORM_CT},
                        _body(rid, ROW2, "sent", csrf_token="nope"))
    assert status == 403 and rp.read_bytes() == raw


def test_http_post_foreign_origin_is_403(server):
    port, rp, rid, _ = server
    raw = rp.read_bytes()
    status, _, _ = _raw(port, "POST", "/resolve",
                        {"Host": f"127.0.0.1:{port}", "Origin": "http://evil.example.com",
                         "Content-Type": _FORM_CT},
                        _body(rid, ROW2, "sent", csrf_token=_token(port)))
    assert status == 403 and rp.read_bytes() == raw


def test_http_post_foreign_host_is_403(server):
    port, rp, rid, _ = server
    raw = rp.read_bytes()
    status, _, _ = _raw(port, "POST", "/resolve",
                        {"Host": "evil.example.com", "Content-Type": _FORM_CT},
                        _body(rid, ROW2, "sent", csrf_token=_token(port)))
    assert status == 403 and rp.read_bytes() == raw


def test_http_get_confirm_page_foreign_host_is_403(server):
    port, _, rid, _ = server
    status, _, _ = _raw(port, "GET", f"/resolve/{rid}/1?as=sent",
                        {"Host": "evil.example.com"})
    assert status == 403


def test_http_full_flow_report_to_resolved(server):
    port, rp, rid, _ = server
    h = {"Host": f"127.0.0.1:{port}"}
    # The past-run report: not LIVE, no refresh, STOPPED, the links and Resume.
    status, _, page = _raw(port, "GET", f"/report/{rid}", h)
    assert status == 200
    assert 'http-equiv="refresh"' not in page
    assert "STOPPED" in page and ">LIVE<" not in page
    assert page.count("Checked your wallet?") == 2
    assert "Resume this run" in page and 'action="/review"' in page
    # The confirm page carries the session token in its form.
    status, _, page = _raw(port, "GET", f"/resolve/{rid}/1?as=not-sent", h)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    # Post it, same-origin, with the tick and password.
    status, head, _ = _raw(port, "POST", "/resolve",
                           dict(h, Origin=f"http://127.0.0.1:{port}",
                                **{"Content-Type": _FORM_CT}),
                           _body(rid, ROW1, "not-sent", csrf_token=token, password=_PW))
    assert status == 303 and f"Location: /report/{rid}" in head
    assert _statuses(rp)["p-1"] == "failed"
    status, _, page = _raw(port, "GET", f"/report/{rid}", h)
    assert page.count("Checked your wallet?") == 1      # only row 2 is still held


def test_http_report_hides_actions_while_running(server):
    port, rp, rid, mgr = server
    mgr.state = "running"
    _, _, page = _raw(port, "GET", f"/report/{rid}", {"Host": f"127.0.0.1:{port}"})
    assert "Checked your wallet?" not in page and "Resume this run" not in page


def test_http_resume_offers_this_exact_payout(server):
    port, rp, rid, _ = server
    _, _, page = _raw(port, "GET", f"/report/{rid}", {"Host": f"127.0.0.1:{port}"})
    m = re.search(r'<textarea name="payout_csv" hidden>(.*?)</textarea>', page, re.S)
    import html as _html
    rebuilt = _html.unescape(m.group(1))
    assert runs.results_path_for_payout(Path(rp).parent.parent / "kesa.toml",
                                    rebuilt).name == rp.name


# --------------------------------------------------------------------------- #
# 6. The CLI: kesa resolve                                                     #
# --------------------------------------------------------------------------- #
def _cli(monkeypatch, argv, *, answer=None, password=_PW):
    if answer is None:
        answer = "not sent" if "not-sent" in argv else "yes"
    monkeypatch.setattr(builtins, "input", lambda *_a: answer)
    monkeypatch.setattr(cli.getpass, "getpass", lambda *_a: password)
    return cli.main(argv)


def test_cli_not_sent_by_id_with_password(held_run, monkeypatch, capsys):
    cfg, kf, rp, _ = held_run
    code = _cli(monkeypatch, ["resolve", str(rp), "p-2", "not-sent",
                              "--key-file", str(kf)])
    assert code == 0 and _statuses(rp)["p-2"] == "failed"
    assert _PW not in capsys.readouterr().out


def test_cli_sent_by_number(held_run, monkeypatch):
    _, kf, rp, _ = held_run
    assert _cli(monkeypatch, ["resolve", str(rp), "1", "sent"]) == 0
    assert _statuses(rp)["p-1"] == "paid"


def test_cli_wrong_password_changes_nothing(held_run, monkeypatch):
    _, kf, rp, _ = held_run
    raw = rp.read_bytes()
    assert _cli(monkeypatch, ["resolve", str(rp), "1", "not-sent", "--key-file",
                              str(kf)], password="wrong") == 2
    assert rp.read_bytes() == raw


def test_cli_without_yes_changes_nothing(held_run, monkeypatch):
    _, _, rp, _ = held_run
    raw = rp.read_bytes()
    assert _cli(monkeypatch, ["resolve", str(rp), "1", "sent"], answer="y") == 1
    assert rp.read_bytes() == raw


@pytest.mark.parametrize("ref", ["4", "p-5", "p-99", "9", "#4", "#x"])
def test_cli_refuses_rows_that_are_not_held(held_run, monkeypatch, ref):
    _, _, rp, _ = held_run
    raw = rp.read_bytes()
    assert _cli(monkeypatch, ["resolve", str(rp), ref, "sent"]) == 2
    assert rp.read_bytes() == raw


def test_cli_not_sent_needs_the_phrase_not_just_yes(held_run, monkeypatch):
    _, kf, rp, _ = held_run
    raw = rp.read_bytes()
    assert _cli(monkeypatch, ["resolve", str(rp), "1", "not-sent", "--key-file",
                              str(kf)], answer="yes") == 1
    assert rp.read_bytes() == raw


def test_cli_not_sent_without_a_key_file_refuses(held_run, monkeypatch, tmp_path):
    _, _, rp, _ = held_run
    raw = rp.read_bytes()
    monkeypatch.chdir(tmp_path / "runs")          # no kesa.key.enc here
    assert _cli(monkeypatch, ["resolve", str(rp), "1", "not-sent"]) == 2
    assert rp.read_bytes() == raw


def _numeric_id_file(tmp_path):
    rp = tmp_path / "n.results.csv"
    rp.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
                  "a@blink.sv,21,,2,sending,,,,\n"
                  "b@blink.sv,22,,1,unknown,,,,\n", encoding="utf-8")
    _backdate(rp)
    return rp


def test_cli_bare_number_that_is_also_an_id_is_ambiguous(tmp_path, monkeypatch):
    rp = _numeric_id_file(tmp_path)
    raw = rp.read_bytes()
    assert _cli(monkeypatch, ["resolve", str(rp), "1", "sent"]) == 2
    assert rp.read_bytes() == raw


def test_cli_hash_number_picks_the_position(tmp_path, monkeypatch):
    rp = _numeric_id_file(tmp_path)
    assert _cli(monkeypatch, ["resolve", str(rp), "#1", "sent"]) == 0
    assert [r.status for r in load_results(rp).values()] == ["paid", "unknown"]


def test_cli_strips_control_characters(tmp_path, monkeypatch, capsys):
    rp = tmp_path / "e.results.csv"
    rp.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
                  "\x1b[2Ka@blink.sv,21,,,sending,,,,\x1b[31mred\n", encoding="utf-8")
    _backdate(rp)
    assert _cli(monkeypatch, ["resolve", str(rp), "1", "sent"]) == 0
    assert "\x1b" not in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# 7. Review fixes                                                              #
# --------------------------------------------------------------------------- #
def test_confirm_page_shows_what_the_run_recorded(held_run):
    cfg, _, _, rid = held_run
    _, page = handle_resolve_get(cfg, rid, "2", "not-sent", {}, RunManager())
    assert "No clear answer from the wallet." in page and "timed out" in page
    assert ">unknown<" not in page and "Tried " in page            # plain words, a time
    assert "Pending in your wallet counts as went out." in page
    _, page = handle_resolve_get(cfg, rid, "2", "sent", {}, RunManager())
    assert "Pending in your wallet" not in page


@pytest.mark.parametrize("bad", ["{rid}\n", "{rid}\r\n", "{rid} "])
def test_run_id_with_trailing_whitespace_refuses(held_run, bad):
    cfg, kf, rp, rid = held_run
    raw = rp.read_bytes()
    status, _ = handle_resolve(_form(bad.format(rid=rid), ROW2, "sent"), cfg, kf, {},
                               RunManager())
    assert status == 404 and rp.read_bytes() == raw
    assert handle_resolve_get(cfg, rid, "2\n", "sent", {}, RunManager())[0] == 404


def test_duplicate_id_says_not_unique(tmp_path):
    rp = tmp_path / "r.results.csv"
    rp.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
                  "a@blink.sv,21,,x,sending,,,,\n"
                  "a@blink.sv,21,,x,sending,,,,\n", encoding="utf-8")
    _backdate(rp)
    with pytest.raises(held.HeldError, match="not unique"):
        held.mark_held_row(rp, index=1, row_id="x", address="a@blink.sv",
                           amount_sats=21, outcome="sent")


def test_startup_results_file_in_runs_is_not_shown_live(held_run):
    # /report showing a runs/ file this process is not running: not LIVE, no
    # refresh, plain "Held" beside the links.
    cfg, kf, rp, _ = held_run
    httpd = build_server(rp, port=0, config_path=cfg, key_file=kf,
                         run_manager=RunManager(synchronous=True))
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        _, _, page = _raw(port, "GET", "/report", {"Host": f"127.0.0.1:{port}"})
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)
    assert 'http-equiv="refresh"' not in page and ">LIVE<" not in page
    assert page.count("Checked your wallet?") == 2
    assert "Held – check your wallet</span>" not in page


# --------------------------------------------------------------------------- #
# "Give up on it": the person's own call for a held row Kesa can't settle      #
# --------------------------------------------------------------------------- #
def test_give_up_needs_the_tick_and_the_password(held_run):
    _, _, rp, rid = held_run
    raw = rp.read_bytes()
    status, page = _post(held_run, ROW1, "given-up", confirm=False, password=_PW)
    assert status == 200 and "Tick the box" in page and rp.read_bytes() == raw
    status, page = _post(held_run, ROW1, "given-up")
    assert status == 200 and "Enter your password" in page and rp.read_bytes() == raw
    status, page = _post(held_run, ROW1, "given-up", password="wrong")
    assert status == 200 and "Wrong password" in page and rp.read_bytes() == raw
    result, where = _post(held_run, ROW1, "given-up", password=_PW)
    assert (result, where) == ("redirect", f"/report/{rid}")
    rec = load_results(rp)["p-1"]
    assert rec.status == "given-up" and rec.error.startswith("given up by you")
    assert "was sending" in rec.error


def test_give_up_page_names_the_risk(held_run):
    cfg, _, rp, rid = held_run
    status, page = serve_mod.handle_resolve_get(cfg, rid, "2", "given-up", {}, RunManager())
    assert status == 200 and "Give up on this row" in page
    assert "pays them twice" in page and 'name="password"' in page
    assert 'value="given-up"' in page


def test_only_a_held_row_can_be_given_up(held_run):
    _, _, rp, _ = held_run
    raw = rp.read_bytes()
    paid_row = {"index": 4, "row_id": "p-4", "address": "d@blink.sv", "amount": 24}
    status, page = _post(held_run, paid_row, "given-up", password=_PW)
    assert status == 200 and "Only held rows" in page and rp.read_bytes() == raw


def test_a_wallet_answer_can_never_give_up(held_run):
    _, _, rp, _ = held_run
    from kesa.models import Outcome, WalletStatus
    with pytest.raises(held.HeldError, match="Only you"):
        held.mark_held_row(rp, index=1, row_id="p-1", address="a@blink.sv",
                           amount_sats=21, outcome="given-up",
                           wallet=WalletStatus(outcome=Outcome.FAILURE), expect_hash="ab")


def test_a_given_up_row_is_never_sent_again(held_run, monkeypatch):
    _, _, rp, _ = held_run
    held.mark_held_row(rp, index=1, row_id="p-1", address="a@blink.sv",
                       amount_sats=21, outcome="given-up")
    before = load_results(rp)["p-1"]
    paid = _resume(rp, monkeypatch)
    assert "a@blink.sv" not in paid
    after = load_results(rp)["p-1"]
    assert after.status == "given-up" and after.error == before.error


def test_the_held_actions_offer_give_up(held_run):
    html_ = serve_mod._held_actions("0123456789ab", 2, check=True)
    assert "?as=given-up\">Give up on it</a>" in html_


def test_cli_give_up_needs_the_password_and_the_phrase(held_run, monkeypatch):
    cfg, kf, rp, _ = held_run
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": _PW)
    answers = iter(["give up"])
    monkeypatch.setattr(builtins, "input", lambda prompt="": next(answers))
    args = cli.build_parser().parse_args(
        ["resolve", str(rp), "p-2", "given-up", "--key-file", str(kf)])
    assert cli.cmd_resolve(args) == 0
    assert _statuses(rp)["p-2"] == "given-up"



def test_give_up_refuses_while_a_run_is_in_flight(held_run):
    _, _, rp, _ = held_run
    mgr = RunManager()
    assert mgr._lock.acquire(blocking=False)   # a run holds the lock
    mgr.state = "running"
    try:
        raw = rp.read_bytes()
        status, page = _post(held_run, ROW2, "given-up", mgr=mgr, password=_PW)
        assert status == 200 and "in progress" in page
        assert rp.read_bytes() == raw
    finally:
        mgr._lock.release()


def test_cli_give_up_with_a_wrong_password_changes_nothing(held_run, monkeypatch):
    cfg, kf, rp, _ = held_run
    raw = rp.read_bytes()
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "wrong")
    monkeypatch.setattr(builtins, "input", lambda prompt="": "give up")
    args = cli.build_parser().parse_args(
        ["resolve", str(rp), "p-2", "given-up", "--key-file", str(kf)])
    assert cli.cmd_resolve(args) == 2
    assert rp.read_bytes() == raw
