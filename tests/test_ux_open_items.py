"""The UX review's last open items (25 Nov review, closed 29 Nov). All offline.

1. A count on the Runs tab when runs need attention (Home's rule).
2. Review shows a row's status as the report does: a dot and the report's word.
3. One date format: '26 Nov 2026, 14:35', its zone beside it or in the header.
4. Review highlights the Build payout tab.
5. Help links inside a task open in a side panel, beside the work.
6. Settings keeps the key file's path behind a small "Key file" toggle.
7. The live report updates in place (no whole-page reload every 2 s), and the
   saved receipt still works on its own.
8. "Pay these people again" on a fully paid run's report: Review's own flow.
9. Builder fields are named per row ("Recipient 2 address").
"""

from __future__ import annotations

import re
import threading
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

import kesa.serve as serve_mod
from kesa import runs, timefmt
from kesa.csv_io import ResultRecord, load_results, write_results
from kesa.models import PayoutRow
from kesa.planner import build_plan
from kesa.report import render_report, status_html, write_report
from kesa.serve import (HOST, RunManager, attention_count, build_server, handle_review,
                        payout_rows_to_csv, render_build_page, render_docs_page,
                        render_settings_page, with_runs_badge)

_KEY = "blink_secret_key_never_logged_UXO"
_PW = "a-good-long-password"
_PID = "p-20261129-0900-abcd"


def _f(**kw):
    return {k: [v] for k, v in kw.items()}


def _connect(tmp_path):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    _, res = serve_mod.handle_setup(
        {"api_key": _KEY, "wallet_id": "w1", "backend": "blink",
         "api_url": "https://api.blink.sv/graphql", "password": _PW}, cfg, kf)
    assert res["ok"] is True
    return cfg, kf


def _rows(n=3, who="r"):
    pid = _PID if who == "r" else f"p-20261129-0900-{who}x"
    return [PayoutRow(address=f"{who}{i}@blink.sv", amount_sats=10 * i, memo=f"m{i}",
                      row_id=f"{pid}-{i}", line_no=i) for i in range(1, n + 1)]


def _write_run(cfg, statuses, rows=None):
    rows = rows or _rows(len(statuses))
    path = runs.results_path_for_payout(cfg, payout_rows_to_csv(rows))
    write_results(path, [ResultRecord(row=r, status=s, fee_sats="0" if s == "paid" else "",
                                      settled_at="2026-11-29T07:00:00+00:00" if s == "paid"
                                      else "", error="no route" if s == "failed" else "")
                         for r, s in zip(rows, statuses)])
    return path, runs.run_id_for(path)


class _Client:
    """A real loopback server (the launch cookie comes from conftest)."""

    def __init__(self, tmp_path):
        self.cfg, self.kf = _connect(tmp_path)
        self.mgr = RunManager(synchronous=True)
        self.httpd = build_server(None, port=0, config_path=self.cfg, key_file=self.kf,
                                  run_manager=self.mgr)
        self.base = f"http://{HOST}:{self.httpd.server_address[1]}"
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.t.start()
        self.token = re.search(r'name="csrf-token" content="([^"]+)"',
                               self.get("/")).group(1)

    def get_full(self, path):
        with urllib.request.urlopen(self.base + path, timeout=60) as r:
            return r.headers, r.read().decode("utf-8")

    def get(self, path):
        return self.get_full(path)[1]

    def post(self, path, form):
        data = dict(form)
        data["csrf_token"] = [self.token]
        body = urllib.parse.urlencode(data, doseq=True).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=body, method="POST",
                                     headers={"Content-Type":
                                              "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read().decode("utf-8")

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.t.join(timeout=5)


@pytest.fixture
def client(tmp_path):
    c = _Client(tmp_path)
    yield c
    c.close()


def _nav(page):
    return re.search(r'<nav class="nav">.*?</nav>', page, re.S).group(0)


# --------------------------------------------------------------------------- #
# 1. The Runs tab's count.                                                    #
# --------------------------------------------------------------------------- #
def test_runs_badge_markup():
    page = '<nav class="nav"><a href="/">Home</a><a href="/runs" class="on">Runs</a></nav>'
    out = with_runs_badge(page, 2)
    # Read aloud: "Runs, 2 need attention".
    assert ('<a href="/runs" class="on">Runs<span class="nb"><span class="sr">, </span>2'
            '<span class="sr"> need attention</span></span></a>') in out
    assert "1<span class=\"sr\"> needs attention" in with_runs_badge(page, 1)
    assert with_runs_badge(page, 0) == page
    # Only the nav's tab: a /runs link elsewhere is left alone.
    other = '<p><a href="/runs">Runs</a></p>' + page
    assert with_runs_badge(other, 1).startswith('<p><a href="/runs">Runs</a></p>')


def test_attention_count_follows_homes_rule_and_skips_the_run_sending(tmp_path):
    cfg = tmp_path / "kesa.toml"
    assert attention_count(cfg) == 0                       # no runs/ yet
    _write_run(cfg, ["paid", "paid"])                      # complete: nothing to do
    assert attention_count(cfg) == 0
    held, _ = _write_run(cfg, ["paid", "unknown"], _rows(2, "s"))
    assert attention_count(cfg) == 1
    assert len(serve_mod.runs_needing_attention(cfg)) == 1
    # The run sending now is never read, nor counted.
    assert attention_count(cfg, busy=held) == 0


def test_attention_count_is_cached_until_a_run_file_changes(tmp_path, monkeypatch):
    cfg = tmp_path / "kesa.toml"
    path, _ = _write_run(cfg, ["paid", "failed"])
    calls = []
    real = serve_mod.history.list_runs
    monkeypatch.setattr(serve_mod.history, "list_runs",
                        lambda *a, **k: calls.append(1) or real(*a, **k))
    assert attention_count(cfg) == 1 and attention_count(cfg) == 1
    assert len(calls) == 1                                  # read once
    _write_run(cfg, ["paid", "paid"], _rows(2, "s"))        # a new run file
    assert attention_count(cfg) == 1 and len(calls) == 2


def test_attention_count_retries_an_unreadable_file_after_a_short_while(tmp_path, monkeypatch):
    # A file that can't be read is held for a short while (one that stays
    # unreadable must not make every page re-read the folder), then asked again.
    cfg = tmp_path / "kesa.toml"
    path, _ = _write_run(cfg, ["paid", "failed"])
    real = serve_mod.history._summarise
    broken, reads, clock = [True], [0], [1000.0]

    def flaky(*a, **k):
        reads[0] += 1
        if broken[0]:
            raise OSError("in use")
        return real(*a, **k)
    monkeypatch.setattr(serve_mod.history, "_summarise", flaky)
    import time as _time

    class _Clock:                      # serve's own time, with a fake monotonic
        def __getattr__(self, name):
            return getattr(_time, name)

        def monotonic(self):
            return clock[0]
    monkeypatch.setattr(serve_mod, "time", _Clock())
    assert attention_count(cfg) == 0           # unreadable just now: not counted
    assert attention_count(cfg) == 0 and reads[0] == 1   # held: the folder isn't re-read
    broken[0] = False
    clock[0] += serve_mod._ATTENTION_RETRY_SECONDS + 1
    assert attention_count(cfg) == 1 and reads[0] == 2   # asked again after the wait
    assert attention_count(cfg) == 1 and reads[0] == 2   # now cached for good


def test_served_pages_show_the_count_on_the_runs_tab(client):
    assert 'class="nb"' not in client.get("/")
    _, rid = _write_run(client.cfg, ["paid", "failed", "unknown"])
    for path in ("/", "/build", "/settings", "/runs", "/docs/safety", f"/report/{rid}"):
        nav = _nav(client.get(path))
        assert re.search(r'<a href="/runs"[^>]*>Runs<span class="nb"><span class="sr">, '
                         r'</span>1<span class="sr"> needs attention</span></span></a>',
                         nav), path
    assert ".nav .nb{" in client.get("/static/app.css")
    assert ".nav .nb{" in client.get(f"/report/{rid}")      # the report's own CSS


def test_the_wallet_dropdown_is_drawn_by_kesa_not_the_system_theme(client):
    # WebKitGTK (kesa app on Linux) drew the native, light select under Kesa's
    # light text: the chosen wallet was unreadable (iMac test, 30 Nov 2026).
    css = client.get("/static/app.css")
    rule = re.search(r"\.field select\{([^}]*)\}", css).group(1)
    assert "-webkit-appearance:none" in rule and "appearance:none" in rule
    assert "linear-gradient" in rule                         # its own caret, no image
    assert ".field select option{background:var(--field);color:var(--ink)}" in css
    assert '<select id="backend"' in client.get("/settings")
    # Every control the engine draws itself (tick boxes, number boxes, the
    # file button, the dropdown's list, scrollbars) is drawn dark too.
    assert re.search(r"html\{[^}]*color-scheme:dark", css)


def test_the_confirm_tick_box_is_drawn_by_kesa(client):
    # The tick before sending was a tiny grey box (13 px) on Windows, and on
    # Linux the theme's white box with a green tick (30 Nov 2026): Kesa draws it.
    css = client.get("/static/app.css")
    rule = re.search(r"\.field input\[type=checkbox\]\{([^}]*)\}", css).group(1)
    assert "appearance:none" in rule and "width:16px" in rule and "height:16px" in rule
    assert "background:var(--field)" in rule
    ticked = re.search(r"\.field input\[type=checkbox\]:checked\{([^}]*)\}", css).group(1)
    assert "background:var(--brand)" in ticked and "data:image/svg+xml" in ticked
    assert ".field input[type=checkbox]:focus-visible{outline:2px solid var(--brand)" in css
    # Windows high contrast: the system draws it again, so the tick never vanishes.
    assert ("@media(forced-colors:active){.field input[type=checkbox]"
            "{-webkit-appearance:auto;appearance:auto}}") in css


# --------------------------------------------------------------------------- #
# 2. Review's statuses look and read like the report's.                       #
# --------------------------------------------------------------------------- #
def test_review_uses_the_reports_status_style_and_words(tmp_path):
    cfg, kf = _connect(tmp_path)
    rows = _rows(5)
    csv_text = payout_rows_to_csv(rows)
    path = runs.results_path_for_payout(cfg, csv_text)
    write_results(path, [
        ResultRecord(row=rows[0], status="paid", fee_sats="0",
                     settled_at="2026-11-29T07:00:00+00:00"),
        ResultRecord(row=rows[1], status="unknown", error="timed out"),
        ResultRecord(row=rows[2], status="failed", error="no route"),
        ResultRecord(row=rows[3], status="given-up", error="given up by you"),
        ResultRecord(row=rows[4], status="")])
    _, page = handle_review(_f(payout_csv=csv_text), cfg, kf, {})
    table = re.search(r'<table class="plan">.*?</table>', page, re.S).group(0)
    for label, cls in (("Paid", "paid"), ("Held", "unknown"), ("Failed", "failed"),
                       ("Given up", "unknown"), ("Pending", "pending")):
        assert status_html(label, cls) in table, label
    assert 'class="tag' not in table
    assert '<span class="st paid"><span class="dot"></span>Paid</span>' in table
    # The same CSS as the report, scoped to the badge (never a table cell).
    css = serve_mod._PAGE_CSS
    assert "span.st .dot{" in css and "--amber:#E0A42B" in css
    assert "\n.st{" not in css


def test_review_invalid_row_reads_skipped(tmp_path):
    cfg, kf = _connect(tmp_path)
    rows = _rows(2)
    plan = build_plan(rows, backend=None, prior={}, resolve=False,
                      exclude={rows[1].key(): "no such address"})
    table = serve_mod._plan_table(plan)
    assert status_html("Skipped", "skipped") in table and "no such address" in table
    assert status_html("Pending", "pending") in table


# --------------------------------------------------------------------------- #
# 3. One date format.                                                         #
# --------------------------------------------------------------------------- #
def test_one_date_format():
    when = datetime(2026, 11, 26, 12, 35, tzinfo=timezone.utc)
    w = timefmt.local(when)
    assert timefmt.day_time(when) == f"{w.day} {w:%b %Y}, {w:%H:%M}"
    assert timefmt.stamp(when) == f"{timefmt.day_time(when)} ({timefmt.zone(when)})"
    assert re.fullmatch(r"\d{1,2} [A-Z][a-z]{2} \d{4}, \d\d:\d\d \(UTC[^)]*\)",
                        timefmt.stamp(when))
    # The other two formats are gone.
    assert not hasattr(timefmt, "short") and not hasattr(timefmt, "label")


def test_dates_on_screen_use_it(tmp_path):
    cfg, kf = _connect(tmp_path)
    when = datetime(2026, 11, 29, 7, 0, tzinfo=timezone.utc)
    path, _ = _write_run(cfg, ["paid", "paid"])
    # Review: "Already paid <stamp>".
    _, page = handle_review(_f(payout_csv=payout_rows_to_csv(_rows(2))), cfg, kf, {})
    assert f"<b>Already paid</b> {timefmt.stamp(when)} &middot;" in page
    # Runs: the column's dates, the zone in its header.
    runs_page = serve_mod.render_runs_page(cfg, {})
    assert f">{timefmt.day_time(when)}</td>" in runs_page
    assert f"<th>Date ({timefmt.zone()})</th>" in runs_page
    # The report: "Paid <stamp>".
    rep = render_report(list(load_results(path).values()), input_name="x", live=True,
                        running=False)
    assert f"Paid {timefmt.stamp(when)}" in rep
    # A held row: "Tried <stamp>".
    from kesa import held as held_mod
    row = held_mod.HeldRow(index=1, row_id="", address="a@blink.sv", amount_sats=1, memo="",
                           status="unknown", error="", tx_id="",
                           attempted_at="2026-11-29T07:00:00Z")
    assert serve_mod._held_when(row) == f"Tried {timefmt.stamp(when)}"


# --------------------------------------------------------------------------- #
# 4. Review belongs to Build payout.                                          #
# --------------------------------------------------------------------------- #
def test_review_highlights_build_payout(tmp_path):
    cfg, kf = _connect(tmp_path)
    _, page = handle_review(_f(payout_csv=payout_rows_to_csv(_rows(2))), cfg, kf, {})
    assert '<a href="/build" class="on">Build payout</a>' in _nav(page)
    assert page.count('class="on"') >= 1
    assert '<a href="/build" class="on">' in _nav(serve_mod._unreadable_run_page({}))
    assert '<a href="/build" class="on">' in _nav(serve_mod._send_error_page("x"))


# --------------------------------------------------------------------------- #
# 5. Help beside the work.                                                    #
# --------------------------------------------------------------------------- #
def test_in_task_help_links_open_in_the_panel(tmp_path):
    build = render_build_page({})
    assert build.count('<a href="/docs/build#leftover" data-help>Leftover sats?</a>') == 2
    assert '<h2 id="leftover">Leftover sats</h2>' in render_docs_page("build", {})
    cfg, kf = _connect(tmp_path)
    settings = render_settings_page(cfg, kf, serve_mod.load_prefs(cfg))
    for href in ("/docs/nwc", "/docs/blink", "/docs/questions#forgot", "/docs/safety#big"):
        assert f'<a href="{href}" data-help>' in settings, href
    js = serve_mod._APP_JS
    assert "function wireHelp()" in js and "wireHelp();" in js
    # Only the app's own docs pages, and nothing inserted as raw markup.
    assert r"/^\/docs(?:\/[a-z]+)?(?:#[a-z-]*)?$/" in js
    assert ".innerHTML" not in js
    css = serve_mod._PAGE_CSS
    assert ".help{position:fixed" in css and "body.helping{padding-right:400px}" in css


def test_docs_pages_keep_their_content_in_one_doc_block():
    # The panel takes the page's .doc block: one per page, holding the topic.
    for topic in serve_mod._DOC_TOPICS:
        page = render_docs_page(topic, {})
        assert page.count('<div class="doc">') == 1, topic


# --------------------------------------------------------------------------- #
# 6. The key file's path, out of the way.                                     #
# --------------------------------------------------------------------------- #
def test_settings_shows_the_key_file_only_behind_its_toggle(tmp_path):
    cfg, kf = _connect(tmp_path)
    page = render_settings_page(cfg, kf, serve_mod.load_prefs(cfg))
    assert '<td class="k">Key file</td>' not in page
    toggle = re.search(r'<details class="adv" id="key-file">.*?</details>', page, re.S).group(0)
    assert "<summary>Key file</summary>" in toggle and str(kf) in toggle
    assert page.count(str(kf)) == 1
    # No key file yet: no toggle.
    fresh = tmp_path / "other"
    fresh.mkdir()
    assert 'id="key-file"' not in render_settings_page(
        fresh / "kesa.toml", fresh / "kesa.key.enc", serve_mod.load_prefs(fresh / "kesa.toml"))


def test_wrong_current_password_points_at_the_toggle_not_the_path(tmp_path):
    cfg, kf = _connect(tmp_path)
    _, res = serve_mod.handle_connect(
        {"api_key": _KEY, "wallet_id": "w1", "backend": "blink", "password": _PW,
         "current_password": "not-the-password-x"}, cfg, kf)
    assert res["ok"] is False and "The current password is wrong" in res["error"]
    assert "Delete kesa.key.enc (Key file, above) and connect again." in res["error"]
    assert str(kf.parent) not in res["error"]


def test_docs_say_where_to_find_the_key_file():
    # "Forgotten your password" (the Questions page); disconnecting uses
    # Remove this wallet instead.
    page = render_docs_page("questions", {})
    assert "(Settings shows where it is" not in page          # the old pointer
    assert page.count("<b>Key file</b> in Settings") == 1
    disconnect = page[page.index('id="disconnect"'):page.index('id="feedback"')]
    disconnect = " ".join(disconnect.split())
    assert "Remove this wallet</b>" in disconnect and "kesa key remove" in disconnect


def _in_app_help_links(tmp_path):
    """Every docs link the app shows inside a task (data-help), on every
    screen and state that has them."""
    cfg, kf = _connect(tmp_path)
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    screens = [render_build_page({}, mode=m) for m in ("payroll", "even", "weighted")]
    screens.append(render_settings_page(cfg, kf, serve_mod.load_prefs(cfg)))
    screens.append(render_settings_page(fresh / "kesa.toml", fresh / "kesa.key.enc",
                                        serve_mod.load_prefs(fresh / "kesa.toml")))
    return sorted({h for page in screens
                   for h in re.findall(r'<a href="([^"]+)" data-help>', page)})


def _target_exists(href):
    topic, _, anchor = href[len("/docs/"):].partition("#")
    if topic not in serve_mod._DOC_TOPICS:
        return False
    page = render_docs_page(topic, {})
    return not anchor or f'id="{anchor}"' in page


def test_every_in_app_help_link_finds_its_page_and_section(tmp_path):
    links = _in_app_help_links(tmp_path)
    # The ones this app has today (a new one is checked the same way).
    for want in ("/docs/build#leftover", "/docs/nwc", "/docs/blink",
                 "/docs/questions#forgot", "/docs/safety#big"):
        assert want in links, want
    for href in links:
        assert _target_exists(href), href
        assert re.fullmatch(r"/docs(?:/[a-z]+)?(?:#[a-z-]*)?", href)   # the panel opens it


def test_every_docs_anchor_link_in_the_app_exists():
    # Any /docs/<page>#<section> link anywhere in the app's own text (the
    # docs' cross-links included) points at a page and section that exist.
    import inspect
    src = inspect.getsource(serve_mod)
    hrefs = set(re.findall(r'href="(/docs/[a-z]+#[a-z-]+)"', src))
    assert hrefs
    for href in sorted(hrefs):
        assert _target_exists(href), href


# --------------------------------------------------------------------------- #
# 7. The live report updates in place.                                        #
# --------------------------------------------------------------------------- #
def _live(**kw):
    recs = [ResultRecord(row=r, status=s) for r, s in zip(_rows(2), ["paid", ""])]
    return render_report(recs, input_name="x", live=True, running=True, **kw)


def test_live_report_updates_in_place_not_by_reload():
    page = _live()
    assert "<body data-poll>" in page and '<main id="rep">' in page
    # No bare refresh: only the no-script fallback.
    assert re.sub(r"<noscript>.*?</noscript>", "", page, flags=re.S).count(
        'http-equiv="refresh"') == 0
    assert '<noscript><meta http-equiv="refresh" content="2"></noscript>' in page
    assert "fetch(location.href" in page and "DOMParser" in page
    assert ".innerHTML" not in page
    # Opened from disk (file://), where fetch can't read the page: it reloads.
    assert "location.reload()" in page and r"/^https?:$/.test(location.protocol)" in page
    assert "Live – updating every 2 seconds" in page
    # An unchanged node (the Stop button) is never swapped; a request that
    # hangs is cut off; a server that stopped answering means a reload (the
    # browser then says so), never a frozen page that still looks live.
    assert "if(o.isEqualNode(n))return;" in page and "o.nodeValue=n.nodeValue" in page
    assert "ac.abort();},10000)" in page and "++fails>=3" in page
    # The script sits outside the swapped part, so a swap never brings one in.
    assert page.index('</main>') < page.index("<script>")


def test_finished_report_neither_polls_nor_refreshes(tmp_path):
    recs = [ResultRecord(row=r, status="paid", fee_sats="0") for r in _rows(2)]
    page = render_report(recs, input_name="x", live=True, running=False)
    assert "<body>" in page and "data-poll>" not in page
    assert 'http-equiv="refresh"' not in page
    # The saved receipt (the runner's file) is the same standalone page.
    out = tmp_path / "x.report.html"
    write_report(out, recs, input_name="x", live=True, running=False)
    saved = out.read_text(encoding="utf-8")
    assert "<body>" in saved and "/static/app.js" not in saved and "<nav" not in saved


def test_served_live_report_script_carries_the_nonce(client, monkeypatch):
    path, rid = _write_run(client.cfg, ["paid", ""])
    monkeypatch.setattr(serve_mod, "render_report_page",
                        lambda *a, **k: _live(app_nav=serve_mod._nav("report")))
    headers, page = client.get_full(f"/report/{rid}")
    nonce = re.search(r'<script nonce="([^"]+)">', page).group(1)
    assert f"'nonce-{nonce}'" in headers["Content-Security-Policy"]
    assert "connect-src 'self'" in headers["Content-Security-Policy"]
    assert "<body data-poll>" in page


def test_starting_before_any_row_shows_the_starting_report(client):
    # A run in flight whose rows aren't known yet: the starting report (which
    # updates in place), never a page that reloads itself.
    client.mgr.state = "running"
    client.mgr.rows = []
    try:
        page = client.get("/report")
    finally:
        client.mgr.state = "idle"
    assert "STARTING" in page and "<body data-poll>" in page
    assert "Checking your balance" not in page


# --------------------------------------------------------------------------- #
# 8. "Pay these people again" on a complete report.                          #
# --------------------------------------------------------------------------- #
def _again(page):
    # The report's and Review's offer forms (Review wraps its button in a div).
    m = re.search(r'<form method="post" action="/review">(?:(?!</form>).)*?'
                  r'Pay these people again</button>(?:</div>)?</form>', page, re.S)
    return m.group(0) if m else ""


def test_complete_report_offers_pay_these_people_again(client):
    _, rid = _write_run(client.cfg, ["paid", "paid", "paid"])
    form = _again(client.get(f"/report/{rid}"))
    assert form and '<input type="hidden" name="new_payout" value="1">' in form
    csv_text = __import__("html").unescape(
        re.search(r'<textarea name="payout_csv" hidden>(.*?)</textarea>', form, re.S).group(1))
    assert csv_text == payout_rows_to_csv(_rows(3))          # this run's own payout
    # Posting it is Review's own flow: a fresh payout id, reviewed, then sent as usual.
    page = client.post("/review", {"payout_csv": [csv_text], "new_payout": ["1"]})
    assert "<h1>Review and send</h1>" in page and 'action="/send"' in page
    assert "Send 3 payments," in page and _PID not in page
    new_id = re.search(r"<code>(p-[0-9]{8}-[0-9]{4}-[a-z0-9]+)</code>", page).group(1)
    assert new_id != _PID
    # The old run is untouched.
    assert all(r.status == "paid" for r in
               load_results(runs.results_path_for_run_id(client.cfg, rid)).values())


@pytest.mark.parametrize("statuses", [
    ["paid", "failed"], ["paid", "unknown"], ["paid", "sending"], ["paid", ""],
    ["paid", "skipped"], ["paid", "moved"], ["paid", "given-up"]])
def test_never_offered_while_a_row_is_not_paid(client, statuses):
    _, rid = _write_run(client.cfg, statuses)
    assert "Pay these people again" not in client.get(f"/report/{rid}")


def test_one_rule_for_pay_again():
    from kesa.serve import can_pay_again
    assert can_pay_again(["paid", "paid"]) and can_pay_again(iter(["paid"]))
    for bad in (["paid", "given-up"], ["paid", "moved"], ["paid", "unknown"],
                ["paid", "sending"], ["paid", "failed"], ["paid", "skipped"],
                ["paid", ""], ["given-up"], []):
        assert not can_pay_again(bad), bad


@pytest.mark.parametrize("statuses", [["paid", "given-up"], ["given-up"],
                                      ["paid", "moved"]])
def test_given_up_or_moved_rows_get_no_offer_on_either_page(client, statuses):
    # Glenn, 29 Nov: a given-up payment may have gone out - offering to pay
    # these people again could pay someone twice. Report and Review agree.
    rows = _rows(len(statuses))
    _, rid = _write_run(client.cfg, statuses, rows)
    assert "Pay these people again" not in client.get(f"/report/{rid}")
    page = client.post("/review", {"payout_csv": [payout_rows_to_csv(rows)]})
    assert "<h1>Review and send</h1>" in page
    assert "<b>Done</b>" in page or "<b>Already paid</b>" in page
    assert "Pay these people again" not in page and 'action="/send"' not in page


@pytest.mark.parametrize("statuses", [["paid", "given-up"], ["paid", "moved"],
                                      ["paid", "unknown"], ["paid", "failed"], ["paid", ""]])
def test_a_posted_pay_again_is_refused_unless_every_row_was_paid(tmp_path, statuses):
    # The offer's rule holds on the server too: a hand-made POST can't stretch it.
    cfg, kf = _connect(tmp_path)
    rows = _rows(len(statuses))
    _write_run(cfg, statuses, rows)
    status, page = handle_review(_f(payout_csv=payout_rows_to_csv(rows), new_payout="1"),
                                 cfg, kf, {})
    assert status == 400 and "Only a payout whose every row was paid" in page
    assert 'action="/send"' not in page
    drafts = cfg.parent / "drafts"
    assert not drafts.exists() or not list(drafts.glob("*"))      # no draft saved


def test_a_posted_pay_again_never_opens_the_run_sending_now(tmp_path, monkeypatch):
    cfg, kf = _connect(tmp_path)
    rows = _rows(2)
    path, _ = _write_run(cfg, ["paid", "paid"], rows)
    opened = []
    real = serve_mod.load_results
    monkeypatch.setattr(serve_mod, "load_results",
                        lambda p, *a, **k: opened.append(Path(p)) or real(p, *a, **k))
    status, page = handle_review(_f(payout_csv=payout_rows_to_csv(rows), new_payout="1"),
                                 cfg, kf, {}, busy_path=path)
    assert status == 400 and Path(path) not in opened


def test_reviews_own_offer_works_after_it_swapped_in_the_runs_csv(client):
    # The same paid payout re-saved by a spreadsheet (a memo changed, CRLF):
    # Review shows that run's view and offers it again; posting the offer as
    # a browser does (CRLF) gives a fresh Review with a send form.
    rows = _rows(2)
    _write_run(client.cfg, ["paid", "paid"], rows)
    resaved = (payout_rows_to_csv(rows).replace("m1", "edited")
               .replace("\r\n", "\n").replace("\n", "\r\n"))
    page = client.post("/review", {"payout_csv": [resaved]})
    form = _again(page)
    assert form, "Review should offer it for the run it found"
    csv_text = __import__("html").unescape(
        re.search(r'<textarea name="payout_csv" hidden>(.*?)</textarea>', form, re.S).group(1))
    as_browser = csv_text.replace("\r\n", "\n").replace("\n", "\r\n")
    again = client.post("/review", {"payout_csv": [as_browser], "new_payout": ["1"]})
    assert 'action="/send"' in again and "Send 2 payments," in again and _PID not in again


def test_a_posted_pay_again_of_a_payout_with_no_run_is_refused(tmp_path):
    cfg, kf = _connect(tmp_path)
    status, page = handle_review(_f(payout_csv=payout_rows_to_csv(_rows(2)), new_payout="1"),
                                 cfg, kf, {})
    assert status == 400 and 'action="/send"' not in page


def test_not_offered_while_a_run_is_sending(client):
    _, rid = _write_run(client.cfg, ["paid", "paid"])
    client.mgr.state = "running"
    try:
        assert "Pay these people again" not in client.get(f"/report/{rid}")
    finally:
        client.mgr.state = "idle"


def test_not_offered_for_a_file_that_is_not_this_runs_payout(client, tmp_path):
    # A results file whose rows don't rebuild to its own name (hand-renamed or
    # edited) gets no offer: it could only ever repeat a different payout.
    path, rid = _write_run(client.cfg, ["paid", "paid"])
    text = path.read_text(encoding="utf-8").replace("r1@blink.sv", "zz@blink.sv")
    path.write_text(text, encoding="utf-8")
    assert "Pay these people again" not in client.get(f"/report/{rid}")


def test_pay_again_runs_the_new_payout_checks_on_review(tmp_path):
    # A paid run whose text today's new-payout rules refuse (a formula cell):
    # Review says so, rather than a send form Send would refuse.
    cfg, kf = _connect(tmp_path)
    rows = _rows(2)
    rows[1].memo = "=HYPERLINK(1)"
    _write_run(cfg, ["paid", "paid"], rows)
    status, page = handle_review(_f(payout_csv=payout_rows_to_csv(rows), new_payout="1"),
                                 cfg, kf, {})
    assert status == 400 and 'action="/send"' not in page and "formula" in page


def test_review_offers_it_under_the_same_name(tmp_path):
    cfg, kf = _connect(tmp_path)
    _write_run(cfg, ["paid", "paid"])
    _, page = handle_review(_f(payout_csv=payout_rows_to_csv(_rows(2))), cfg, kf, {})
    assert "Pay these people again" in page and "Make a new payout" not in page
    assert "<b>Pay these people again</b>" in render_docs_page("runs", {})
    # Quiet, as on the report: never the highlighted button.
    assert '<button class="btn ghost" type="submit">Pay these people again</button>' in page


# --------------------------------------------------------------------------- #
# 9. Builder fields named per row.                                            #
# --------------------------------------------------------------------------- #
def test_builder_fields_are_named_per_row():
    js = serve_mod._APP_JS
    # Only filled rows are numbered (a blank row is dropped on Build), so the
    # number is the one Review and the report show; a blank row is "New recipient".
    assert "var num=used(tr) ? ++k : 0;" in js
    assert "who=num ? 'Recipient '+num+' ' : 'New recipient '" in js
    for part in ("who+'name'", "who+'address'", "who+(m==='weighted'?'shares':'amount (sats)')",
                 "'Remove recipient '+num", "'Remove this empty row'",
                 "tr.querySelector('td.n').textContent=now;",
                 "var hold=tr.contains(document.activeElement) && (!was)!==(!now);"):
        assert part in js, part
    # Renumbered on every paint, which every add / remove / load runs.
    paint = js[js.index("function paint(){"):js.index("function validate(){")]
    assert "rows().forEach(function(tr, i){" in paint


# --------------------------------------------------------------------------- #
# Builder: row numbers, even rows, and Review at its own address after Build. #
# --------------------------------------------------------------------------- #
def test_builder_has_a_number_column_and_even_field_heights():
    page = serve_mod.render_build_page({})
    assert '<th class="c-num" aria-hidden="true">#</th>' in page
    css = serve_mod._PAGE_CSS
    # One line height for every builder field, so a monospace address box is
    # exactly as tall as the name and amount boxes beside it.
    assert "padding:9px 10px;font:14px var(--sans);line-height:20px}" in css
    assert "table.rows td.n{" in css and "table.rows td.ca{" in css
    js = serve_mod._APP_JS
    assert "tdI=el('td','n')" in js and "tdI.setAttribute('aria-hidden','true')" in js


def test_a_build_names_its_review_address(tmp_path):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text("", encoding="utf-8")
    url = []
    page = serve_mod.handle_build(_f(roster="name,address,amount_sats\nThandi,thandi@blink.sv,1000\n",
                                     mode="payroll",
                                     pot="", memo_template="", replace="1"),
                                  cfg, {}, built_url=url)
    assert "<h1>Review and send</h1>" in page
    assert len(url) == 1 and re.fullmatch(r"/build\?draft=p-\d{8}-\d{4}-[a-z0-9]{4}", url[0])


def test_a_refused_build_names_no_address(tmp_path):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text("", encoding="utf-8")
    url = []
    page = serve_mod.handle_build(_f(roster="name,address,amount_sats\nThandi,not an address,1000\n",
                                     mode="payroll",
                                     pot="", memo_template="", replace="1"),
                                  cfg, {}, built_url=url)
    assert url == [] and "Build a payout" in page


def test_docs_sections_land_below_the_pinned_bar():
    css, js = serve_mod._PAGE_CSS, serve_mod._APP_JS
    assert ".doc [id]{scroll-margin-top:calc(var(--topbar-h,152px) + 16px)}" in css
    assert "function wireAnchors(){" in js and "wireAnchors();" in js
    assert "setProperty('--topbar-h'" in js


def test_questions_explain_the_name():
    page = serve_mod.render_docs_page("questions", {})
    assert '<h2 id="name">Why the name Kesa?</h2>' in page and "Igbo" in page


# --------------------------------------------------------------------------- #
# Re-review fixes (29 Nov): redirect only to a Review that shows the same.    #
# --------------------------------------------------------------------------- #
_ROSTER3 = "name,address,amount_sats\nThandi,thandi@blink.sv,1000\nKwame,kwame@coinos.io,500\n"


def _hidden_payout(page):
    import html as _html
    m = re.search(r'<textarea name="payout_csv" hidden>(.*?)</textarea>', page, re.S)
    return _html.unescape(m.group(1))


@pytest.mark.parametrize("statuses", [["paid", "paid"], ["paid", "failed"]])
def test_rebuilding_a_payout_with_a_run_shows_its_review_not_an_empty_builder(tmp_path,
                                                                              statuses):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text("", encoding="utf-8")
    url = []
    page = serve_mod.handle_build(_f(roster=_ROSTER3, mode="payroll", pot="", memo_template="",
                                     replace="1"), cfg, {}, built_url=url)
    assert len(url) == 1                                   # a fresh payout: redirected
    csv_text = _hidden_payout(page)
    pid = re.search(r"p-\d{8}-\d{4}-[a-z0-9]{4}", csv_text).group(0)
    rows = serve_mod._rows_from_csv_text(csv_text)
    path = runs.results_path_for_payout(cfg, csv_text)
    write_results(path, [ResultRecord(row=r, status=s) for r, s in zip(rows, statuses)])
    # Edit, then Build again unchanged (the same payout id): its run exists, so
    # the draft's address would show an empty builder - Review comes back here.
    url2 = []
    page2 = serve_mod.handle_build(_f(roster=_ROSTER3, mode="payroll", pot="",
                                      memo_template="", payout_id=pid, replace="1"),
                                   cfg, {}, built_url=url2)
    assert url2 == []
    assert "<h1>Review and send</h1>" in page2
    # The run's own Review: "Already paid" for a paid run, "Resuming" otherwise.
    assert ("<b>Already paid</b>" if statuses == ["paid", "paid"] else "<b>Resuming</b>") in page2
    assert serve_mod.draft_review_url(cfg, pid) is None


def test_a_payout_sending_now_is_never_redirected(tmp_path):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text("", encoding="utf-8")
    url = []
    page = serve_mod.handle_build(_f(roster=_ROSTER3, mode="payroll", pot="", memo_template="",
                                     replace="1"), cfg, {}, built_url=url)
    csv_text = _hidden_payout(page)
    pid = re.search(r"p-\d{8}-\d{4}-[a-z0-9]{4}", csv_text).group(0)
    busy = runs.results_path_for_payout(cfg, csv_text)
    assert serve_mod.draft_review_url(cfg, pid) is not None
    assert serve_mod.draft_review_url(cfg, pid, busy) is None
    # Building it again while it sends: the "sending now" page, in place.
    url2 = []
    page2 = serve_mod.handle_build(_f(roster=_ROSTER3, mode="payroll", pot="",
                                      memo_template="", payout_id=pid, replace="1"),
                                   cfg, {}, busy=busy, built_url=url2)
    assert url2 == [] and "This payout is sending now" in page2


def test_pay_these_people_again_redirects_to_the_new_payouts_review(tmp_path):
    cfg = tmp_path / "kesa.toml"
    _connect(tmp_path)
    _write_run(cfg, ["paid", "paid"])
    csv_text = payout_rows_to_csv(_rows(2))
    url = []
    status, page = handle_review(_f(payout_csv=csv_text, new_payout="1"), cfg,
                                 tmp_path / "kesa.key.enc", {}, review_url=url)
    assert status == 200 and len(url) == 1
    new_pid = url[0].split("=", 1)[1]
    assert re.fullmatch(r"p-\d{8}-\d{4}-[a-z0-9]{4}", new_pid)
    assert new_pid not in csv_text                         # a fresh payout id
    # Refused (a row not paid): no address, nothing saved under a new id.
    _write_run(cfg, ["paid", "failed"], rows=_rows(2, who="q"))
    url2 = []
    status2, _ = handle_review(_f(payout_csv=payout_rows_to_csv(_rows(2, who="q")),
                                  new_payout="1"), cfg, tmp_path / "kesa.key.enc", {},
                               review_url=url2)
    assert status2 == 400 and url2 == []


def test_a_paid_run_ends_on_its_download_with_pay_again_quiet_under_the_table(client):
    # Glenn, 29 Nov: the highlighted button invites the reflex click, and that
    # must never be paying everyone again. The download is the main button;
    # "Pay these people again" is a quiet one under the table.
    _, rid = _write_run(client.cfg, ["paid", "paid"])
    page = client.get(f"/report/{rid}")
    top = re.search(r'<div class="acts">(.*?)</div>', page, re.S).group(1)
    assert top == f'<a class="btn" href="/results/{rid}.csv">Download results CSV</a>'
    tail = page[page.index("</table>"):page.index("</main>")]
    assert tail.index("Run complete") < tail.index('<div class="acts after">')
    assert '<button class="btn ghost" type="submit">Pay these people again</button>' in tail
    assert page.count("Pay these people again") == 1
    from kesa.report import _CSS
    assert ".acts .btn.ghost{" in _CSS


@pytest.mark.parametrize("statuses", [["paid", "failed"], ["paid", "unknown"],
                                      ["paid", ""], ["paid", "given-up"]])
def test_an_unfinished_run_keeps_the_plain_download_link(client, statuses):
    _, rid = _write_run(client.cfg, statuses)
    page = client.get(f"/report/{rid}")
    assert f'<a href="/results/{rid}.csv">Download results CSV</a>' in page
    assert 'class="btn" href="/results/' not in page and 'class="acts after"' not in page


def test_a_live_run_never_gets_a_filled_download_beside_stop(client):
    # Every row paid, but the run is still live (the instant before it ends):
    # Stop stays the only filled button and nothing sits under the table.
    path, _ = _write_run(client.cfg, ["paid", "paid"])
    client.mgr.results_path, client.mgr.state = path, "running"
    try:
        page = client.get("/report")
    finally:
        client.mgr.results_path, client.mgr.state = None, "idle"
    assert ">Stop</button>" in page
    assert '<a href="/results.csv">Download results CSV</a>' in page
    assert "Pay these people again" not in page and 'class="acts after"' not in page


def test_a_malformed_fragment_never_breaks_the_page_script():
    js = serve_mod._APP_JS
    assert "try{ id=decodeURIComponent((location.hash||'').slice(1)); }catch(e){}" in js


def test_pay_again_asks_before_replacing_a_different_saved_payout(tmp_path):
    from kesa import drafts as drafts_mod
    cfg, kf = _connect(tmp_path)
    _write_run(cfg, ["paid", "paid"])
    csv_text = payout_rows_to_csv(_rows(2))
    # An unsent payout saved in the builder (the "Continue your payout" line).
    built = []
    serve_mod.handle_build(_f(roster=_ROSTER3, mode="payroll", pot="", memo_template="",
                              replace="1"), cfg, {}, built_url=built)
    saved = drafts_mod.current_draft(cfg)
    assert saved is not None
    url = []
    status, page = handle_review(_f(payout_csv=csv_text, new_payout="1"), cfg, kf, {},
                                 review_url=url)
    assert status == 200 and url == []
    assert "Replace your saved payout" in page and "Cancel" in page
    assert 'name="replace" value="1"' in page and 'href="/report/' in page
    assert '<a href="/runs" class="on">Runs</a>' in page          # under the Runs tab
    assert drafts_mod.current_draft(cfg).draft_id == saved.draft_id      # untouched
    # Replace: the same request with replace=1 goes ahead.
    status, _ = handle_review(_f(payout_csv=csv_text, new_payout="1", replace="1"), cfg, kf,
                              {}, review_url=url)
    assert status == 200 and len(url) == 1
    assert drafts_mod.current_draft(cfg).draft_id != saved.draft_id


def test_builder_numbers_show_at_once_while_labels_wait():
    js = serve_mod._APP_JS
    paint = js[js.index("function paint(){"):js.index("function validate(){")]
    # The visible number is set before (outside) the hold; the labels inside it.
    assert paint.index("tr.querySelector('td.n').textContent=now;") < paint.index("if(!hold){")
