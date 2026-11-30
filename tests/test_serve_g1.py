"""G1 tests for `kesa serve`: build-a-payout (split builder + import) and the
dry-run preview, all money-free.

Everything here is offline. The builder, preview and balance helpers are called
directly; a few tests bind a real loopback server and drive the new routes with
urllib. A monkeypatched backend makes any send OR any unwanted network call an
immediate test failure, so the "no send, offline unless you opt in" guarantees
are enforced, not just asserted in prose.
"""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import pytest

from kesa import runs  # noqa: E402

import kesa.serve as serve_mod
from kesa.serve import (HOST, build_payout_from_form, build_server,
                        handle_review, handle_upload)

_FIXED_DATE = "2026-11-25"

_VALID_CSV = (
    "address,amount_sats,memo,id\n"
    "a@blink.sv,21,first,r1\n"
    "b@blink.sv,50,second,r2\n"
    "a@blink.sv,100,third,r3\n"   # repeated address: exercises per-address totals
)

_PAYOUT_CSV = ("address,amount_sats,memo\n"
               "a@blink.sv,21,first\nb@blink.sv,50,second\na@blink.sv,100,third\n")


def _form(**kw):
    """A urlencoded-style form dict: each value wrapped in a one-item list."""
    return {k: [v] for k, v in kw.items()}


def _built(tmp_path, csv_text, state=None):
    """A just-built payout as the app shows it: on Review (no wallet here)."""
    return serve_mod._review_of_built(csv_text, tmp_path / "kesa.toml", None, {}, state,
                                      None)


def _review(tmp_path, form, prefs=None):
    """Review of a posted form on a throwaway config (no wallet)."""
    return handle_review(form, tmp_path / "kesa.toml", tmp_path / "kesa.key.enc",
                         {} if prefs is None else prefs)


def _upload(tmp_path, ctype, body):
    return handle_upload(ctype, body, config_path=tmp_path / "kesa.toml",
                         key_file=tmp_path / "kesa.key.enc")


def _multipart(csv_text: str, filename: str = "payouts.csv"):
    boundary = "----kesatest" + uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: text/csv\r\n\r\n"
        f"{csv_text}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    return f"multipart/form-data; boundary={boundary}", body


def _get(url):
    with urllib.request.urlopen(url, timeout=60) as r:
        return r.status, r.read().decode("utf-8")


def _csrf_token(base: str) -> str:
    """Fetch a page and pull the per-session CSRF token out of its <meta> tag."""
    _, body = _get(base + "/")
    m = re.search(r'name="csrf-token" content="([^"]+)"', body)
    assert m, "served page is missing the CSRF token meta tag"
    return m.group(1)


def _post_form(url, fields, token=None):
    if token is not None:
        fields = dict(fields, csrf_token=token)
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status, r.read().decode("utf-8"), r.headers


# --------------------------------------------------------------------------- #
# The split builder form.                                                     #
# --------------------------------------------------------------------------- #
def test_build_form_payroll():
    roster = "name,address,amount_sats,memo\nAlice,alice@blink.sv,2100,Hi\nBob,bob@blink.sv,500,Yo\n"
    lines, csv_text = build_payout_from_form(
        _form(roster=roster, mode="payroll", pot="", memo_template=""), {},
        date=_FIXED_DATE)
    assert [(l.address, l.amount_sats, l.memo) for l in lines] == [
        ("alice@blink.sv", 2100, "Hi"), ("bob@blink.sv", 500, "Yo")]
    # Every build is stamped with a payout id in the id column (a new job).
    assert csv_text.splitlines()[0] == "name,address,amount_sats,memo,id"


def test_build_form_even_split_ignores_weights():
    # An explicit EVEN split must be even even when the roster has a shares column.
    roster = "address,shares\na@blink.sv,2\nb@blink.sv,1\nc@blink.sv,1\n"
    lines, _ = build_payout_from_form(
        _form(roster=roster, mode="even", pot="100"), {}, date=_FIXED_DATE)
    amounts = [l.amount_sats for l in lines]
    assert sum(amounts) == 100                 # exact
    assert max(amounts) - min(amounts) <= 1    # equal-ish, NOT weighted 50/25/25


def test_build_form_weighted_split_uses_shares():
    roster = "address,shares\na@blink.sv,2\nb@blink.sv,1\nc@blink.sv,1\n"
    lines, _ = build_payout_from_form(
        _form(roster=roster, mode="weighted", pot="100"), {}, date=_FIXED_DATE)
    assert [l.amount_sats for l in lines] == [50, 25, 25]   # exact, proportional


def test_build_form_weighted_needs_weights():
    roster = "address\na@blink.sv\nb@blink.sv\n"
    with pytest.raises(serve_mod.SplitError):
        build_payout_from_form(_form(roster=roster, mode="weighted", pot="100"), {},
                               date=_FIXED_DATE)


def test_build_form_even_needs_a_pot():
    roster = "address\na@blink.sv\nb@blink.sv\n"
    with pytest.raises(serve_mod.SplitError):
        build_payout_from_form(_form(roster=roster, mode="even", pot=""), {},
                               date=_FIXED_DATE)


def test_build_form_rejects_bad_roster():
    with pytest.raises(serve_mod.SplitError):
        build_payout_from_form(_form(roster="just one column\nfoo\n", mode="payroll"),
                               {}, date=_FIXED_DATE)


def test_build_form_memo_template_substitutes():
    roster = "name,address,amount_sats\nAlice,alice@blink.sv,100\n"
    lines, _ = build_payout_from_form(
        _form(roster=roster, mode="payroll", memo_template="Pay {date} - {name}"),
        {}, date=_FIXED_DATE)
    assert lines[0].memo == "Pay 2026-11-25 - Alice"


def test_build_result_page_surfaces_duplicate_warning(tmp_path):
    roster = "address,amount_sats\na@blink.sv,100\na@blink.sv,200\n"
    lines, csv_text = build_payout_from_form(
        _form(roster=roster, mode="payroll"), {}, date=_FIXED_DATE)
    page = _built(tmp_path, csv_text)
    assert "<h1>Review and send</h1>" in page
    assert "a@blink.sv</code> is on 2 rows" in page
    assert "300 sats in total" in page         # 100 + 200 aggregated
    assert page.count("&times;2") == 2         # both rows marked
    assert "Per-address totals" not in page


def test_duplicate_banner_caps_at_five_and_counts_the_rest(tmp_path):
    rows = "".join(f"r{i}@blink.sv,10\nr{i}@blink.sv,20\n" for i in range(8))
    lines, csv_text = build_payout_from_form(
        _form(roster="address,amount_sats\n" + rows, mode="payroll"), {},
        date=_FIXED_DATE)
    page = _built(tmp_path, csv_text)
    assert page.count(" is on 2 rows") == 5
    assert "And 3 more repeated addresses" in page
    assert page.count("&times;2") == 16        # every repeated row still marked


def test_build_result_escapes_csv_derived_content(tmp_path):
    roster = "address,amount_sats,memo\na@blink.sv,100,<b>x</b>\n"
    lines, csv_text = build_payout_from_form(
        _form(roster=roster, mode="payroll"), {}, date=_FIXED_DATE)
    page = _built(tmp_path, csv_text)
    assert "<b>x</b>" not in page
    assert "&lt;b&gt;x&lt;/b&gt;" in page


# --------------------------------------------------------------------------- #
# Review is the dry run (offline by default; opt-in read-only resolve).      #
# --------------------------------------------------------------------------- #
def test_preview_offline_makes_no_network_call(tmp_path, monkeypatch):
    # With resolve OFF Review must never build a backend.
    import kesa.backends as backends
    monkeypatch.setattr(backends, "build_backend",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("offline review must not build a backend")))
    status, page = _review(tmp_path, _form(payout_csv=_PAYOUT_CSV), {"fee_buffer": 1000})
    assert status == 200
    assert "<h1>Review and send</h1>" in page
    assert "171 sats" in page                  # 21 + 50 + 100 grand total
    assert "is on 2 rows" in page and "&times;2" in page   # a@blink.sv repeats
    assert "Check addresses" in page           # the opt-in lookup is offered
    assert "Check your balance" not in page    # sending checks the balance itself


def test_preview_rejects_empty_and_bad_csv(tmp_path):
    s1, _ = _review(tmp_path, _form(payout_csv="   "))
    assert s1 == 400
    s2, _ = _review(tmp_path, _form(payout_csv="nope\nfoo\n"))
    assert s2 == 400


class _ResolveTripwire:
    """A backend that allows resolve() (read-only) but fails on pay()/balance()."""

    def __init__(self, *a, **k):
        self.resolves = 0

    def resolve(self, address):
        from kesa.models import ResolveResult
        self.resolves += 1
        return ResolveResult(ok=True, detail="ok", min_sats=1, max_sats=1_000_000)

    def pay(self, *a, **k):                # pragma: no cover - must never run
        raise AssertionError("preview resolve must never pay")

    def balance(self, *a, **k):            # pragma: no cover - must never run
        raise AssertionError("preview resolve must not read balance")

    def close(self):
        pass


def test_preview_resolve_is_read_only(tmp_path, monkeypatch):
    import kesa.backends as backends
    tw = _ResolveTripwire()
    monkeypatch.setattr(backends, "build_backend", lambda *a, **k: tw)
    status, page = _review(tmp_path, _form(payout_csv=_PAYOUT_CSV, resolve="1"),
                           {"fee_buffer": 1000})
    assert status == 200
    # Two UNIQUE addresses -> two lookups (the planner caches a repeat); the
    # tripwire would have failed the test if pay() or balance() were ever reached.
    assert tw.resolves == 2
    assert "All addresses valid" in page


def test_preview_check_reports_failed_addresses_plainly(tmp_path, monkeypatch):
    # A green "all valid" line must never show when an address failed to resolve.
    import kesa.backends as backends
    from kesa.models import ResolveResult

    class OneBad(_ResolveTripwire):
        def resolve(self, address):
            self.resolves += 1
            if address.startswith("b@"):
                return ResolveResult(ok=False, detail="no such user")
            return ResolveResult(ok=True, detail="ok", min_sats=1, max_sats=1_000_000)

    monkeypatch.setattr(backends, "build_backend", lambda *a, **k: OneBad())
    status, page = _review(tmp_path, _form(payout_csv=_PAYOUT_CSV, resolve="1"),
                           {"fee_buffer": 1000})
    assert status == 200
    assert "All addresses valid" not in page
    assert "1 of 3 addresses failed" in page
    assert 'class="dot bad"' in page


def test_preview_escapes_csv_derived_content(tmp_path):
    nasty = ("address,amount_sats,memo\n"
             "a@blink.sv,21,<script>alert(1)</script>\n")
    status, page = _review(tmp_path, _form(payout_csv=nasty))
    assert status == 200
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page


def test_import_preview_renders_rich_plan(tmp_path):
    # The import path (handle_upload) opens the same rich plan, on Review.
    ctype, body = _multipart(_VALID_CSV)
    status, page = _upload(tmp_path, ctype, body)
    assert status == 200
    assert "<h1>Review and send</h1>" in page
    assert "171 sats" in page
    assert "is on 2 rows" in page


def test_import_still_rejects_bad_csv(tmp_path):
    ctype, body = _multipart("not,a,payout\nfoo,bar,baz\n")
    status, page = _upload(tmp_path, ctype, body)
    assert status == 400
    assert "Rejected" in page


# --------------------------------------------------------------------------- #
# The optional read-only balance check against the STORED key.                #
# --------------------------------------------------------------------------- #
_STORED_KEY = "blink_stored_secret_do_not_echo"


class _BalanceOnlyBackend:
    def __init__(self, *a, **k):
        pass

    def balance(self):
        return 777_000

    def resolve(self, *a, **k):            # pragma: no cover - must never run
        raise AssertionError("balance check must not resolve")

    def pay(self, *a, **k):                # pragma: no cover - must never run
        raise AssertionError("balance check must not send")

    def close(self):
        pass


def _connect_wallet(tmp_path, password="pw"):
    config_path = tmp_path / "kesa.toml"
    key_file = tmp_path / "kesa.key.enc"
    serve_mod.handle_setup(
        {"api_key": _STORED_KEY, "wallet_id": "w1", "backend": "blink",
         "password": password}, config_path, key_file)
    return config_path, key_file


# --------------------------------------------------------------------------- #
# The new routes over a real loopback server, and still NO send route.        #
# --------------------------------------------------------------------------- #
@pytest.fixture
def app_server(tmp_path):
    httpd = build_server(None, port=0, config_path=tmp_path / "kesa.toml",
                         key_file=tmp_path / "kesa.key.enc")
    assert httpd.server_address[0] == HOST     # loopback ONLY
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://{HOST}:{port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


def test_server_serves_build_page(app_server):
    status, body = _get(app_server + "/build")
    assert status == 200
    assert "Build a payout" in body
    assert 'id="builder"' in body and "Set amounts" in body


def test_server_build_then_download(app_server):
    token = _csrf_token(app_server)
    status, body, _ = _post_form(app_server + "/build", {
        "roster": "address,amount_sats\na@blink.sv,2100\nb@blink.sv,500\n",
        "mode": "payroll"}, token=token)
    assert status == 200 and "<h1>Review and send</h1>" in body
    status, csv_body, headers = _post_form(app_server + "/build/download", {
        "payout_csv": "address,amount_sats,memo\na@blink.sv,2100,\n"}, token=token)
    assert status == 200
    assert "attachment" in headers.get("Content-Disposition", "")
    assert csv_body.splitlines()[0] == "address,amount_sats,memo"


def test_server_review_roundtrip(app_server):
    token = _csrf_token(app_server)
    status, body, _ = _post_form(app_server + "/review", {"payout_csv": _PAYOUT_CSV},
                                 token=token)
    assert status == 200
    assert "171 sats" in body


def test_server_preview_route_is_gone(app_server):
    # The dry-run preview was merged into Review: POST /preview is not served.
    token = _csrf_token(app_server)
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post_form(app_server + "/preview", {"payout_csv": _PAYOUT_CSV}, token=token)
    exc.value.close()       # never left for the garbage collector to close later
    assert exc.value.code == 404


def test_server_has_only_the_guarded_send_route_after_g2(app_server):
    # G2 adds exactly ONE money route, POST /send (guarded). Every other
    # would-be send path stays 404.
    for method, path in [("POST", "/pay"), ("POST", "/confirm"),
                         ("GET", "/run"), ("POST", "/preview/send")]:
        req = urllib.request.Request(
            app_server + path, data=(b"" if method == "POST" else None), method=method)
        try:
            urllib.request.urlopen(req, timeout=60)
            served = True
        except urllib.error.HTTPError as exc:
            served = False
            assert exc.code == 404
        assert not served, f"{method} {path} must not be served"

    # POST /send exists but a token-less forged request is refused (403), not 404.
    body = urllib.parse.urlencode(
        {"payout_csv": _PAYOUT_CSV, "confirm": "send", "password": "x"}).encode("utf-8")
    req = urllib.request.Request(
        app_server + "/send", data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    try:
        urllib.request.urlopen(req, timeout=60)
        code = 200
    except urllib.error.HTTPError as exc:
        code = exc.code
    assert code == 403, f"token-less POST /send should be 403, got {code}"


# --------------------------------------------------------------------------- #
# Build page redesign: entry rows + three modes (the server path is unchanged).#
# --------------------------------------------------------------------------- #
NL = chr(10)


def test_build_page_has_rows_modes_and_required_markers():
    out = serve_mod.render_build_page({})
    assert 'id="builder"' in out and 'id="rows"' in out
    for label in ("Set amounts", "Split evenly", "Split by shares"):
        assert label in out
    assert 'data-mode="payroll" class="on"' in out          # Set amounts is the default
    assert 'class="req"' not in out                           # required = unmarked
    assert out.count('<span class="opt">optional</span>') == 2   # only name + memo
    assert 'name="roster"' in out and "<textarea" in out      # rows feed the same form field
    assert "Build from a roster" not in out and "DRY RUN" not in out


def test_build_page_rerender_keeps_mode_and_hides_what_it_should():
    even = serve_mod.render_build_page({}, mode="even", pot="100",
                                       roster_text=NL.join(["name,address", "A,a@blink.sv", ""]))
    assert 'data-mode="even" class="on"' in even
    assert '<th class="c-amt" hidden>' in even                # no amount column when even
    assert 'id="potrow">' in even                             # pot visible
    assert "a@blink.sv" in even                               # the rows come back
    payroll = serve_mod.render_build_page({}, mode="payroll")
    assert 'id="potrow" hidden' in payroll                    # no pot for set amounts
    weighted = serve_mod.render_build_page({}, mode="weighted")
    assert ">Shares<" in weighted and 'id="hint-shares">' in weighted


def test_build_js_uses_the_servers_roster_header_aliases():
    # The JS maps a loaded file's headers with the same aliases read_roster
    # accepts, injected from csv_io/split so they cannot drift.
    import json, re
    from kesa import csv_io, split
    js = serve_mod._APP_JS
    assert "__ROSTER_KEYS__" not in js
    m = re.search(r"var KEYS=(\{.*?\});", js)
    assert m
    keys = json.loads(m.group(1))
    assert keys["address"] == list(csv_io._ADDRESS_KEYS)
    assert keys["amount"] == list(csv_io._AMOUNT_KEYS)
    assert keys["shares"] == list(split._WEIGHT_KEYS)
    assert keys["name"] == list(split._NAME_KEYS)
    assert "innerHTML" not in js


def test_build_form_accepts_what_the_rows_serialise():
    # The exact CSV shape the row builder submits (name,address,<col>,memo,id)
    # builds in each mode through the unchanged server path.
    csv_payroll = NL.join(["name,address,amount_sats,memo,id",
                           "Naledi,n@blink.sv,21,,", "Sipho,s@blink.sv,21,,", ""])
    lines, _ = serve_mod.build_payout_from_form(
        {"roster": [csv_payroll], "mode": ["payroll"]}, {}, payout_id="p-20261125-1900-ab12")
    assert [l.amount_sats for l in lines] == [21, 21]
    csv_even = NL.join(["name,address,memo,id",
                        "A,a@blink.sv,,", "B,b@blink.sv,,", "C,c@blink.sv,,", ""])
    lines, _ = serve_mod.build_payout_from_form(
        {"roster": [csv_even], "mode": ["even"], "pot": ["100"]}, {}, payout_id="p-20261125-1900-ab12")
    assert [l.amount_sats for l in lines] == [34, 33, 33]     # leftover: first rows
    csv_w = NL.join(["name,address,shares,memo,id", "A,a@blink.sv,2,,", "B,b@blink.sv,1,,", ""])
    lines, _ = serve_mod.build_payout_from_form(
        {"roster": [csv_w], "mode": ["weighted"], "pot": ["90"]}, {}, payout_id="p-20261125-1900-ab12")
    assert [l.amount_sats for l in lines] == [60, 30]


def test_build_result_is_minimal_and_shows_the_payout_id(tmp_path):
    lines, csv_text = serve_mod.build_payout_from_form(
        {"roster": [NL.join(["address,amount_sats", "a@blink.sv,21", "b@blink.sv,21", ""])],
         "mode": ["payroll"]}, {}, payout_id="p-20261125-1900-ab12")
    page = _built(tmp_path, csv_text)
    assert "<h1>Review and send</h1>" in page
    assert "p-20261125-1900-ab12" in page
    assert "2 to pay" in page and "42 sats" in page
    assert "Nothing has been sent" not in page and "No send path" not in page
    # The memo (Note) column is always shown, "–" when empty (round 4).
    assert "<th>Note</th>" in page and '<td class="memo muted">–</td>' in page
    # Nothing sent yet: Edit is offered (its rows as Set amounts) and Download CSV.
    assert 'form="edit-form"' in page and ">Download CSV</button>" in page


def test_build_result_edit_carries_the_builder_state(tmp_path):
    lines, csv_text = serve_mod.build_payout_from_form(
        {"roster": [NL.join(["name,address,memo", "A,a@blink.sv,June", ""])],
         "mode": ["even"], "pot": ["100"]}, {}, payout_id="p-20261125-1900-ab12")
    state = {"roster": NL.join(["name,address,memo", "A,a@blink.sv,June", ""]),
             "mode": "even", "pot": "100", "memo_template": ""}
    page = _built(tmp_path, csv_text, state)
    assert 'form="edit-form"' in page and 'id="edit-form"' in page
    assert 'name="edit" value="1"' in page
    assert 'name="mode" value="even"' in page and 'name="pot" value="100"' in page
    assert '<td class="memo">June</td>' in page   # the memo shows in its row


def test_server_build_edit_returns_the_builder_without_building(app_server):
    token = _csrf_token(app_server)
    status, body, _ = _post_form(app_server + "/build", {
        "edit": "1", "roster": "name,address" + NL + "A,a@blink.sv" + NL,
        "mode": "even", "pot": "100", "memo_template": ""}, token=token)
    assert status == 200
    assert 'id="builder"' in body and "Review and send" not in body
    assert 'data-mode="even" class="on"' in body and "a@blink.sv" in body


# --------------------------------------------------------------------------- #
# Edit from Review (only while nothing has been sent).                        #
# --------------------------------------------------------------------------- #
def test_preview_edit_returns_to_the_builder_state(tmp_path):
    form = _form(payout_csv=_PAYOUT_CSV, b_roster="name,address" + NL + "A,a@blink.sv" + NL,
                 b_mode="even", b_pot="100", b_memo_template="")
    status, page = _review(tmp_path, form, {"fee_buffer": 0})
    assert status == 200
    assert 'form="edit-form"' in page and 'id="edit-form"' in page
    assert 'name="mode" value="even"' in page and 'name="pot" value="100"' in page
    # The Check addresses form carries the builder state on, so Edit survives it.
    assert 'name="b_mode" value="even"' in page


def test_preview_edit_for_an_import_uses_its_rows_as_set_amounts(tmp_path):
    csv_text = ("address,amount_sats,memo,id" + NL
                + "a@blink.sv,21,x,p-20261125-1900-ab12-1" + NL)
    status, page = _review(tmp_path, _form(payout_csv=csv_text), {"fee_buffer": 0})
    assert status == 200
    assert 'form="edit-form"' in page
    assert 'name="mode" value="payroll"' in page
    assert "a@blink.sv,21,x,1" in page           # the old payout-id stamp is dropped
    assert "p-20261125-1900-ab12-1" not in page.split('id="edit-form"')[1]


def test_preview_offers_no_edit_once_anything_was_sent(tmp_path):
    # A results file for this exact payout means a run started: resume only,
    # because an edited payout is a new job and could pay people twice.
    cfg = tmp_path / "kesa.toml"
    results = runs.results_path_for_payout(cfg, _PAYOUT_CSV)
    results.parent.mkdir(parents=True, exist_ok=True)
    results.write_text("address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error"
                       + NL + "a@blink.sv,21,first,,paid,tx1,0,," + NL, encoding="utf-8")
    status, page = _review(tmp_path, _form(payout_csv=_PAYOUT_CSV, b_roster="address" + NL
                                           + "a@blink.sv" + NL, b_mode="payroll"),
                           {"fee_buffer": 0})
    assert status == 200
    assert 'form="edit-form"' not in page and 'id="edit-form"' not in page


def test_build_result_carries_the_builder_state_onto_review(tmp_path):
    lines, csv_text = serve_mod.build_payout_from_form(
        {"roster": [NL.join(["address,amount_sats", "a@blink.sv,21", ""])],
         "mode": ["payroll"]}, {}, payout_id="p-20261125-1900-ab12")
    state = {"roster": NL.join(["address,amount_sats", "a@blink.sv,21", ""]),
             "mode": "payroll", "pot": "", "memo_template": ""}
    page = _built(tmp_path, csv_text, state)
    assert 'name="b_roster"' in page and 'name="b_mode" value="payroll"' in page


def _one_bad_backend():
    from kesa.models import ResolveResult

    class OneBad(_ResolveTripwire):
        def resolve(self, address):
            self.resolves += 1
            if address.startswith("b@"):
                return ResolveResult(ok=False, detail="no such user")
            return ResolveResult(ok=True, detail="ok", min_sats=1, max_sats=1_000_000)
    return OneBad()


def test_preview_says_what_failed_addresses_cost_and_resplit_only_for_splits(monkeypatch, tmp_path):
    import kesa.backends as backends
    monkeypatch.setattr(backends, "build_backend", lambda *a, **k: _one_bad_backend())
    cfg = tmp_path / "kesa.toml"
    # b@blink.sv carries 50 sats in _PAYOUT_CSV.
    _, even = handle_review(_form(payout_csv=_PAYOUT_CSV, resolve="1", b_mode="even",
                                  b_roster="address" + NL + "a@blink.sv" + NL),
                            cfg, tmp_path / "k.enc", {"fee_buffer": 0})
    assert "50 sats won&rsquo;t be sent. Edit to fix and re-split." in even
    _, setamt = handle_review(_form(payout_csv=_PAYOUT_CSV, resolve="1"),
                              cfg, tmp_path / "k.enc", {"fee_buffer": 0})
    assert "50 sats won&rsquo;t be sent. Edit to fix." in setamt
    assert "re-split" not in setamt


def test_review_carries_builder_state_on_to_send_and_check(tmp_path):
    # With a wallet, the send form carries the builder input (a refused send
    # comes back to Review with Edit intact), and so does Check addresses.
    cfg, kf = _connect_wallet(tmp_path)
    _, page = handle_review(_form(payout_csv=_PAYOUT_CSV, b_mode="even", b_pot="100",
                                  b_roster="address" + NL + "a@blink.sv" + NL),
                            cfg, kf, {"fee_buffer": 0})
    send = page.split('action="/send"', 1)[1].split("</form>", 1)[0]
    assert 'name="b_mode" value="even"' in send and 'name="b_pot" value="100"' in send
    check = page.split('name="resolve" value="1"', 1)[1].split("</form>", 1)[0]
    assert 'name="b_mode" value="even"' in check and 'name="b_pot" value="100"' in check


def test_plan_statuses_paid_green_held_amber_pending_muted():
    # Review's statuses are the report's: a dot and its word, one colour rule.
    from kesa.planner import build_plan
    rows = serve_mod._rows_from_csv_text(_PAYOUT_CSV)
    plan = build_plan(rows, backend=None, prior=None, resolve=False)
    table = serve_mod._plan_table(plan)
    assert '<span class="st pending"><span class="dot"></span>Pending</span>' in table
    css = serve_mod._PAGE_CSS
    assert "span.st.paid{color:var(--green)}" in css
    assert "span.st.unknown{color:var(--amber)}" in css
    assert "span.st.pending{color:var(--mut)}" in css
    import inspect
    assert 'status_html("Paid", "paid")' in inspect.getsource(serve_mod._plan_table)
