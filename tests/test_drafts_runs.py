"""Drafts (a payout being built survives leaving the page) and the Runs list.

Offline only. Every send goes through a MOCK backend; ZERO real sends. The money
path (handle_send, RunManager, the runner) is driven as-is, never changed here.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import threading
import time
import urllib.parse
from html import unescape
from pathlib import Path

import pytest

from kesa import runs  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from kesa import timefmt  # noqa: E402
from conftest import FakeBackend, reviewed

import kesa.history as history
import kesa.serve as serve_mod
from kesa import drafts as drafts_mod
from kesa.csv_io import ResultRecord, write_results
from kesa.models import PayoutRow
from kesa.serve import (HOST, RunManager, build_server,
                        current_draft_notice, handle_send,
                        render_draft_continue, render_runs_page, save_draft_quietly)

_ROSTER = ("name,address,amount_sats\n"
           "Alice,a@blink.sv,500\n"
           "Bob,b@blink.sv,750\n"
           "Carol,c@blink.sv,500\n")
_KEY = "blink_secret_key_DRAFTS_never_stored"
_PW = "pw-drafts-never-stored"
_PID_RE = r"p-\d{8}-\d{4}-[a-z0-9]{4}"


def _form(**kw):
    return {k: [v] for k, v in kw.items()}


# --------------------------------------------------------------------------- #
# A real loopback server on a throwaway config.                               #
# --------------------------------------------------------------------------- #
class _App:
    def __init__(self, tmp_path, run_manager=None):
        self.cfg = tmp_path / "kesa.toml"
        self.kf = tmp_path / "kesa.key.enc"
        self.httpd = build_server(None, port=0, config_path=self.cfg, key_file=self.kf,
                                  run_manager=run_manager or RunManager(synchronous=True))
        self.port = self.httpd.server_address[1]
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.t.start()
        self._token = None

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.t.join(timeout=5)

    def raw(self, method, path, fields=None):
        conn = http.client.HTTPConnection(HOST, self.port, timeout=5)
        body = urllib.parse.urlencode(fields).encode() if fields is not None else None
        headers = {"Host": f"127.0.0.1:{self.port}"}
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        conn.request(method, path, body=body, headers=headers)
        r = conn.getresponse()
        out = r.status, r.read().decode("utf-8"), dict(r.getheaders())
        conn.close()
        return out

    def get(self, path):
        status, page, _ = self.raw("GET", path)
        return status, page

    def token(self):
        if self._token is None:
            _, page = self.get("/")
            self._token = re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)
        return self._token

    def post(self, path, **fields):
        fields.setdefault("csrf_token", self.token())
        return self.raw("POST", path, fields)


@pytest.fixture
def app(tmp_path):
    a = _App(tmp_path)
    yield a
    a.close()


def _hidden_csv(page):
    m = re.search(r'<textarea name="payout_csv" hidden>(.*?)</textarea>', page, re.S)
    return unescape(m.group(1)) if m else None


def _draft_files(cfg):
    d = Path(cfg).parent / "drafts"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def _build(app, roster=_ROSTER, **extra):
    # A build over a different saved draft asks first; these tests answer yes
    # (test_round4b covers the question itself).
    extra.setdefault("replace", "1")
    status, _, headers = app.post("/build", roster=roster, mode="payroll", pot="",
                                  memo_template="", **extra)
    # Built -> a redirect to that draft's own Review (a GET), so a reload never
    # resends the form.
    loc = headers.get("Location", "")
    assert status == 303 and re.fullmatch(r"/build\?draft=" + _PID_RE, loc), loc
    status, page = app.get(loc)
    assert status == 200 and "<h1>Review and send</h1>" in page
    return page


# --------------------------------------------------------------------------- #
# Drafts: saved, continued, discarded, retired.                               #
# --------------------------------------------------------------------------- #
def test_build_saves_a_draft_keyed_by_payout_id(app):
    page = _build(app)
    csv_text = _hidden_csv(page)
    pid = re.search(_PID_RE, csv_text).group(0)
    assert _draft_files(app.cfg) == [f"{pid}.json"]
    data = json.loads((app.cfg.parent / "drafts" / f"{pid}.json").read_text("utf-8"))
    assert data["step"] == "built" and data["id"] == pid
    assert data["payout_csv"] == csv_text
    assert data["builder"]["roster"] == _ROSTER and data["builder"]["mode"] == "payroll"


def test_build_and_home_show_the_continue_line(app):
    page = _build(app)
    pid = re.search(_PID_RE, _hidden_csv(page)).group(0)
    for path in ("/build", "/"):
        _, page = app.get(path)
        assert f"Continue your payout <code>{pid}</code> (3 recipients, 1,750 sats)" in page
        assert f'href="/build?draft={pid}"' in page
        assert 'action="/draft/discard"' in page
    _, home = app.get("/")
    assert 'name="back" value="home"' in home


def test_no_line_without_a_draft(app):
    _, page = app.get("/build")
    assert "Continue your payout" not in page
    _, page = app.get("/")
    assert "Continue your payout" not in page


def test_continue_lands_on_the_built_payout_with_the_same_bytes(app):
    built = _build(app)
    csv_text = _hidden_csv(built)
    pid = re.search(_PID_RE, csv_text).group(0)
    status, page = app.get(f"/build?draft={pid}")
    assert status == 200 and "<h1>Review and send</h1>" in page
    assert _hidden_csv(page) == csv_text                   # byte for byte
    # No wallet on this config: Review says connect one and has no send form.
    assert '<a href="/settings">Connect a wallet</a> to send.' in page
    assert 'action="/send"' not in page
    # The builder's input rides along, so Edit brings the rows back.
    assert 'name="b_roster"' in page and 'id="edit-form"' in page


def test_draft_bytes_survive_crlf_and_unicode(tmp_path):
    cfg = tmp_path / "kesa.toml"
    csv_text = ("address,amount_sats,memo,id\r\n"
                "a@blink.sv,21,Café – \"quoted\",p-20261125-1200-abcd-1\r\n")
    d = save_draft_quietly(cfg, step=drafts_mod.STEP_BUILT, payout_csv=csv_text)
    assert d is not None and d.draft_id == "p-20261125-1200-abcd"
    page = render_draft_continue(cfg, d.draft_id, {})
    assert _hidden_csv(page) == csv_text
    # Same bytes = same results file, so resume and the repeat checks still match.
    assert (runs.results_path_for_payout(cfg, _hidden_csv(page))
            == runs.results_path_for_payout(cfg, csv_text))


def test_edit_saves_the_builder_input_and_continue_reopens_the_builder(app):
    _build(app)
    roster2 = _ROSTER + "Dan,d@blink.sv,100\n"
    status, page, _ = app.post("/build", edit="1", roster=roster2, mode="even",
                               pot="999", memo_template="June {name}")
    assert status == 200 and "Build a payout" in page
    files = _draft_files(app.cfg)
    assert len(files) == 1                                 # one current draft
    data = json.loads((app.cfg.parent / "drafts" / files[0]).read_text("utf-8"))
    assert data["step"] == "builder" and data["payout_csv"] is None
    assert data["builder"] == {"roster": roster2, "mode": "even", "pot": "999",
                               "memo_template": "June {name}"}
    # Home offers it; Build payout opens the rows straight away (round 4).
    _, page = app.get("/")
    assert "Continue your payout (4 recipients, 999 sats)" in page
    did = files[0][:-len(".json")]
    _, page = app.get("/build")
    assert f'id="draft_id" value="{did}"' in page and "Continue your payout" not in page
    _, page = app.get(f"/build?draft={did}")
    assert "Build a payout" in page and "Review and send" not in page
    roster = re.search(r'<textarea name="roster" id="roster" hidden>(.*?)</textarea>',
                       page, re.S).group(1)
    assert unescape(roster) == roster2
    assert 'id="mode" value="even"' in page and 'value="999"' in page
    assert "Continue your payout" not in page              # already continuing


def test_a_new_build_replaces_the_draft(app):
    first = re.search(_PID_RE, _hidden_csv(_build(app))).group(0)
    time.sleep(0.01)
    second = re.search(_PID_RE, _hidden_csv(_build(app))).group(0)
    assert _draft_files(app.cfg) == [f"{second}.json"]
    assert first != second
    # A stale Continue link for the old draft falls back to the plain builder.
    _, page = app.get(f"/build?draft={first}")
    assert "Build a payout" in page and f"<code>{second}</code>" in page


def test_discard_deletes_the_draft_and_returns(app):
    pid = re.search(_PID_RE, _hidden_csv(_build(app))).group(0)
    status, _, headers = app.post("/draft/discard", draft=pid, back="home")
    assert status == 303 and headers["Location"] == "/"
    assert _draft_files(app.cfg) == []
    pid = re.search(_PID_RE, _hidden_csv(_build(app))).group(0)
    status, _, headers = app.post("/draft/discard", draft=pid, back="elsewhere")
    assert status == 303 and headers["Location"] == "/build"
    assert _draft_files(app.cfg) == []


def test_discard_needs_the_session_token(app):
    pid = re.search(_PID_RE, _hidden_csv(_build(app))).group(0)
    status, _, _ = app.post("/draft/discard", draft=pid, csrf_token="nope")
    assert status == 403
    assert _draft_files(app.cfg) == [f"{pid}.json"]


def test_a_failed_build_keeps_the_input_as_a_draft(app):
    bad = "name,address,amount_sats\nAlice,a@blink.sv,notanumber\n"
    status, page, _ = app.post("/build", roster=bad, mode="payroll", pot="",
                               memo_template="")
    assert status == 200 and "Could not build that" in page
    files = _draft_files(app.cfg)
    assert len(files) == 1
    _, page = app.get("/")
    assert "Continue your payout</span>" in page           # no numbers: not buildable
    _, page = app.get("/build")                            # the rows come back
    assert "notanumber" in page


def test_new_payout_from_a_paid_one_is_kept_as_a_draft(tmp_path):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    old = ("address,amount_sats,memo,id\n"
           "a@blink.sv,21,,p-20261101-0900-abcd-1\n")
    # Its run paid every row (only then is it offered again: can_pay_again).
    (row,) = serve_mod._rows_from_csv_text(old)
    write_results(runs.results_path_for_payout(cfg, old),
                  [ResultRecord(row=row, status="paid", fee_sats="0",
                                settled_at="2026-11-01T09:05:00Z")])
    status, page = serve_mod.handle_review(_form(payout_csv=old, new_payout="1"), cfg, kf, {})
    assert status == 200
    csv_text = _hidden_csv(page)
    pid = re.search(_PID_RE, csv_text).group(0)
    assert pid != "p-20261101-0900-abcd"
    assert _draft_files(cfg) == [f"{pid}.json"]
    cont = render_draft_continue(cfg, pid, {})
    assert "<h1>Review and send</h1>" in cont and _hidden_csv(cont) == csv_text
    assert 'id="edit-form"' in cont                         # its rows, as Set amounts


# --------------------------------------------------------------------------- #
# A draft can never send; it is retired once a run starts.                    #
# --------------------------------------------------------------------------- #
def test_continuing_never_offers_a_send(app):
    pid = re.search(_PID_RE, _hidden_csv(_build(app))).group(0)
    _, page = app.get(f"/build?draft={pid}")
    assert 'action="/send"' not in page and 'type="password"' not in page


def test_a_draft_is_retired_once_its_payout_has_a_results_file(tmp_path):
    cfg = tmp_path / "kesa.toml"
    csv_text = ("address,amount_sats,memo,id\n"
                "a@blink.sv,21,,p-20261125-1200-abcd-1\n")
    save_draft_quietly(cfg, step=drafts_mod.STEP_BUILT, payout_csv=csv_text)
    assert "Continue your payout" in current_draft_notice(cfg)
    rp = runs.results_path_for_payout(cfg, csv_text)
    rp.parent.mkdir()
    rp.write_text("address,amount_sats,memo,id,status\n", encoding="utf-8")
    assert current_draft_notice(cfg) == ""
    assert _draft_files(cfg) == []                         # deleted, not just hidden


def test_sending_a_continued_draft_retires_it(tmp_path):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    serve_mod.handle_setup({"api_key": _KEY, "wallet_id": "w1", "backend": "blink",
                            "api_url": "https://api.blink.sv/graphql",
                            "password": _PW}, cfg, kf)
    _, csv_text = serve_mod.build_payout_from_form(_form(roster=_ROSTER, mode="payroll"), {})
    save_draft_quietly(cfg, step=drafts_mod.STEP_BUILT, payout_csv=csv_text,
                       builder={"roster": _ROSTER, "mode": "payroll"})
    pid = re.search(_PID_RE, csv_text).group(0)
    sent = _hidden_csv(render_draft_continue(cfg, pid, {}))
    be = FakeBackend()
    result, _ = handle_send(reviewed(_form(payout_csv=sent, password=_PW, confirm="send"), cfg),
                            cfg, kf, {"fee_buffer": 0}, RunManager(synchronous=True),
                            backend_builder=lambda *a, **k: be)
    assert result == "redirect" and len(be.pay_calls) == 3
    assert current_draft_notice(cfg) == "" and _draft_files(cfg) == []


def test_a_draft_is_hidden_not_deleted_while_its_run_is_in_flight(tmp_path):
    cfg = tmp_path / "kesa.toml"
    csv_text = ("address,amount_sats,memo,id\n"
                "a@blink.sv,21,,p-20261125-1200-abcd-1\n")
    save_draft_quietly(cfg, step=drafts_mod.STEP_BUILT, payout_csv=csv_text)
    busy = runs.results_path_for_payout(cfg, csv_text)          # not written yet
    assert current_draft_notice(cfg, busy=busy) == ""
    assert "Build a payout" in render_draft_continue(cfg, "p-20261125-1200-abcd", {},
                                                     busy=busy)
    assert _draft_files(cfg) == ["p-20261125-1200-abcd.json"]
    # A preflight refusal writes no results file: the draft is back.
    assert "Continue your payout" in current_draft_notice(cfg)


# --------------------------------------------------------------------------- #
# No secrets, no traversal, atomic.                                           #
# --------------------------------------------------------------------------- #
def test_drafts_never_hold_secrets(app):
    serve_mod.handle_setup({"api_key": _KEY, "wallet_id": "w1", "backend": "blink",
                            "api_url": "https://api.blink.sv/graphql",
                            "password": _PW}, app.cfg, app.kf)
    _build(app, password=_PW, api_key=_KEY, confirm="send")   # stray fields
    app.post("/build", edit="1", roster=_ROSTER, mode="payroll", pot="",
             memo_template="", password=_PW, api_key=_KEY)
    files = list((app.cfg.parent / "drafts").iterdir())
    assert files
    for f in files:
        text = f.read_text("utf-8")
        assert _KEY not in text and _PW not in text
        assert app.token() not in text                     # nor the session token
        data = json.loads(text)
        assert set(data) == {"version", "id", "step", "saved_at", "builder",
                             "payout_csv", "from_run"}
        assert set(data["builder"]) == set(drafts_mod.BUILDER_KEYS) - {"payout_id"}


@pytest.mark.parametrize("bad", [
    "../kesa", "..\\kesa", "p-20261125-1200-abcd/../../kesa", "/etc/passwd",
    "C:\\Windows\\win.ini", "p-20261125-1200-abcd.json", "p-20261125-1200-ABCD",
    "p-20261125-1200-abcd\n", "", "p-２０261125-1200-abcd",
])
def test_draft_ids_cannot_name_another_file(tmp_path, bad):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "kesa.json").write_text("{}", encoding="utf-8")
    assert drafts_mod.load_draft(cfg, bad) is None
    assert drafts_mod.discard_draft(cfg, bad) is False
    with pytest.raises(drafts_mod.DraftError):
        drafts_mod.save_draft(cfg, draft_id=bad, step="builder",
                              builder={"roster": "a@blink.sv,1\n"})
    assert cfg.exists() and (tmp_path / "kesa.json").exists()
    assert "Build a payout" in render_draft_continue(cfg, bad, {})


def test_traversal_over_http_touches_nothing(app):
    (app.cfg.parent / "kesa.json").write_text("{}", encoding="utf-8")
    app.cfg.write_text("x = 1\n", encoding="utf-8")
    for bad in ("../kesa", "..%2Fkesa", "%2E%2E%2Fkesa.toml"):
        status, page = app.get(f"/build?draft={bad}")
        assert status == 200 and "Build a payout" in page
        status, _, _ = app.post("/draft/discard", draft=urllib.parse.unquote(bad))
        assert status == 303
    assert app.cfg.exists() and (app.cfg.parent / "kesa.json").exists()


def test_save_is_atomic_and_leaves_no_temp_files(tmp_path):
    cfg = tmp_path / "kesa.toml"
    for i in range(3):
        save_draft_quietly(cfg, step=drafts_mod.STEP_BUILDER,
                           builder={"roster": f"a@blink.sv,{i + 1}\n"})
    names = _draft_files(cfg)
    assert len(names) == 1 and names[0].endswith(".json")
    assert not any(n.endswith(".tmp") for n in names)


def test_a_corrupt_or_foreign_draft_file_is_ignored(tmp_path):
    cfg = tmp_path / "kesa.toml"
    d = tmp_path / "drafts"
    d.mkdir()
    (d / "p-20261125-1200-abcd.json").write_text("{not json", encoding="utf-8")
    (d / "p-20261125-1200-abce.json").write_text(json.dumps(
        {"id": "p-20261125-1200-zzzz", "step": "built", "payout_csv": "x"}), "utf-8")
    (d / "p-20261125-1200-abcf.json").write_text(json.dumps(
        {"id": "p-20261125-1200-abcf", "step": "send", "payout_csv": "x"}), "utf-8")
    (d / "notes.json").write_text("{}", encoding="utf-8")
    assert drafts_mod.current_draft(cfg) is None
    assert current_draft_notice(cfg) == ""


def test_drafts_folder_in_the_way_means_no_draft_not_an_error(app):
    (app.cfg.parent / "drafts").write_text("not a folder", encoding="utf-8")
    # The build still works: with no draft saved there is no address to send
    # the browser to, so Review comes straight back (no redirect).
    status, page, headers = app.post("/build", roster=_ROSTER, mode="payroll", pot="",
                                     memo_template="", replace="1")
    assert status == 200 and "Location" not in headers
    assert "<h1>Review and send</h1>" in page
    _, page = app.get("/build")
    assert "Continue your payout" not in page


# --------------------------------------------------------------------------- #
# The Runs list.                                                              #
# --------------------------------------------------------------------------- #
def _write_run(cfg, pid, statuses, *, settled=None, amount=100, mtime=None):
    rows = [PayoutRow(address=f"r{i}@blink.sv", amount_sats=amount, memo="",
                      row_id=f"{pid}-{i}" if pid else "", line_no=i)
            for i in range(1, len(statuses) + 1)]
    csv_text = serve_mod.payout_rows_to_csv(rows)
    path = runs.results_path_for_payout(cfg, csv_text)
    recs = [ResultRecord(row=r, status=s,
                         settled_at=(settled if s == "paid" and settled else ""))
            for r, s in zip(rows, statuses)]
    write_results(path, recs)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path, runs.run_id_for(path)


def test_runs_lists_every_run_newest_first_with_status_and_links(tmp_path):
    cfg = tmp_path / "kesa.toml"
    _, old = _write_run(cfg, "p-20261101-0900-aaaa", ["paid"] * 3,
                        settled="2026-11-01T09:05:00+00:00")
    _, mid = _write_run(cfg, "p-20261110-0900-bbbb", ["paid", "unknown", "sending"],
                        settled="2026-11-10T09:05:00+00:00")
    _, new = _write_run(cfg, "p-20261120-0900-cccc", ["paid", "failed"],
                        settled="2026-11-20T09:05:00+00:00")
    _, stop = _write_run(cfg, None, ["", ""], mtime=time.mktime(
        (2026, 11, 15, 12, 0, 0, 0, 0, -1)))
    (tmp_path / "runs" / "other.results.csv").write_text("x", encoding="utf-8")
    (tmp_path / "runs" / f"kesa-run-{old}.report.html").write_text("x", encoding="utf-8")

    runs = history.list_runs(tmp_path / "runs")
    assert [r.run_id for r in runs] == [new, stop, mid, old]
    by = {r.run_id: r for r in runs}
    assert (by[old].status, by[old].paid, by[old].total, by[old].total_sats) == (
        history.COMPLETE, 3, 3, 300)
    assert (by[mid].status, by[mid].count) == (history.HELD, 2)
    assert (by[new].status, by[new].count) == (history.FAILED, 1)
    assert by[stop].status == history.STOPPED and not by[stop].paid_date
    assert by[old].payout_id == "p-20261101-0900-aaaa"

    page = render_runs_page(cfg, {})
    for rid in (old, mid, new, stop):
        assert f'href="/report/{rid}"' in page and f'href="/results/{rid}.csv"' in page
    assert ">Complete<" in page and '<span class="tag hold">2 held</span>' in page
    assert '<span class="tag bad">1 failed</span>' in page and ">Stopped<" in page
    assert ">100 / 200<" in page                           # sent / total when short
    assert timefmt.day_time(datetime(2026, 11, 1, 9, 5, tzinfo=timezone.utc)) in page
    assert "3 / 3" in page and "300" in page
    assert f">Payout {stop[:12]}<" in page              # no payout id: its run id, short
    assert f">kesa-run-{stop}.results.csv<" not in page
    assert "other.results.csv" not in page
    assert page.index("p-20261120-0900-cccc") < page.index("p-20261101-0900-aaaa")
    assert "—" not in page                                 # en dashes only


def test_runs_never_opens_the_in_flight_file(tmp_path, monkeypatch):
    cfg = tmp_path / "kesa.toml"
    busy, busy_id = _write_run(cfg, "p-20261125-1000-dddd", ["paid", "sending", ""])
    _, done_id = _write_run(cfg, "p-20261124-1000-eeee", ["paid"],
                            settled="2026-11-24T10:00:00+00:00")
    opened = []
    real = history.load_results

    def spy(path):
        opened.append(Path(path).name)
        return real(path)
    monkeypatch.setattr(history, "load_results", spy)
    runs = history.list_runs(tmp_path / "runs", busy=busy)
    assert busy.name not in opened and f"kesa-run-{done_id}.results.csv" in opened
    assert runs[0].run_id == busy_id and runs[0].status == history.LIVE
    page = render_runs_page(cfg, {}, busy=busy, running=True)
    assert busy.name not in opened
    assert "A run is in progress" in page and ">Sending<" in page
    assert f'href="/results/{busy_id}.csv"' not in page    # not while it is written


def test_runs_over_http_skips_the_live_runs_file(tmp_path, monkeypatch):
    cfg = tmp_path / "kesa.toml"
    busy, _ = _write_run(cfg, "p-20261125-1000-dddd", ["paid", "sending"])
    mgr = RunManager()
    mgr.state, mgr.results_path = "running", busy           # a run in flight
    opened = []
    real = history.load_results
    monkeypatch.setattr(history, "load_results",
                        lambda p: (opened.append(Path(p).name), real(p))[1])
    a = _App(tmp_path, run_manager=mgr)
    try:
        status, page = a.get("/runs")
        assert status == 200 and ">Sending<" in page and "A run is in progress" in page
        assert busy.name not in opened
    finally:
        a.close()


def test_runs_page_empty_nav_and_unreadable(tmp_path, monkeypatch):
    cfg = tmp_path / "kesa.toml"
    page = render_runs_page(cfg, {})
    assert "No runs yet." in page
    nav = page.split('<nav class="nav">', 1)[1].split("</nav>", 1)[0]
    assert '<a href="/runs" class="on">Runs</a>' in nav and ">Report<" not in nav
    path, rid = _write_run(cfg, "p-20261125-1000-ffff", ["paid"])
    monkeypatch.setattr(history, "MAX_FILE_BYTES", 10)
    page = render_runs_page(cfg, {})
    assert ">Unreadable<" in page and f'href="/report/{rid}"' not in page


def test_a_single_runs_report_marks_the_runs_tab(tmp_path):
    cfg = tmp_path / "kesa.toml"
    path, _ = _write_run(cfg, "p-20261125-1000-gggg", ["paid"],
                         settled="2026-11-25T10:00:00+00:00")
    page = serve_mod.render_report_page(path, run_active=False)
    assert '<a href="/runs" class="on">Runs</a>' in page


# --------------------------------------------------------------------------- #
# Review fixes.                                                               #
# --------------------------------------------------------------------------- #
def test_an_edit_draft_is_retired_when_the_payout_it_came_from_is_sent(app):
    """Build P, Edit (builder draft), then P is sent from another page: the
    builder draft must not keep inviting a rebuild that pays everyone again."""
    built = _build(app)
    csv_text = _hidden_csv(built)
    m = re.search(r'<form method="post" action="/build" id="edit-form">(.*?)</form>',
                  built, re.S)
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"',
                             m.group(1)))
    run_id = runs.run_id_for(runs.results_path_for_payout(app.cfg, csv_text))
    assert fields["from_run"] == run_id
    status, page, _ = app.post("/build", edit="1", roster=_ROSTER, mode="payroll",
                               pot="", memo_template="", from_run=run_id)
    assert f'name="from_run" value="{run_id}"' in page    # carried by the builder
    data = json.loads((app.cfg.parent / "drafts" / _draft_files(app.cfg)[0])
                      .read_text("utf-8"))
    assert data["step"] == "builder" and data["from_run"] == run_id
    # While P is the run in flight the line is hidden, not deleted.
    busy = runs.results_path_for_payout(app.cfg, csv_text)
    assert current_draft_notice(app.cfg, busy=busy) == ""
    assert len(_draft_files(app.cfg)) == 1
    # P gets a results file (sent from the other page): the Edit draft retires.
    busy.parent.mkdir(exist_ok=True)
    busy.write_text("address,amount_sats,memo,id,status\n", encoding="utf-8")
    _, page = app.get("/build")
    assert "Continue your payout" not in page and _draft_files(app.cfg) == []


def test_review_edit_form_carries_the_source_run(tmp_path):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    serve_mod.handle_setup({"api_key": _KEY, "wallet_id": "w1", "backend": "blink",
                            "api_url": "https://api.blink.sv/graphql",
                            "password": _PW}, cfg, kf)
    csv_text = "address,amount_sats,memo,id\na@blink.sv,21,,r1\n"
    run_id = runs.run_id_for(runs.results_path_for_payout(cfg, csv_text))
    _, rev = serve_mod.handle_review(_form(payout_csv=csv_text), cfg, kf, {})
    assert f'name="from_run" value="{run_id}"' in rev


def test_a_bad_from_run_is_dropped(tmp_path):
    cfg = tmp_path / "kesa.toml"
    d = save_draft_quietly(cfg, step=drafts_mod.STEP_BUILDER,
                           builder={"roster": "a@blink.sv,1\n"}, from_run="../../x")
    assert d is not None and d.from_run is None
    assert 'name="from_run"' not in serve_mod.render_build_page({}, from_run="<b>")


def test_a_failed_save_leaves_no_older_draft_standing_in(tmp_path, monkeypatch):
    cfg = tmp_path / "kesa.toml"
    save_draft_quietly(cfg, step=drafts_mod.STEP_BUILDER,
                       builder={"roster": "a@blink.sv,1\n"})
    assert len(_draft_files(cfg)) == 1

    def locked(*a, **k):
        raise PermissionError("held open by another process")
    monkeypatch.setattr(drafts_mod.os, "replace", locked)
    assert save_draft_quietly(cfg, step=drafts_mod.STEP_BUILDER,
                              builder={"roster": "b@blink.sv,2\n"}) is None
    assert _draft_files(cfg) == []                         # no stale draft offered


def test_an_unwritable_value_is_no_draft_not_a_crash(tmp_path):
    cfg = tmp_path / "kesa.toml"
    lone_surrogate = chr(0xD800)
    assert save_draft_quietly(cfg, step=drafts_mod.STEP_BUILDER,
                              builder={"roster": f"a@blink.sv,1 {lone_surrogate}\n"}) is None
    assert not any(n.endswith(".tmp") for n in _draft_files(cfg))
