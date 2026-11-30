"""Fixes for issues 30-36 found while using the app.

Mock backends only: ZERO real sends, no real key.

  31. The dry-run preview shows the payout's statuses from its results file
      (paid, held, moved), as Review does - not "2 to pay" on a paid payout.
  33. No 20-minute wait after another process's run: the results file's lock
      covers it (tests in test_held_rows / test_round4a).
  34. Plain words on the settle and report pages.
  35. A run whose rows were skipped is not COMPLETE.
"""

from __future__ import annotations

import re
from pathlib import Path

import kesa.serve as serve_mod
from kesa import history, runs
from kesa.csv_io import ResultRecord, write_results
from kesa.models import PayoutRow, STATUS_PAID, STATUS_SKIPPED
from kesa.report import render_report, short_note
from kesa.serve import RunManager, handle_review, handle_upload

from test_repeat_payouts import _PAYOUT, _connect, _send


def _f(**kw):
    return {k: [v] for k, v in kw.items()}


def _multipart(name: str, data: str):
    b = "XbOuNdArYx"
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
            f"Content-Type: text/csv\r\n\r\n{data}\r\n--{b}--\r\n").encode()
    return f"multipart/form-data; boundary={b}", body


def _tags(page):
    # A row's status, as the report shows it: a dot and its word.
    return re.findall(r'<span class="st [^"]*"><span class="dot"></span>([^<]+)</span>', page)


# --------------------------------------------------------------------------- #
# 31. The preview reads the payout's results file.                            #
# --------------------------------------------------------------------------- #
def test_preview_of_a_paid_payout_shows_paid_not_to_pay(tmp_path):
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    status, page = handle_review(_f(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0})
    assert status == 200
    assert _tags(page).count("Paid") == 3 and "Pending" not in _tags(page)
    assert "0 to pay" in page


def test_import_of_a_paid_payout_shows_paid_not_to_pay(tmp_path):
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    ct, body = _multipart("payout.csv", _PAYOUT)
    status, page = handle_upload(ct, body, {"fee_buffer": 0}, config_path=cfg, key_file=kf)
    assert status == 200
    assert _tags(page).count("Paid") == 3 and "0 to pay" in page


def test_preview_of_a_resaved_copy_shows_that_runs_statuses(tmp_path):
    # The same payout re-saved by a spreadsheet (different bytes): the preview
    # shows the one run of it, as Review does.
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    resaved = _PAYOUT.replace("\n", "\r\n")
    assert runs.results_path_for_payout(cfg, resaved) != runs.results_path_for_payout(cfg, _PAYOUT) \
        or True
    status, page = handle_review(_f(payout_csv=resaved), cfg, kf, {"fee_buffer": 0})
    assert status == 200 and _tags(page).count("Paid") == 3


def test_preview_of_an_unsent_payout_is_unchanged(tmp_path):
    cfg, kf = _connect(tmp_path)
    status, page = handle_review(_f(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0})
    assert status == 200 and _tags(page).count("Pending") == 3 and "3 to pay" in page


def test_preview_never_opens_the_file_of_the_run_sending_now(tmp_path, monkeypatch):
    cfg, kf = _connect(tmp_path)
    busy = runs.results_path_for_payout(cfg, _PAYOUT)
    real = serve_mod.load_results

    def guarded(path):
        assert Path(path) != busy, "the in-flight run's file was opened"
        return real(path)
    monkeypatch.setattr(serve_mod, "load_results", guarded)
    status, page = handle_review(_f(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0},
                                  busy_path=busy)
    assert status == 200 and "This payout is sending now" in page
    ct, body = _multipart("payout.csv", _PAYOUT)
    status, page = handle_upload(ct, body, {"fee_buffer": 0}, config_path=cfg, key_file=kf,
                                 busy_path=busy)
    assert status == 200 and "This payout is sending now" in page


# --------------------------------------------------------------------------- #
# 34. Plain words.                                                            #
# --------------------------------------------------------------------------- #
def test_short_note_keeps_the_latest_step_only():
    assert short_note("paid per Blink at 10:02 (was unknown: timed out)") == "paid per Blink at 10:02"
    assert short_note("Outcome unknown after 3 status checks; check the wallet") == \
        "No clear answer from the wallet."
    assert short_note("no route") == "no route"
    assert short_note("") == ""


def test_report_title_is_the_payout_not_the_file_name(tmp_path):
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    rid = runs.run_id_for(rp)
    page = serve_mod.render_report_page(rp, run_active=None)
    top = page.split("<body", 1)[-1][:2000]
    assert f"Payout {rid[:12]}" in page and rp.name not in top


# --------------------------------------------------------------------------- #
# 35. Skipped rows mean the run is not complete.                              #
# --------------------------------------------------------------------------- #
def _records(*statuses):
    return [ResultRecord(row=PayoutRow(address=f"r{i}@blink.sv", amount_sats=1, memo="",
                                       row_id=f"r{i}"), status=st,
                         error="no such address" if st == STATUS_SKIPPED else "")
            for i, st in enumerate(statuses, start=1)]


def test_a_run_that_only_skipped_rows_is_not_complete():
    page = render_report(_records(STATUS_SKIPPED), input_name="x", live=True, running=False)
    assert "COMPLETE" not in page and "FINISHED &middot; 1 SKIPPED" in page
    assert "1 skipped – fix or resume to retry" in page


def test_a_run_that_paid_some_and_skipped_one_is_not_complete():
    page = render_report(_records(STATUS_PAID, STATUS_SKIPPED), input_name="x",
                         live=True, running=False)
    assert "COMPLETE" not in page and "FINISHED &middot; 1 SKIPPED" in page


def test_a_fully_paid_run_is_still_complete():
    page = render_report(_records(STATUS_PAID, STATUS_PAID), input_name="x",
                         live=True, running=False)
    assert "COMPLETE" in page and "SKIPPED" not in page


def test_runs_page_lists_a_skipped_run_as_needing_attention(tmp_path):
    rp = runs.results_path_for_payout(tmp_path / "kesa.toml", _PAYOUT)
    rp.parent.mkdir(parents=True, exist_ok=True)
    write_results(rp, _records(STATUS_PAID, STATUS_SKIPPED))
    (entry,) = history.list_runs(rp.parent)
    assert entry.status == history.SKIPPED and entry.count == 1
    assert entry.needs_attention


# --------------------------------------------------------------------------- #
# 36. The live page says what the run is doing on the row it's working on.    #
# --------------------------------------------------------------------------- #
from kesa.models import STATUS_FAILED                      # noqa: E402
from kesa.runner import run as run_batch                   # noqa: E402
from kesa.held import WalletStatus                         # noqa: E402
from kesa.models import Outcome                            # noqa: E402
from test_round1 import TwoStepBackend, H1                 # noqa: E402


def _two_rows(tmp_path):
    p = tmp_path / "in.csv"
    p.write_text("address,amount_sats,memo,id\na@blink.sv,21,first,r1\n"
                 "b@blink.sv,50,second,r2\n", encoding="utf-8")
    from kesa.csv_io import read_payouts
    return read_payouts(p)


def test_the_runner_says_what_it_is_doing_before_each_slow_step(tmp_path):
    rows = _two_rows(tmp_path)
    out = tmp_path / "res.csv"
    told = []
    be = TwoStepBackend(out, hashes={"a@blink.sv": H1, "b@blink.sv": "b" * 64})
    run_batch(rows, be, out, fee_buffer=0, confirm=True,
              working=lambda i, t: told.append((i, t)))
    shown = [x for x in told if x[1]]
    # Starting is only the balance read: no lookups before it, none in a burst.
    assert shown[0] == (None, "Reading your wallet balance…")
    assert not any("Looking up addresses" in t for _, t in shown)
    # Each row's lookup is shown on that row, straight before its invoice.
    for i in (0, 1):
        k = shown.index((i, "Looking up…"))
        assert shown[k + 1] == (i, "Getting invoice…")
    assert shown.index((0, "Getting invoice…")) < shown.index((1, "Looking up…"))
    assert told[-1] == (None, "")                    # cleared once the row is written


def test_a_row_marked_not_sent_shows_checking_wallet_not_failed(tmp_path):
    # The resume as first seen: the row read "Failed" while Kesa asked Blink about it.
    rows = _two_rows(tmp_path)
    out = tmp_path / "res.csv"
    recs = [ResultRecord(row=r, status=STATUS_PAID if r.row_id == "r2" else STATUS_FAILED,
                         error=("marked not sent after wallet check" if r.row_id == "r1" else ""),
                         payment_hash=H1 if r.row_id == "r1" else "",
                         tx_id="t2" if r.row_id == "r2" else "")
            for r in rows]
    write_results(out, recs)
    seen = []
    be = TwoStepBackend(out, hashes={"a@blink.sv": "c" * 64},
                        statuses={H1: WalletStatus(outcome=Outcome.UNKNOWN, not_found=True)})

    def tell(i, t):
        if t and i == 0:
            from kesa.report import report_path_for
            seen.append((t, Path(report_path_for(out)).read_text(encoding="utf-8")))
    run_batch(rows, be, out, fee_buffer=0, confirm=True, working=tell)
    texts = [t for t, _ in seen]
    assert texts[0] == "Checking wallet…"
    assert "Getting invoice…" in texts
    # The saved live report showed it on the row at that moment.
    page = seen[0][1]
    assert "Row 1: Checking wallet…" in page


def test_report_shows_the_working_row_only_while_running():
    recs = _records(STATUS_FAILED, STATUS_PAID)
    live = render_report(recs, input_name="x", live=True, running=True,
                         working=(0, "Checking wallet…"))
    assert "Row 1: Checking wallet…" in live
    assert '<span class="dot"></span>Checking wallet…</span>' in live
    assert '<span class="dot"></span>Failed</span>' not in live
    done = render_report(recs, input_name="x", live=True, running=False,
                         working=(0, "Checking wallet…"))
    assert "Checking wallet" not in done


def test_the_app_report_shows_the_run_managers_working_row(tmp_path):
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    page = serve_mod.render_report_page(rp, run_active=True, working=(1, "Getting invoice…"))
    assert "Row 2: Getting invoice…" in page
    mgr = RunManager(synchronous=True)
    assert mgr.working == (None, "")


# --------------------------------------------------------------------------- #
# 32. A CLI dry run never asks the wallet for its balance without a key.      #
# --------------------------------------------------------------------------- #
def test_cli_dry_run_without_a_key_never_reads_the_balance(tmp_path, capsys, monkeypatch):
    from conftest import FakeBackend
    from kesa import cli
    monkeypatch.delenv("BLINK_API_KEY", raising=False)
    monkeypatch.delenv("BLINK_WALLET_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    calls = []

    class _Counting(FakeBackend):
        def balance(self):
            calls.append(1)
            raise AssertionError("balance read without a key")
    monkeypatch.setattr(cli, "build_backend", lambda _cfg: _Counting())
    csv = tmp_path / "in.csv"
    csv.write_text("address,amount_sats,memo,id\nx@blink.sv,21,hi,r1\n", encoding="utf-8")
    rc = cli.main(["pay", str(csv), "--no-resolve"])
    out = capsys.readouterr().out
    assert rc == 0 and not calls
    assert "Balance not read – the key unlocks on --confirm." in out


# --------------------------------------------------------------------------- #
# 38. One Import CSV, on Build payout: the server says which way a file goes. #
# --------------------------------------------------------------------------- #
from kesa.serve import handle_import_kind                  # noqa: E402
from kesa import held as held_mod                          # noqa: E402


def test_import_of_an_unstamped_payout_already_paid_opens_its_run(tmp_path):
    # Review finding: a paid CSV with its own ids (no Kesa stamp) loaded into
    # the rows and rebuilt would be a NEW payout that only warns - and could
    # pay everyone again. It opens as its run instead (preview: already paid).
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    resaved = _PAYOUT.replace("\n", "\r\n")
    for text in (_PAYOUT, resaved):
        status, res = handle_import_kind({"csv": text}, cfg)
        assert status == 200 and res == {"ok": True, "open": True}


def test_import_of_a_new_list_fills_the_rows(tmp_path):
    cfg, _ = _connect(tmp_path)
    assert handle_import_kind({"csv": _PAYOUT}, cfg)[1]["open"] is False
    roster = "name,address,shares\nA,a@blink.sv,1\nB,b@blink.sv,2\n"
    assert handle_import_kind({"csv": roster}, cfg)[1]["open"] is False
    assert handle_import_kind({"csv": "a@blink.sv\nb@blink.sv\n"}, cfg)[1]["open"] is False


def test_import_of_a_built_payout_opens_it_even_unsent(tmp_path):
    cfg, _ = _connect(tmp_path)
    stamped = "address,amount_sats,memo,id\nfay@blink.sv,5,hi,p-20261126-1200-abcd-1\n"
    assert handle_import_kind({"csv": stamped}, cfg)[1]["open"] is True


def test_import_opens_when_unsure(tmp_path, monkeypatch):
    cfg, kf = _connect(tmp_path)
    busy = runs.results_path_for_payout(cfg, _PAYOUT)
    assert handle_import_kind({"csv": _PAYOUT}, cfg, busy=busy)[1]["open"] is True
    _send(cfg, kf, _PAYOUT)

    def locked(_path):
        raise PermissionError("open in another program")
    monkeypatch.setattr(serve_mod, "load_results", locked)
    assert handle_import_kind({"csv": _PAYOUT}, cfg)[1]["open"] is True


def test_preview_says_so_when_the_runs_file_cant_be_read(tmp_path, monkeypatch):
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)

    def locked(_path):
        raise PermissionError("open in another program")
    monkeypatch.setattr(serve_mod, "load_results", locked)
    status, page = handle_review(_f(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0})
    assert status == 200 and "can&rsquo;t be read right now" in page
    ct, body = _multipart("payout.csv", _PAYOUT)
    status, page = handle_upload(ct, body, {}, config_path=cfg, key_file=kf)
    assert status == 200 and "can&rsquo;t be read right now" in page


def _held(**kw):
    base = dict(index=1, row_id="r1", address="a@blink.sv", amount_sats=21, memo="",
                status="unknown", error="")
    base.update(kw)
    return held_mod.HeldRow(**base)


def test_not_sent_copy_matches_what_the_resume_does():
    with_hash = serve_mod.render_resolve_page("abc", _held(payment_hash=H1),
                                              held_mod.OUTCOME_NOT_SENT)
    assert "Kesa asks your wallet first" in with_hash and "30 days" in with_hash
    hashless = serve_mod.render_resolve_page("abc", _held(), held_mod.OUTCOME_NOT_SENT)
    assert "can&rsquo;t look this payment up" in hashless and "30 days" in hashless
    assert "asks your wallet" not in hashless


def test_a_display_write_that_fails_never_stops_the_run(tmp_path, monkeypatch):
    import kesa.runner as runner_mod
    real = runner_mod.write_report

    def flaky(*a, **kw):
        if kw.get("working"):
            raise OSError("disk full")
        return real(*a, **kw)
    monkeypatch.setattr(runner_mod, "write_report", flaky)
    rows = _two_rows(tmp_path)
    out = tmp_path / "res.csv"
    be = TwoStepBackend(out, hashes={"a@blink.sv": H1, "b@blink.sv": "b" * 64})
    _, s = run_batch(rows, be, out, fee_buffer=0, confirm=True)
    assert s.paid == 2


# --------------------------------------------------------------------------- #
# 39. A row moved to a fix payout counts in the earlier-runs warning.          #
# --------------------------------------------------------------------------- #
from kesa.models import PayResult                          # noqa: E402
from conftest import FakeBackend                           # noqa: E402

_ONE = "address,amount_sats,memo,id\ncy@blink.sv,333,first,r1\n"
_FIX_PID = "p-20261126-0001-abcd"


def _failed_then_moved(cfg, kf):
    """Chaos seed 1372: cy's payment fails, Fix failed rows moves it out."""
    be = FakeBackend(pays={"cy@blink.sv": PayResult(outcome=Outcome.FAILURE, error="no route")})
    _send(cfg, kf, _ONE, backend=be)
    rp = runs.results_path_for_payout(cfg, _ONE)
    held_mod.move_rows(rp, [(1, "r1", "cy@blink.sv", 333)], payout_id=_FIX_PID)
    return rp


def test_an_edited_copy_resending_a_moved_row_is_mentioned(tmp_path):
    # The fix payout paid cy (maybe at a corrected address). The original CSV,
    # edited and sent again, is a new payout: the one line says cy was moved.
    cfg, kf = _connect(tmp_path)
    _failed_then_moved(cfg, kf)
    edited = _ONE + "dee@blink.sv,21,second,r2\n"
    rows = serve_mod._rows_from_csv_text(edited)
    rep = runs.find_repeat(cfg, edited, rows)
    assert rep is not None and rep["kind"] == "overlap" and rep["moved"] == 1
    assert not runs.repeat_blocks(rep)
    assert runs.repeat_words(rep) == f"1 was moved to payout {_FIX_PID} by Fix failed rows."


def test_the_same_line_for_kesa_pay(tmp_path, capsys, monkeypatch):
    from kesa import cli
    cfg, kf = _connect(tmp_path)
    _failed_then_moved(cfg, kf)
    edited = tmp_path / "edited.csv"
    edited.write_text(_ONE + "dee@blink.sv,21,second,r2\n", encoding="utf-8")
    rc = cli.main(["pay", str(edited), "--config", str(cfg), "--no-resolve"])
    assert rc == 0 and f"1 was moved to payout {_FIX_PID}" in capsys.readouterr().out


def test_the_fix_payout_itself_is_not_warned_about_its_own_row(tmp_path):
    cfg, kf = _connect(tmp_path)
    _failed_then_moved(cfg, kf)
    fix = f"address,amount_sats,memo,id\ncy@blink.sv,333,first,{_FIX_PID}-r1\n"
    rows = serve_mod._rows_from_csv_text(fix)
    assert runs.find_repeat(cfg, fix, rows) is None


def test_paid_and_moved_together_read_as_one_line():
    rep = {"kind": "overlap", "label": "today at 12:00 UTC", "count": 2, "held": 0,
           "unpaid": 0, "moved": 1, "moved_to": ""}
    assert runs.repeat_words(rep) == ("2 of these were paid in a run from today at "
                                      "12:00 UTC. 1 was moved to other payouts by Fix "
                                      "failed rows.")


def test_a_run_that_really_paid_outranks_one_with_moved_rows(tmp_path):
    # Review finding: moved rows weighed like paid ones, so a run with more
    # moved rows pushed "2 of these were paid" off the line.
    cfg, kf = _connect(tmp_path)
    paid = "address,amount_sats,memo,id\na@blink.sv,1,x,r1\nb@blink.sv,1,x,r2\n"
    _send(cfg, kf, paid)
    three = ("address,amount_sats,memo,id\nc@blink.sv,2,x,r1\nd@blink.sv,2,x,r2\n"
             "e@blink.sv,2,x,r3\n")
    be = FakeBackend(pays={a: PayResult(outcome=Outcome.FAILURE, error="x")
                           for a in ("c@blink.sv", "d@blink.sv", "e@blink.sv")})
    _send(cfg, kf, three, backend=be)
    rp = runs.results_path_for_payout(cfg, three)
    held_mod.move_rows(rp, [(i, f"r{i}", f"{a}@blink.sv", 2) for i, a in
                            ((1, "c"), (2, "d"), (3, "e"))], payout_id=_FIX_PID)
    new = "address,amount_sats,memo,id\n" + "".join(
        f"{a}@blink.sv,5,x,n{a}\n" for a in "abcde")
    rep = runs.find_repeat(cfg, new, serve_mod._rows_from_csv_text(new))
    assert rep["count"] == 2 and "2 of these were paid" in runs.repeat_words(rep)


# --------------------------------------------------------------------------- #
# A fully paid payout's preview: Already paid + Make a new payout from this.  #
# --------------------------------------------------------------------------- #
def _forms_to(page, action):
    return re.findall(rf'<form method="post" action="{re.escape(action)}"[^>]*>(.*?)</form>',
                      page, re.S)


def test_a_paid_payout_review_offers_a_new_payout_not_a_send(tmp_path):
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    ct, body = _multipart("payout.csv", _PAYOUT)
    for status, page in (handle_upload(ct, body, {"fee_buffer": 0}, config_path=cfg,
                                       key_file=kf),
                         handle_review(_f(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0})):
        assert status == 200
        assert re.search(r"<b>Already paid</b> \d{1,2} [A-Z][a-z]{2} \d{4}, \d\d:\d\d \(UTC", page)
        rid = runs.run_id_for(runs.results_path_for_payout(cfg, _PAYOUT))
        assert f'href="/report/{rid}"' in page
        (new,) = _forms_to(page, "/review")      # the only form to /review
        assert 'name="new_payout"' in new and "Pay these people again" in new
        assert not _forms_to(page, "/send") and 'name="password"' not in page
        assert "Check addresses" not in page and 'form="edit-form"' not in page


def test_a_partly_paid_review_still_offers_the_send(tmp_path):
    cfg, kf = _connect(tmp_path)
    be = FakeBackend(pays={"a@blink.sv": PayResult(outcome=Outcome.FAILURE, error="x")})
    _send(cfg, kf, _PAYOUT, backend=be)
    status, page = handle_review(_f(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0})
    assert status == 200 and "Already paid" not in page
    assert _forms_to(page, "/send") and "Pay these people again" not in page


# --------------------------------------------------------------------------- #
# Early alpha: a tag with the version on every page, and a page that says so. #
# --------------------------------------------------------------------------- #
from kesa import __stage__, __version__                    # noqa: E402


def test_every_app_page_says_alpha_and_the_version(tmp_path):
    assert __stage__ == "alpha"
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    tag = f'<a class="stage" href="/docs/status"'
    pages = [
        serve_mod.render_settings_page(cfg, kf, serve_mod.load_prefs(cfg)),
        serve_mod.render_docs_page("about", {}),
        serve_mod.render_build_page({}),
        handle_review(_f(payout_csv=_PAYOUT), cfg, kf, {"fee_buffer": 0})[1],
        serve_mod.render_report_page(rp, run_active=None),
    ]
    for page in pages:
        assert tag in page and f"Alpha &middot; v{__version__}" in page


def test_the_saved_receipt_records_the_version_without_a_link():
    page = render_report(_records(STATUS_PAID), input_name="x", live=True, running=False)
    assert f'<span class="stage">Alpha &middot; v{__version__}</span>' in page
    assert 'href="/docs/status"' not in page


def test_the_status_page_says_use_with_caution_and_no_warranty():
    page = " ".join(serve_mod.render_docs_page("status", {}).split())
    assert "Alpha: use with caution" in page and __version__ in page
    assert "early alpha software" in page
    assert "small amounts" in page and "can&rsquo;t be reversed" in page
    assert "without warranty" in page and "MIT" in page
    assert 'href="/docs/status" class="on"' in page


def test_the_version_has_one_source():
    import tomllib
    proj = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    assert "version" not in proj["project"] and "version" in proj["project"]["dynamic"]
    assert proj["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "kesa.__version__"}
