"""Round 4b (UX review): builder, import and reporting polish. All offline.

Covers: the address format check on Build, builder rows kept as the draft while
typing (and never replacing another saved payout without asking), "needs
attention" made visible (report bar, Runs counts, Home line), the memo
placeholder, import errors (``;`` files, every bad row at once, plain header
message), readability and narrow-window CSS.
"""

from __future__ import annotations

import http.client
import json
import re
import threading
import urllib.parse
import uuid
from pathlib import Path

import pytest

from kesa import runs  # noqa: E402
from kesa import timefmt  # noqa: E402

import kesa.history as history
import kesa.serve as serve_mod
from kesa import drafts as drafts_mod
from kesa.csv_io import CsvError, ResultRecord, read_payouts, write_results
from kesa.models import PayoutRow
from kesa.report import render_report
from kesa.serve import (HOST, RunManager, attention_line,
                        build_payout_from_form, build_server, handle_build,
                        handle_draft_autosave, handle_upload, payout_rows_to_csv,
                        render_build_page,
                        render_home_page, render_runs_page, replace_ask,
                        save_draft_quietly)
from kesa.split import ADDRESS_PATTERN, SplitError, plausible_address, read_roster

_ROSTER = ("name,address,amount_sats\n"
           "Alice,a@blink.sv,500\n"
           "Bob,b@blink.sv,750\n")


def _form(**kw):
    return {k: [v] for k, v in kw.items()}


def _write(tmp_path, text, name="in.csv"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def _multipart(csv_text, filename="payouts.csv"):
    boundary = "----kesatest" + uuid.uuid4().hex
    body = (f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: text/csv\r\n\r\n{csv_text}\r\n--{boundary}--\r\n").encode()
    return f"multipart/form-data; boundary={boundary}", body


# --------------------------------------------------------------------------- #
# 1. Address format check on Build.                                          #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("addr,ok", [
    ("thandi@blink.sv", True), ("Sipho@WalletOfSatoshi.com", True),
    ("a.b+c_d-e@pay.my-wallet.co.za", True), ("x@xn--p1ai.xn--p1ai", True),
    ("  juma@8333.mobi ", True),
    ("sipho at walletofsatoshi", False), ("sipho@walletofsatoshi", False),
    ("@blink.sv", False), ("thandi@", False), ("thandi blink.sv", False),
    ("a@@blink.sv", False), ("a@blink.s", False), ("a@-blink.sv", False),
    ("a b@blink.sv", False), ("", False), ("a@blink.sv.", False),
])
def test_plausible_address(addr, ok):
    assert plausible_address(addr) is ok


def test_build_refuses_implausible_addresses_listing_each_row():
    roster = ("name,address,amount_sats\nA,a@blink.sv,1\n"
              "B,sipho at walletofsatoshi,2\nC,c@nodot,3\n")
    with pytest.raises(SplitError) as exc:
        build_payout_from_form(_form(roster=roster, mode="payroll"), {})
    msg = str(exc.value)
    assert "Row 2: 'sipho at walletofsatoshi' isn't a Lightning address." in msg
    assert "Row 3: 'c@nodot' isn't a Lightning address." in msg
    assert "Row 1" not in msg


def test_builder_js_uses_the_same_address_pattern():
    js = serve_mod._APP_JS
    assert "__ADDRESS_RE__" not in js and "__ROSTER_KEYS__" not in js
    assert json.dumps(ADDRESS_PATTERN) in js
    assert "Not a Lightning address" in js and "Whole sats only" in js


def test_builder_errors_use_the_red_box_and_whole_sats_rule():
    page = render_build_page({})
    assert '<div class="err" id="build-msg" role="alert" hidden></div>' in page
    assert "inline-err" not in page
    js = serve_mod._APP_JS
    # 1,5 is never read as 15: thousands groups only.
    assert r"var WHOLE=/^(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)$/;" in js
    # A decimal amount makes the live total unknown rather than rounding it.
    assert "'– sats'" in js
    # Settings' own checks show in the same red box.
    assert "return bad('Enter the API key and wallet ID.')" in js
    assert "$('save-msg').textContent='Enter the API key" not in js


def test_server_build_error_lists_each_problem():
    page = render_build_page({}, error="Row 1: x\nRow 2: <y>")
    assert '<ul class="probs"><li>Row 1: x</li><li>Row 2: &lt;y&gt;</li></ul>' in page
    assert 'id="build-err"' in page


# --------------------------------------------------------------------------- #
# 2. Builder rows survive navigation; never replace a saved payout silently. #
# --------------------------------------------------------------------------- #
def _drafts(cfg):
    d = Path(cfg).parent / "drafts"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def _builder_payload(**kw):
    p = {"roster": _ROSTER, "mode": "payroll", "pot": "", "memo_template": ""}
    p.update(kw)
    return p


def test_autosave_keeps_only_builder_fields(tmp_path):
    cfg = tmp_path / "kesa.toml"
    status, res = handle_draft_autosave(
        _builder_payload(api_key="blink_SECRET", password="pw-SECRET", step="built",
                         payout_csv="address,amount_sats\nx@y.z,1\n"), cfg)
    assert status == 200 and res["ok"] and drafts_mod.valid_draft_id(res["draft_id"])
    raw = (tmp_path / "drafts" / f"{res['draft_id']}.json").read_text("utf-8")
    assert "SECRET" not in raw and "x@y.z" not in raw
    data = json.loads(raw)
    assert data["step"] == "builder" and data["payout_csv"] is None
    assert set(data["builder"]) == set(drafts_mod.BUILDER_KEYS) - {"payout_id"}
    # Saving again under its own id overwrites the same draft.
    _, res2 = handle_draft_autosave(_builder_payload(draft_id=res["draft_id"], pot="9"), cfg)
    assert res2 == {"ok": True, "draft_id": res["draft_id"]}
    assert _drafts(cfg) == [f"{res['draft_id']}.json"]


def test_autosave_rejects_non_string_fields(tmp_path):
    status, res = handle_draft_autosave(_builder_payload(roster=["x"]), tmp_path / "g.toml")
    assert status == 400 and not res["ok"]
    assert _drafts(tmp_path / "g.toml") == []


def test_autosave_asks_before_replacing_a_different_draft(tmp_path):
    cfg = tmp_path / "kesa.toml"
    lines, csv_text = build_payout_from_form(_form(roster=_ROSTER, mode="payroll"), {})
    built = save_draft_quietly(cfg, step=drafts_mod.STEP_BUILT, payout_csv=csv_text)
    status, res = handle_draft_autosave(_builder_payload(roster="address\nz@blink.sv\n"), cfg)
    assert status == 200 and res["ok"] is False
    assert res["ask"] == (f"Replace your saved payout {built.draft_id} "
                          "(2 recipients, 1,250 sats)?")
    assert _drafts(cfg) == [f"{built.draft_id}.json"]            # untouched
    # A truthy-but-not-true replace is not a yes.
    _, res = handle_draft_autosave(_builder_payload(replace="yes"), cfg)
    assert res["ok"] is False
    _, res = handle_draft_autosave(_builder_payload(replace=True), cfg)
    assert res["ok"] is True and _drafts(cfg) == [f"{res['draft_id']}.json"]
    # From now on the builder owns the draft: no question.
    _, again = handle_draft_autosave(_builder_payload(draft_id=res["draft_id"], pot="1"), cfg)
    assert again["ok"] is True


def test_autosave_with_no_rows_removes_its_own_draft_only(tmp_path):
    cfg = tmp_path / "kesa.toml"
    _, res = handle_draft_autosave(_builder_payload(), cfg)
    _, out = handle_draft_autosave(_builder_payload(roster="", draft_id=res["draft_id"]), cfg)
    assert out == {"ok": True, "draft_id": ""} and _drafts(cfg) == []
    # Empty rows never touch someone else's draft, and never ask.
    _, csv_text = build_payout_from_form(_form(roster=_ROSTER, mode="payroll"), {})
    built = save_draft_quietly(cfg, step=drafts_mod.STEP_BUILT, payout_csv=csv_text)
    _, out = handle_draft_autosave(_builder_payload(roster="  "), cfg)
    assert out["ok"] is True and _drafts(cfg) == [f"{built.draft_id}.json"]


def test_build_over_a_different_draft_asks_then_builds_on_replace(tmp_path):
    cfg = tmp_path / "kesa.toml"
    _, csv_text = build_payout_from_form(_form(roster=_ROSTER, mode="payroll"), {})
    built = save_draft_quietly(cfg, step=drafts_mod.STEP_BUILT, payout_csv=csv_text)
    other = "name,address,amount_sats\nZed,z@blink.sv,99\n"
    page = handle_build(_form(roster=other, mode="payroll", pot="", memo_template=""), cfg, {})
    assert "Review and send" not in page and "Build a payout" in page
    assert (f"Replace your saved payout {built.draft_id} (2 recipients, 1,250 sats)?"
            in page)
    assert 'id="replace-ask" data-then="build"' in page
    assert "z@blink.sv" in page                                  # rows kept
    assert _drafts(cfg) == [f"{built.draft_id}.json"]
    page = handle_build(_form(roster=other, mode="payroll", pot="", memo_template="",
                              replace="1"), cfg, {})
    assert "<h1>Review and send</h1>" in page and len(_drafts(cfg)) == 1
    assert _drafts(cfg) != [f"{built.draft_id}.json"]


def test_build_from_the_builders_own_draft_does_not_ask(tmp_path):
    cfg = tmp_path / "kesa.toml"
    _, res = handle_draft_autosave(_builder_payload(), cfg)
    page = handle_build(_form(roster=_ROSTER, mode="payroll", pot="", memo_template="",
                              draft_id=res["draft_id"]), cfg, {})
    assert "<h1>Review and send</h1>" in page and "Replace your saved payout" not in page


def test_a_failed_build_keeps_its_own_draft_id(tmp_path):
    cfg = tmp_path / "kesa.toml"
    _, res = handle_draft_autosave(_builder_payload(), cfg)
    page = handle_build(_form(roster="name,address,amount_sats\nA,a@nodot,5\n",
                              mode="payroll", pot="", memo_template="",
                              draft_id=res["draft_id"]), cfg, {})
    assert "Could not build that" in page and "isn&#x27;t a Lightning address" in page
    assert f'id="draft_id" value="{res["draft_id"]}"' in page
    assert _drafts(cfg) == [f"{res['draft_id']}.json"]


def test_build_page_markup_for_drafts():
    page = render_build_page({}, draft_id="p-20261125-1200-abcd")
    assert 'id="draft_id" value="p-20261125-1200-abcd"' in page
    assert 'id="start-over-draft" value="p-20261125-1200-abcd"' in page
    assert re.search(r'id="start-over"\s*>Start over', page)       # shown: a draft to drop
    assert re.search(r'id="start-over"\s*hidden>', render_build_page({}))
    assert 'id="replace-ask" hidden' in page
    fresh = render_build_page({}, draft_id="../../etc")              # never echoed
    assert 'id="draft_id" value=""' in fresh and "etc" not in fresh.split("<form")[1][:200]


class _App:
    def __init__(self, tmp_path):
        self.cfg = tmp_path / "kesa.toml"
        self.httpd = build_server(None, port=0, config_path=self.cfg,
                                  key_file=tmp_path / "kesa.key.enc",
                                  run_manager=RunManager(synchronous=True))
        self.port = self.httpd.server_address[1]
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.t.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.t.join(timeout=5)

    def req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(HOST, self.port, timeout=5)
        h = {"Host": f"127.0.0.1:{self.port}"}
        h.update(headers or {})
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        out = r.status, r.read().decode("utf-8")
        conn.close()
        return out

    def token(self):
        _, page = self.req("GET", "/")
        return re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)


@pytest.fixture
def app(tmp_path):
    a = _App(tmp_path)
    yield a
    a.close()


def test_api_draft_needs_the_token_header(app):
    body = json.dumps(_builder_payload())
    status, out = app.req("POST", "/api/draft", body,
                          {"Content-Type": "application/json"})
    assert status == 403 and _drafts(app.cfg) == []
    status, out = app.req("POST", "/api/draft", body,
                          {"Content-Type": "application/json",
                           "X-Kesa-Token": app.token()})
    assert status == 200 and json.loads(out)["ok"] is True
    assert len(_drafts(app.cfg)) == 1


def test_build_tab_reopens_typed_rows_but_not_a_built_payout(app):
    tok = app.token()
    app.req("POST", "/api/draft", json.dumps(_builder_payload()),
            {"Content-Type": "application/json", "X-Kesa-Token": tok})
    did = _drafts(app.cfg)[0][:-len(".json")]
    _, page = app.req("GET", "/build")
    assert f'id="draft_id" value="{did}"' in page and "b@blink.sv" in page
    assert "Continue your payout" not in page
    # A built draft stays a "Continue" line over a fresh builder.
    _, csv_text = build_payout_from_form(_form(roster=_ROSTER, mode="payroll"), {})
    built = save_draft_quietly(app.cfg, step=drafts_mod.STEP_BUILT, payout_csv=csv_text)
    _, page = app.req("GET", "/build")
    assert f"Continue your payout <code>{built.draft_id}</code>" in page
    assert 'id="draft_id" value=""' in page
    # One amber button: Continue is a ghost beside "Build payout".
    assert f'<a class="btn ghost small" href="/build?draft={built.draft_id}">' in page


# --------------------------------------------------------------------------- #
# 3. "Needs attention" is impossible to miss.                                 #
# --------------------------------------------------------------------------- #
def _rec(addr, n, status, err=""):
    return ResultRecord(row=PayoutRow(address=addr, amount_sats=n), status=status,
                        error=err, fee_sats="0" if status == "paid" else "")


def test_report_bar_shows_each_outcome_and_counts_processed():
    recs = [_rec("a@blink.sv", 1, "paid"), _rec("b@blink.sv", 1, "paid"),
            _rec("c@blink.sv", 1, "failed", "no route"), _rec("d@blink.sv", 1, "unknown"),
            _rec("e@blink.sv", 1, "unknown")]
    out = render_report(recs, input_name="x", live=True, running=False)
    assert '<i class="paid" style="width:40.000%"></i>' in out
    assert '<i class="failed" style="width:20.000%"></i>' in out
    assert '<i class="held" style="width:40.000%"></i>' in out
    assert '<span class="pct"><b>5</b> of 5 processed</span>' in out
    assert '<span class="pct">100%</span>' not in out
    # Held amber, failed red, both said.
    assert '<span class="mode held">FINISHED &middot; 2 HELD</span>' in out
    assert '<span class="mode failed">1 FAILED</span>' in out
    assert "2 held – check your wallet &middot; 1 failed" in out


def test_report_failed_only_badge_is_red():
    out = render_report([_rec("a@blink.sv", 1, "paid"), _rec("b@blink.sv", 1, "failed")],
                        input_name="x", live=True, running=False)
    assert '<span class="mode failed">FINISHED &middot; 1 FAILED</span>' in out
    assert ".mode.failed{color:var(--red)" in out


def test_report_bar_while_running_has_no_held_segment():
    recs = [_rec("a@blink.sv", 1, "paid"), _rec("b@blink.sv", 1, "sending"),
            _rec("c@blink.sv", 1, "")]
    out = render_report(recs, input_name="x", live=True, running=True)
    assert 'class="held"' not in out and "<b>1</b> of 3 processed" in out


def _write_run(cfg, rows, statuses):
    prs = [PayoutRow(address=a, amount_sats=n, row_id=f"p-20261124-1830-abcd-{i}", line_no=i)
           for i, (a, n) in enumerate(rows, 1)]
    path = runs.results_path_for_payout(cfg, payout_rows_to_csv(prs))
    write_results(path, [ResultRecord(row=r, status=s,
                                      settled_at="2026-11-24T18:32:00+00:00" if s == "paid" else "")
                         for r, s in zip(prs, statuses)])
    return path


def test_runs_shows_held_and_failed_counts_status_first(tmp_path):
    cfg = tmp_path / "kesa.toml"
    _write_run(cfg, [("a@blink.sv", 1), ("b@blink.sv", 2), ("c@blink.sv", 3),
                     ("d@blink.sv", 4)], ["paid", "unknown", "unknown", "failed"])
    page = render_runs_page(cfg, {})
    assert ('<span class="tags"><span class="tag hold">2 held</span>'
            '<span class="tag bad">1 failed</span></span>') in page
    assert "Finished ·" not in page
    assert f"<thead><tr><th>Status</th><th>Date ({timefmt.zone()})</th>" in page
    assert '<td class="num" data-l="Paid">1 / 4</td>' in page


def test_runs_entry_needs_attention():
    E = history.RunEntry
    assert E("r", "n", history.HELD, None, held=1).needs_attention
    assert E("r", "n", history.FAILED, None, failed=1).needs_attention
    assert E("r", "n", history.STOPPED, None, total=3).needs_attention
    assert not E("r", "n", history.STOPPED, None, total=0).needs_attention
    assert not E("r", "n", history.COMPLETE, None).needs_attention
    assert not E("r", "n", history.LIVE, None).needs_attention


def test_home_attention_line(tmp_path):
    cfg = tmp_path / "kesa.toml"
    assert attention_line(cfg) == ""
    _write_run(cfg, [("a@blink.sv", 1)], ["paid"])                 # complete: nothing
    assert attention_line(cfg) == ""
    p1 = _write_run(cfg, [("a@blink.sv", 1), ("b@blink.sv", 2)], ["paid", "unknown"])
    rid = runs.run_id_for(p1)
    line = attention_line(cfg)
    assert "1 run needs attention" in line and f'href="/report/{rid}"' in line
    _write_run(cfg, [("c@blink.sv", 5)], ["failed"])
    line = attention_line(cfg)
    assert "2 runs need attention" in line and 'href="/runs"' in line
    # The in-flight run is never opened, and is not "needing attention".
    assert "1 run needs attention" in attention_line(cfg, busy=p1)


def test_home_wording_and_attention_slot(tmp_path):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text('backend = "blink"\nwallet_id = "abcd0000000000t123"\n', "utf-8")
    kf = tmp_path / "kesa.key.enc"
    kf.write_text("{}", "utf-8")
    page = render_home_page(cfg, kf, None, {}, attention='<div class="banner warn attn">X</div>')
    assert "Blink wallet <code>abcd…t123</code> &middot; key locked" in page
    assert "at rest" not in page and "<code>blink</code>" not in page
    assert page.index('class="banner warn attn"') < page.index("Wallet connected")


# --------------------------------------------------------------------------- #
# 4. Memo placeholder.                                                        #
# --------------------------------------------------------------------------- #
def test_memo_placeholder_is_a_clear_example(tmp_path):
    assert 'placeholder="e.g. Thanks {name}"' in render_build_page({})
    page = serve_mod.render_settings_page(tmp_path / "g.toml", tmp_path / "k",
                                          serve_mod.load_prefs(tmp_path / "g.toml"))
    assert 'placeholder="e.g. Thanks {name}"' in page
    assert "Payout {date}" not in page


def test_build_result_always_shows_the_memo_column(tmp_path):
    # The built payout lands on Review: its Note column carries each row's memo,
    # and an empty one shows "–", so a missing memo is seen before sending.
    page = handle_build(_form(roster="address,amount_sats,memo\na@blink.sv,1,Hi\nb@blink.sv,2,\n",
                              mode="payroll", pot="", memo_template=""),
                        tmp_path / "kesa.toml", {})
    assert "<h1>Review and send</h1>" in page and "<th>Note</th>" in page
    assert '<td class="memo">Hi</td>' in page and '<td class="memo muted">–</td>' in page


# --------------------------------------------------------------------------- #
# 5. Import errors.                                                           #
# --------------------------------------------------------------------------- #
def test_semicolon_csv_is_read(tmp_path):
    rows = read_payouts(_write(tmp_path, "﻿Name;Lightning Address;Amount\n"
                                         "Thandi;t@blink.sv;1000\nSipho;s@blink.sv;250\n"))
    assert [(r.address, r.amount_sats) for r in rows] == [("t@blink.sv", 1000),
                                                          ("s@blink.sv", 250)]


def test_semicolon_csv_never_reads_a_decimal_comma_as_thousands(tmp_path):
    with pytest.raises(CsvError) as exc:
        read_payouts(_write(tmp_path, "address;amount_sats\nt@blink.sv;1,5\n"))
    assert "Row 1: '1,5' isn't a whole number of sats." in str(exc.value)


def test_comma_csv_reads_as_before(tmp_path):
    rows = read_payouts(_write(tmp_path, 'address,amount_sats,memo\nx@blink.sv,"1,234",a;b\n'))
    assert rows[0].amount_sats == 1234 and rows[0].memo == "a;b"


def test_every_bad_row_is_listed_at_once(tmp_path):
    text = ("address,amount_sats\nx@blink.sv,abc\ny@blink.sv,250.5\n"
            ",5\nz@blink.sv,-2\nok@blink.sv,10\nw@blink.sv,\n")
    with pytest.raises(CsvError) as exc:
        read_payouts(_write(tmp_path, text))
    assert exc.value.problems == [
        "Row 1: 'abc' isn't a whole number of sats.",
        "Row 2: '250.5' isn't a whole number of sats.",
        "Row 3: missing address.",
        "Row 4: amount must be positive, got -2.",
        "Row 6: missing amount.",
    ]


def test_many_bad_rows_are_capped(tmp_path):
    text = "address,amount_sats\n" + "".join(f"a{i}@blink.sv,x\n" for i in range(25))
    with pytest.raises(CsvError) as exc:
        read_payouts(_write(tmp_path, text))
    assert len(exc.value.problems) == 21 and exc.value.problems[-1] == "And 5 more."


def test_header_message_has_no_python_tuples(tmp_path):
    with pytest.raises(CsvError) as exc:
        read_payouts(_write(tmp_path, "name|addr|sats\nA|a@b.c|1\n"))
    msg = str(exc.value)
    assert msg == "Needs an address column and an amount column. Found: name|addr|sats."
    assert "(" not in msg and "[" not in msg


def test_import_page_lists_every_problem(tmp_path):
    ctype, body = _multipart("address;amount_sats\nx@blink.sv;abc\ny@blink.sv;1,5\n")
    status, page = handle_upload(ctype, body, {}, config_path=tmp_path / "g.toml",
                                 key_file=tmp_path / "k.enc")
    assert status == 400
    assert ("<ul class=\"probs\"><li>Row 1: &#x27;abc&#x27; isn&#x27;t a whole number of "
            "sats.</li><li>Row 2: &#x27;1,5&#x27; isn&#x27;t a whole number of sats.</li>"
            "</ul>") in page


def test_import_of_a_semicolon_file_opens_on_review(tmp_path):
    ctype, body = _multipart("address;amount_sats;memo\nx@blink.sv;21;Hi\n")
    status, page = handle_upload(ctype, body, {}, config_path=tmp_path / "g.toml",
                                 key_file=tmp_path / "k.enc")
    assert status == 200 and "x@<wbr>blink.<wbr>sv" in page
    assert "<h1>Review and send</h1>" in page


def test_roster_reader_handles_semicolons_and_lists_rows(tmp_path):
    rows = read_roster(_write(tmp_path, "name;address;shares\nA;a@blink.sv;1,5\n"))
    assert float(rows[0].weight) == 1.5
    with pytest.raises(SplitError) as exc:
        read_roster(_write(tmp_path, "address,amount_sats\n,1\nb@blink.sv,x\n", "r.csv"))
    assert str(exc.value) == ("Row 1: missing address.\n"
                              "Row 2: 'x' isn't a whole number of sats.")
    with pytest.raises(SplitError, match=r"^Needs an address column\. Found: foo\.$"):
        read_roster(_write(tmp_path, "foo\n1\n", "f.csv"))


def test_builder_load_from_file_detects_semicolons():
    js = serve_mod._APP_JS
    assert "function delimiter(t)" in js and "parseCSV(text, d)" in js
    assert "replace(/,/g,'.')" in js                                # 1,5 stays 1.5


# --------------------------------------------------------------------------- #
# 6-8. Readability, small inconsistencies, narrow windows.                    #
# --------------------------------------------------------------------------- #
def test_hints_use_dim_and_nav_is_14px():
    css = serve_mod._PAGE_CSS
    assert ".hint{color:var(--dim)" in css and ".note{color:var(--dim)" in css
    assert "\n.muted{color:var(--dim)}" in css
    assert ".nav a{color:var(--dim);text-decoration:none;font-size:14px" in css
    assert "font:14px/1.55 var(--sans)" in css


def test_narrow_windows_stack_tables_and_keep_addresses_whole():
    css = serve_mod._PAGE_CSS
    assert "@media(max-width:600px){" in css and "table.plan thead{display:none}" in css
    assert "word-break:break-all" not in css.split("table.plan td.addr")[1][:80]
    assert serve_mod._addr_html("a.b@x.co") == "a.<wbr>b@<wbr>x.<wbr>co"
    out = render_report([_rec("a@blink.sv", 1, "paid")], input_name="x", live=True,
                        running=False)
    assert "@media(max-width:600px){" in out and "a@<wbr>blink.<wbr>sv" in out
    # Wide window: the report keeps an address on one line (no <wbr> breaks).
    wide, narrow = out.split("@media(max-width:860px){", 1)
    assert ".addr .a wbr{display:none}" in wide and ".addr .a wbr{display:inline}" in narrow
    assert "—" not in out.split("<body>")[1]                        # en dashes only


# --------------------------------------------------------------------------- #
# Independent review findings (round 4b), each pinned.                        #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("raw,want", [
    ("1000", 1000), ("1,000", 1000), ("1,234,567", 1234567), ("1_000", 1000),
    ("-5", -5), ("1,5", None), ("12,34", None), ("1,0000", None), ("1,", None),
    (",100", None), ("1.5", None), ("1 000", None), ("", None), ("abc", None),
])
def test_comma_csv_amounts_only_accept_thousands_groups(raw, want):
    from kesa.csv_io import parse_sats
    assert parse_sats(raw) == want
    assert parse_sats(raw, ";") == (None if "," in raw else want)


def test_comma_csv_never_reads_a_decimal_comma_as_ten_times(tmp_path):
    with pytest.raises(CsvError, match="'1,5' isn't a whole number of sats"):
        read_payouts(_write(tmp_path, 'address,amount_sats\na@blink.sv,"1,5"\n'))
    with pytest.raises(SplitError, match="pot"):
        build_payout_from_form(_form(roster="address\na@blink.sv\n", mode="even",
                                     pot="1,5"), {})


def test_shares_never_misread_from_either_locale(tmp_path):
    rows = read_roster(_write(tmp_path, 'address,shares\na@blink.sv,"1,000.5"\n'))
    assert float(rows[0].weight) == 1000.5
    for name, text in (("c.csv", 'address,shares\na@blink.sv,"1,5"\n'),
                       ("s.csv", "address;shares\na@blink.sv;1.000\n")):
        with pytest.raises(SplitError, match="isn't a number"):
            read_roster(_write(tmp_path, text, name))


def test_a_stale_autosave_never_brings_back_a_built_or_sent_draft(tmp_path):
    cfg = tmp_path / "kesa.toml"
    _, res = handle_draft_autosave(_builder_payload(), cfg)
    own = res["draft_id"]
    page = handle_build(_form(roster=_ROSTER, mode="payroll", pot="", memo_template="",
                              draft_id=own), cfg, {})
    assert "<h1>Review and send</h1>" in page
    [built] = _drafts(cfg)
    # The old builder page (another tab, or restored by Back) saves again.
    status, out = handle_draft_autosave(_builder_payload(draft_id=own), cfg)
    assert out == {"ok": False, "gone": True} and _drafts(cfg) == [built]
    # Even with the built draft gone (its payout sent), it is not re-created.
    (tmp_path / "drafts" / built).unlink()
    _, out = handle_draft_autosave(_builder_payload(draft_id=own), cfg)
    assert out == {"ok": False, "gone": True} and _drafts(cfg) == []


def test_check_and_write_are_one_step(tmp_path):
    cfg = tmp_path / "kesa.toml"
    mine = drafts_mod.save_draft(cfg, draft_id="p-20261125-1200-aaaa",
                                 step=drafts_mod.STEP_BUILDER, builder={"roster": "x"})
    other = drafts_mod.save_draft(cfg, draft_id="p-20261125-1201-bbbb",
                                  step=drafts_mod.STEP_BUILDER, builder={"roster": "y"})
    # A save allowed to replace only its own draft finds another one: refused.
    with pytest.raises(drafts_mod.DraftConflict):
        drafts_mod.save_draft(cfg, draft_id=mine.draft_id, step=drafts_mod.STEP_BUILDER,
                              builder={"roster": "z"}, may_replace={mine.draft_id})
    assert _drafts(cfg) == [f"{other.draft_id}.json"]
    with pytest.raises(drafts_mod.DraftConflict):
        drafts_mod.save_draft(cfg, draft_id=mine.draft_id, step=drafts_mod.STEP_BUILDER,
                              builder={"roster": "z"}, must_exist=True)


def test_autosave_mode_is_whitelisted(tmp_path):
    cfg = tmp_path / "kesa.toml"
    _, res = handle_draft_autosave(_builder_payload(mode="<script>"), cfg)
    data = json.loads((tmp_path / "drafts" / f"{res['draft_id']}.json").read_text("utf-8"))
    assert data["builder"]["mode"] == "payroll"


def test_builder_js_review_fixes():
    js = serve_mod._APP_JS
    assert "\ufeff" not in js and r"replace(/^\uFEFF/,'')" in js
    assert "chain=chain.then(" in js and "function afterSaves(go)" in js
    assert "setTimeout(once, 3000)" in js and "if(building) return;" in js
    assert "if(e.persisted) location.replace('/build')" in js
    assert "window.confirm('Start over? This clears your rows.')" in js
    assert "res.gone" in js and "$('replace').value='';" in js
    assert "if(!opts.replace && (paused || key===last)) return;" in js


def test_held_row_answers_share_their_own_line_and_never_split():
    for check in (False, True):
        html_ = serve_mod._held_actions("0123456789ab", 2, check=check)
        assert ('<span class="ans"><a href="/resolve/0123456789ab/2?as=sent">It went out</a>'
                in html_)
        assert "It didn&rsquo;t go out</a>" in html_
        assert "?as=given-up\">Give up on it</a></span>" in html_
    assert "Checked your wallet? <span class=\"ans\">" in serve_mod._held_actions("0123456789ab", 2)
    for css in (serve_mod._PAGE_CSS, render_report([_rec("a@blink.sv", 1, "paid")],
                                                   input_name="x", live=True, running=False)):
        assert ".act .ans{display:block" in css and "white-space:nowrap}" in css
