"""Tests for `kesa serve` – the local, read-only web surface.

Everything here is offline. The pure helpers (render_report_page, handle_upload,
parse_multipart_file) are exercised directly; a couple of tests bind a real
server to an ephemeral loopback port and hit it with urllib. A dedicated test
asserts there is NO reachable send route and no send code in the module.
"""

from __future__ import annotations

import inspect
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import pytest

import kesa.serve as serve_mod
from kesa.serve import (HOST, build_server, handle_upload, parse_multipart_file,
                        render_report_page)

_VALID_CSV = (
    "address,amount_sats,memo,id\n"
    "a@blink.sv,21,first,r1\n"
    "b@blink.sv,50,second,r2\n"
    "a@blink.sv,100,third,r3\n"  # repeated address: exercises per-address totals
)

_RESULTS_CSV = (
    "address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
    "a@blink.sv,21,first,r1,paid,txAAA1234567,1,2026-11-24T00:00:00Z,\n"
    "b@blink.sv,50,second,r2,failed,,,,no route\n"
)


def _multipart(csv_text: str, filename: str = "payouts.csv", token: str = None):
    """Build a (content_type, body) multipart/form-data pair for one file.

    When ``token`` is given, a leading ``csrf_token`` field is included (the real
    upload form carries one, and the server requires it on the loopback path).
    """
    boundary = "----kesatest" + uuid.uuid4().hex
    parts = []
    if token is not None:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="csrf_token"\r\n\r\n'
            f"{token}\r\n")
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: text/csv\r\n\r\n"
        f"{csv_text}\r\n")
    parts.append(f"--{boundary}--\r\n")
    body = "".join(parts).encode("utf-8")
    return f"multipart/form-data; boundary={boundary}", body


def _csrf_token(base: str) -> str:
    """Fetch a page and pull the per-session CSRF token out of its <meta> tag."""
    _, body = _get(base + "/")
    m = re.search(r'name="csrf-token" content="([^"]+)"', body)
    assert m, "served page is missing the CSRF token meta tag"
    return m.group(1)


# --------------------------------------------------------------------------- #
# Report page.                                                                #
# --------------------------------------------------------------------------- #
def test_report_page_serves_results(tmp_path):
    results = tmp_path / "batch.results.csv"
    results.write_text(_RESULTS_CSV, encoding="utf-8")
    out = render_report_page(results)
    assert "<!doctype html>" in out.lower()
    assert "a@blink.sv" in out and "b@blink.sv" in out
    assert "no route" in out            # error surfaced from the results CSV
    assert "batch.results.csv" in out   # input name shown


def test_report_page_handles_missing_file(tmp_path):
    # Absent results CSV renders an empty report, not an error.
    out = render_report_page(tmp_path / "nope.results.csv")
    assert "<!doctype html>" in out.lower()
    assert "Kesa" in out


# --------------------------------------------------------------------------- #
# Multipart parsing + upload (no network).                                    #
# --------------------------------------------------------------------------- #
def test_parse_multipart_extracts_file():
    ctype, body = _multipart("hello,world\r\n1,2\r\n", filename="x.csv")
    parsed = parse_multipart_file(ctype, body)
    assert parsed is not None
    filename, data = parsed
    assert filename == "x.csv"
    assert data == b"hello,world\r\n1,2\r\n"


def test_parse_multipart_rejects_non_multipart():
    assert parse_multipart_file("application/json", b"{}") is None


def _upload(tmp_path, ctype, body):
    return handle_upload(ctype, body, config_path=tmp_path / "kesa.toml",
                         key_file=tmp_path / "kesa.key.enc")


def test_upload_valid_csv_returns_dry_plan(tmp_path):
    ctype, body = _multipart(_VALID_CSV)
    status, page = _upload(tmp_path, ctype, body)
    assert status == 200
    assert "<h1>Review and send</h1>" in page   # the plan, on Review
    assert 'action="/send"' not in page          # no wallet here: no send form
    assert "a@blink.sv" in page and "b@blink.sv" in page
    assert "171 sats" in page              # 21 + 50 + 100 total to pay
    assert "is on 2 rows" in page            # repeated address flagged


def test_upload_does_no_network(tmp_path, monkeypatch):
    # If the upload path ever resolved or read a balance it would go through a
    # backend. Make any backend construction explode, then prove upload still works.
    import kesa.backends as backends
    monkeypatch.setattr(backends, "build_backend",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("upload must not build a backend")))
    ctype, body = _multipart(_VALID_CSV)
    status, page = _upload(tmp_path, ctype, body)
    assert status == 200
    assert "<h1>Review and send</h1>" in page


def test_upload_invalid_csv_is_rejected(tmp_path):
    ctype, body = _multipart("not,a,payout\nfoo,bar,baz\n")
    status, page = _upload(tmp_path, ctype, body)
    assert status == 400
    assert "Rejected" in page


def test_upload_empty_body_is_rejected(tmp_path):
    ctype, body = _multipart("", filename="")
    status, page = _upload(tmp_path, ctype, body)
    assert status == 400


# --------------------------------------------------------------------------- #
# Real loopback server.                                                       #
# --------------------------------------------------------------------------- #
@pytest.fixture
def running_server(tmp_path):
    results = tmp_path / "batch.results.csv"
    results.write_text(_RESULTS_CSV, encoding="utf-8")
    httpd = build_server(results, port=0,           # ephemeral port
                         config_path=tmp_path / "kesa.toml")
    assert httpd.server_address[0] == HOST          # loopback ONLY, never 0.0.0.0
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://{HOST}:{port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


def _get(url):
    with urllib.request.urlopen(url, timeout=60) as r:
        return r.status, r.read().decode("utf-8")


def test_server_binds_loopback_only(running_server):
    assert running_server.startswith("http://127.0.0.1:")


def test_server_serves_report(running_server):
    status, body = _get(running_server + "/report")
    assert status == 200
    assert "a@blink.sv" in body


def test_server_home_is_app_shell(running_server):
    # `/` is now the app home (dashboard), not the raw report.
    status, body = _get(running_server + "/")
    assert status == 200
    assert 'href="/build"' in body        # the New payout action
    assert 'href="/settings"' in body     # navigation present


def test_import_csv_lives_on_the_builder(running_server):
    # One Import CSV, on Build payout: no separate import page or nav tab.
    status, body = _get(running_server + "/build")
    assert status == 200
    assert 'id="import-form"' in body and 'action="/upload"' in body
    assert 'enctype="multipart/form-data"' in body
    assert 'form="import-form"' in body and 'type="file"' in body
    assert ">Import CSV</button>" in body
    assert 'href="/upload"' not in body
    with pytest.raises(urllib.error.HTTPError) as e:
        _get(running_server + "/upload")
    e.value.close()       # never left for the garbage collector to close later
    assert e.value.code == 404


def test_server_upload_roundtrip(running_server):
    token = _csrf_token(running_server)
    ctype, body = _multipart(_VALID_CSV, token=token)
    req = urllib.request.Request(running_server + "/upload", data=body,
                                 headers={"Content-Type": ctype}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        page = r.read().decode("utf-8")
        assert r.status == 200
    assert "<h1>Review and send</h1>" in page
    assert "171 sats" in page


# --------------------------------------------------------------------------- #
# The send surface: exactly ONE guarded send route, nothing else.             #
# --------------------------------------------------------------------------- #
def test_only_send_route_is_guarded_post_send(running_server):
    # As of G2 there is exactly ONE route that can move money: POST /send, and it
    # is GUARDED (a forged POST with no token is refused, never served). Every
    # other would-be send path stays 404.
    for method, path in [("GET", "/pay"), ("POST", "/pay"), ("GET", "/send"),
                         ("POST", "/confirm"), ("GET", "/run"), ("GET", "/confirm")]:
        req = urllib.request.Request(running_server + path,
                                     data=(b"" if method == "POST" else None),
                                     method=method)
        try:
            urllib.request.urlopen(req, timeout=60)
            served = True
        except urllib.error.HTTPError as exc:
            served = False
            assert exc.code == 404, f"{method} {path} returned {exc.code}, expected 404"
        assert not served, f"{method} {path} must not be served"

    # POST /send EXISTS but is guarded: a forged POST carrying a real-looking body
    # but no session token is rejected (403), never accepted and never 404.
    body = urllib.parse.urlencode(
        {"payout_csv": "address,amount_sats\na@blink.sv,21\n",
         "confirm": "send", "password": "x"}).encode("utf-8")
    req = urllib.request.Request(
        running_server + "/send", data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    try:
        urllib.request.urlopen(req, timeout=60)
        served = True
        code = 200
    except urllib.error.HTTPError as exc:
        served = False
        code = exc.code
    assert not served, "POST /send must not accept a token-less forged request"
    assert code == 403, f"token-less POST /send should be 403, got {code}"


def test_serve_module_delegates_sending_to_the_audited_core():
    # As of G2 serve.py DOES wire the one send route - but it must SEND ONLY by
    # delegating to the audited runner, never by reimplementing payment logic.
    # So: it imports the runner and starts a live run with confirm=True, yet it
    # NEVER calls backend.pay(...)/backend.resolve(...) or fetches an invoice
    # itself - those live in the audited core, not in the front end.
    src = inspect.getsource(serve_mod)
    # It delegates to the runner (the ONE send path goes through run(confirm=True)).
    assert "from .runner import" in src
    assert "confirm=True" in src
    # It must NOT reimplement the send: no direct single-send, resolve, or invoice.
    assert ".pay(" not in src            # no single-send call in the front end
    assert ".resolve(" not in src        # no direct address resolve in serve.py
    assert "resolve_to_bolt11" not in src
    # The read-only balance() and the opt-in planner resolve are still present.
    assert ".balance()" in src
    assert "resolve=True" in src         # opt-in, read-only, via the planner


def test_old_unrouted_send_stub_is_gone():
    # The G0/G1 placeholder stub has been replaced by the real guarded path.
    assert not hasattr(serve_mod, "_live_send_is_wired_by_owner")


# --------------------------------------------------------------------------- #
# G0: app shell pages render.                                                 #
# --------------------------------------------------------------------------- #
def _prefs(tmp_path):
    return serve_mod.load_prefs(tmp_path / "kesa.toml")


def test_home_page_renders(tmp_path):
    out = serve_mod.render_home_page(tmp_path / "kesa.toml",
                                     tmp_path / "kesa.key.enc", None, _prefs(tmp_path))
    assert "<!doctype html>" in out.lower()
    assert "Not connected" in out          # nothing configured in a fresh dir
    assert "Connect a wallet" in out       # setup is offered only when needed
    assert 'href="/settings"' in out


def test_settings_wallet_section_renders(tmp_path):
    out = serve_mod.render_settings_page(tmp_path / "kesa.toml",
                                         tmp_path / "kesa.key.enc", _prefs(tmp_path))
    assert "Not connected" in out
    assert "strong, unique password" in out
    assert 'class="reconnect"' not in out          # not connected: the form is open
    assert 'id="api_key"' in out and 'type="password"' in out
    assert 'id="wallet_id"' in out
    # The page JS is now external (strict CSP); it, not the page, references the
    # endpoints. The page must load it; the endpoints live in the app.js module.
    assert '/static/app.js' in out
    assert "/api/setup" in serve_mod._APP_JS             # one Save & connect call
    # No timer hides the balance: it reloads to a page that keeps it.
    assert "window.location='/settings?connected=1'" in serve_mod._APP_JS
    assert "/api/test-connection" not in serve_mod._APP_JS  # merged into Save
    assert 'id="btn-test"' not in out
    assert "<summary>Advanced</summary>" in out           # API URL tucked away
    assert "<script>" not in out                         # no inline script remains


def test_settings_payout_defaults_render(tmp_path):
    out = serve_mod.render_settings_page(tmp_path / "kesa.toml",
                                         tmp_path / "kesa.key.enc", _prefs(tmp_path))
    assert "Settings" in out and "Payout defaults" in out
    assert 'action="/settings"' in out
    assert 'name="fee_per_payment"' in out and 'name="fee_percent"' in out
    assert 'name="fee_buffer"' not in out
    assert 'name="memo_template"' in out
    for gone in ("Default backend", "Show help hints", "Compact layout", "Cancel",
                 'href="/setup"', 'href="/preferences"'):
        assert gone not in out


def test_settings_when_connected_tucks_the_form_away(tmp_path, monkeypatch):
    monkeypatch.setattr(serve_mod, "connection_info", lambda *a, **k: {
        "configured": True, "backend": "blink", "key_exists": True,
        "wallet_id": "4f2a9c1e-7b3d-4e5f-9a8b-6c1d2e3f4a5b",
        "api_url": "https://api.blink.sv/graphql"})
    out = serve_mod.render_settings_page(tmp_path / "kesa.toml",
                                         tmp_path / "kesa.key.enc", _prefs(tmp_path))
    assert "Connected" in out
    assert 'class="reconnect"' in out and 'id="btn-save"' in out
    # Changing the password no longer means entering the key again: it has
    # its own section (tests/test_change_password.py); the connect form is
    # only for a different wallet.
    assert "<summary>Connect a different wallet</summary>" in out
    assert "To change the password, add your API key again" not in out


def test_settings_when_not_connected_has_no_change_password_line(tmp_path):
    out = serve_mod.render_settings_page(tmp_path / "kesa.toml",
                                         tmp_path / "kesa.key.enc", _prefs(tmp_path))
    assert 'id="change-password"' not in out        # no saved key: nothing to change


def test_nav_has_settings_not_setup_or_preferences(tmp_path):
    out = serve_mod.render_home_page(tmp_path / "kesa.toml", tmp_path / "k.enc", None,
                                     _prefs(tmp_path))
    nav = out.split('<nav class="nav">', 1)[1].split("</nav>", 1)[0]
    assert ">Settings<" in nav and ">Setup<" not in nav and ">Preferences<" not in nav


def test_each_docs_topic_renders(tmp_path):
    for topic in ("about", "blink", "csv", "safety"):
        out = serve_mod.render_docs_page(topic, _prefs(tmp_path))
        assert "<!doctype html>" in out.lower()
        assert "Straight from your wallet" in out or topic != "about"
    # the CSV doc shows the example format
    csv_doc = serve_mod.render_docs_page("csv", _prefs(tmp_path))
    assert "address,amount_sats,memo,id" in csv_doc
    # an unknown topic falls back to the about page, never errors
    fallback = serve_mod.render_docs_page("bogus", _prefs(tmp_path))
    assert "What Kesa is" in fallback


# --------------------------------------------------------------------------- #
# G0: setup saves config + encrypted key, NEVER the plaintext key.            #
# --------------------------------------------------------------------------- #
_FAKE_KEY = "blink_test_key_do_not_log_1234567890"


def test_setup_saves_config_and_encrypts_key(tmp_path):
    config_path = tmp_path / "kesa.toml"
    key_file = tmp_path / "kesa.key.enc"
    status, res = serve_mod.handle_setup(
        {"api_key": _FAKE_KEY, "wallet_id": "wallet_abc",
         "api_url": "https://api.blink.sv/graphql", "backend": "blink",
         "password": "correct horse battery staple"},
        config_path, key_file)
    assert status == 200 and res["ok"] is True

    # The non-secret config was written and is readable.
    assert config_path.exists()
    toml_text = config_path.read_text(encoding="utf-8")
    assert "wallet_abc" in toml_text
    assert "blink" in toml_text

    # The encrypted key file exists and decrypts back to the original key.
    assert key_file.exists()
    from kesa.keystore import read_keyfile
    assert read_keyfile(key_file, "correct horse battery staple") == _FAKE_KEY

    # Connection info now reports configured.
    conn = serve_mod.connection_info(config_path, key_file)
    assert conn["configured"] is True
    assert conn["wallet_id"] == "wallet_abc"


def test_setup_never_writes_plaintext_key(tmp_path):
    config_path = tmp_path / "kesa.toml"
    key_file = tmp_path / "kesa.key.enc"
    serve_mod.handle_setup(
        {"api_key": _FAKE_KEY, "wallet_id": "wallet_abc", "backend": "blink",
         "password": "pw"}, config_path, key_file)
    # The plaintext key must NOT appear anywhere in kesa.toml.
    toml_text = config_path.read_text(encoding="utf-8")
    assert _FAKE_KEY not in toml_text
    assert "api_key" not in toml_text
    # And even if some caller tried to smuggle api_key into the config writer,
    # it is dropped, never serialised.
    out = serve_mod.dump_kesa_toml({"api_key": _FAKE_KEY, "wallet_id": "w"})
    assert _FAKE_KEY not in out
    assert "api_key" not in out


def test_setup_requires_key_wallet_and_password(tmp_path):
    config_path = tmp_path / "kesa.toml"
    key_file = tmp_path / "kesa.key.enc"
    _, r1 = serve_mod.handle_setup({"wallet_id": "w", "password": "p"},
                                   config_path, key_file)
    assert r1["ok"] is False
    _, r2 = serve_mod.handle_setup({"api_key": "k", "password": "p"},
                                   config_path, key_file)
    assert r2["ok"] is False
    _, r3 = serve_mod.handle_setup({"api_key": "k", "wallet_id": "w"},
                                   config_path, key_file)
    assert r3["ok"] is False
    assert not key_file.exists()           # nothing written on a bad request


# --------------------------------------------------------------------------- #
# G0: test-connection reads balance ONLY (no send, no resolve).               #
# --------------------------------------------------------------------------- #
class _TripwireBackend:
    """A backend whose only safe method is balance(); anything else fails the test."""

    def __init__(self, config, *a, **k):
        self.config = config

    def balance(self):
        return 123456

    def resolve(self, *a, **k):            # pragma: no cover - must never run
        raise AssertionError("test-connection must not resolve")

    def pay(self, *a, **k):                # pragma: no cover - must never run
        raise AssertionError("test-connection must not send")

    def close(self):
        pass


def test_test_connection_reads_balance_only(monkeypatch):
    import kesa.backends as backends
    monkeypatch.setattr(backends, "build_backend",
                        lambda cfg, *a, **k: _TripwireBackend(cfg))
    status, res = serve_mod.handle_test_connection(
        {"api_key": "k", "wallet_id": "w", "backend": "blink"})
    assert status == 200
    assert res["ok"] is True
    assert res["balance"] == 123456


def test_test_connection_reports_failure_when_balance_unreadable(monkeypatch):
    import kesa.backends as backends

    class _NoBalance(_TripwireBackend):
        def balance(self):
            return None

    monkeypatch.setattr(backends, "build_backend",
                        lambda cfg, *a, **k: _NoBalance(cfg))
    status, res = serve_mod.handle_test_connection(
        {"api_key": "k", "wallet_id": "w", "backend": "blink"})
    assert status == 200
    assert res["ok"] is False
    assert "balance" in res["error"].lower()


def test_test_connection_needs_key_and_wallet():
    _, res = serve_mod.handle_test_connection({"api_key": "", "wallet_id": ""})
    assert res["ok"] is False


# --------------------------------------------------------------------------- #
# G0: preferences round-trip (save then load).                                #
# --------------------------------------------------------------------------- #
def test_preferences_round_trip(tmp_path):
    config_path = tmp_path / "kesa.toml"
    form = {
        "fee_per_payment": ["25"],
        "fee_percent": ["0.5"],
        "memo_template": ["Payout {date} - {name}"],
    }
    ok, err = serve_mod.handle_save_preferences(form, config_path)
    assert ok, err
    prefs = serve_mod.load_prefs(config_path)
    assert prefs["fee_per_payment"] == 25
    assert prefs["fee_percent"] == "0.5"
    assert prefs["fee_buffer"] is None
    assert prefs["memo_template"] == "Payout {date} - {name}"
    # The removed display / backend settings are no longer written or read.
    text = config_path.read_text(encoding="utf-8")
    assert "show_help_hints" not in text and "compact_layout" not in text
    assert set(prefs) == {"fee_per_payment", "fee_percent", "fee_buffer", "fee_error",
                          "wait_seconds", "wait_error",
                          "memo_template", "wallet"}      # wallet: read, never written
    assert "wallet =" not in text


def test_preferences_save_preserves_connection(tmp_path):
    # Saving prefs must not wipe the wallet connection written by setup.
    config_path = tmp_path / "kesa.toml"
    key_file = tmp_path / "kesa.key.enc"
    serve_mod.handle_setup(
        {"api_key": _FAKE_KEY, "wallet_id": "wallet_keep", "backend": "blink",
         "password": "pw"}, config_path, key_file)
    serve_mod.handle_save_preferences({"backend": ["blink"], "fee_per_payment": ["999"]},
                                      config_path)
    conn = serve_mod.connection_info(config_path, key_file)
    assert conn["wallet_id"] == "wallet_keep"   # still there
    assert serve_mod.load_prefs(config_path)["fee_per_payment"] == 999


def test_preferences_rejects_bad_fee_buffer(tmp_path):
    config_path = tmp_path / "kesa.toml"
    ok, err = serve_mod.handle_save_preferences(
        {"backend": ["blink"], "fee_per_payment": ["not-a-number"]}, config_path)
    assert ok is False and "fee buffer" in err.lower()


# --------------------------------------------------------------------------- #
# G0: the new pages are reachable over the real loopback server, and still    #
# no send route exists.                                                       #
# --------------------------------------------------------------------------- #
def test_server_serves_app_pages(running_server):
    for path in ("/", "/settings", "/build", "/docs", "/docs/csv"):
        status, body = _get(running_server + path)
        assert status == 200, f"{path} returned {status}"
        assert "Kesa" in body


def test_api_setup_roundtrip_over_server(tmp_path, monkeypatch):
    # Drive /api/setup and /preferences through a real loopback server bound to
    # a temp config dir, and confirm the plaintext key never lands in kesa.toml.
    # Save now checks the connection first: a mock backend answers the balance.
    import kesa.backends as backends
    from conftest import FakeBackend
    monkeypatch.setattr(backends, "build_backend", lambda *a, **k: FakeBackend())
    config_path = tmp_path / "kesa.toml"
    key_file = tmp_path / "kesa.key.enc"
    httpd = build_server(None, port=0, config_path=config_path, key_file=key_file)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://{HOST}:{port}"
        token = _csrf_token(base)
        payload = json.dumps({
            "api_key": _FAKE_KEY, "wallet_id": "w_server", "backend": "blink",
            "password": "pw-twelve-chars"}).encode("utf-8")
        req = urllib.request.Request(base + "/api/setup", data=payload,
                                     headers={"Content-Type": "application/json",
                                              "X-Kesa-Token": token},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=60) as r:
            res = json.loads(r.read().decode("utf-8"))
        assert res["ok"] is True
        assert isinstance(res["balance"], int)
        # The page Save & connect reloads to keeps the answer on screen...
        _, plain = _get(base + "/settings")            # a plain visit doesn't use it up
        assert 'id="connect-result"' not in plain
        _, page = _get(base + "/settings?connected=1")
        assert 'id="connect-result"' in page
        assert f"Balance {res['balance']:,} sats." in page
        # ...once: leaving and coming back (or a refresh) shows the status alone.
        _, again = _get(base + "/settings?connected=1")
        assert 'id="connect-result"' not in again
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)

    assert key_file.exists()
    assert _FAKE_KEY not in config_path.read_text(encoding="utf-8")


def test_home_connected_is_minimal(tmp_path, monkeypatch):
    # Once connected, Home is one status line + actions: no re-run setup button,
    # no welcome copy, and the wallet id shortened to first 4 + last 4.
    monkeypatch.setattr(serve_mod, "connection_info", lambda *a, **k: {
        "configured": True, "backend": "blink", "key_exists": True,
        "wallet_id": "4f2a9c1e-7b3d-4e5f-9a8b-6c1d2e3f4a5b"})
    out = serve_mod.render_home_page(tmp_path / "kesa.toml",
                                     tmp_path / "kesa.key.enc", None, _prefs(tmp_path))
    assert "Wallet connected" in out
    assert "4f2a…4a5b" in out
    assert "4f2a9c1e" not in out and "6c1d2e3f" not in out
    assert "Re-run setup" not in out and "Connect a wallet" not in out
    assert "Welcome to Kesa" not in out
    assert 'class="dot on"' in out


def test_connect_saves_nothing_when_the_connection_fails(tmp_path, monkeypatch):
    # Setup's Save & connect checks the credentials first; a wrong key or wallet
    # id writes NO key file and NO config.
    import kesa.backends as backends
    from conftest import FakeBackend

    class Unreadable(FakeBackend):
        def balance(self):
            raise RuntimeError("401")

    monkeypatch.setattr(backends, "build_backend", lambda *a, **k: Unreadable())
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    _, res = serve_mod.handle_connect(
        {"api_key": "blink_bad", "wallet_id": "w", "backend": "blink",
         "password": "pw"}, cfg, kf)
    assert res["ok"] is False
    assert not kf.exists() and not cfg.exists()


def test_connect_requires_a_password_before_any_network_call(tmp_path, monkeypatch):
    import kesa.backends as backends
    called = []
    monkeypatch.setattr(backends, "build_backend",
                        lambda *a, **k: called.append(1))
    _, res = serve_mod.handle_connect(
        {"api_key": "blink_x", "wallet_id": "w", "backend": "blink"},
        tmp_path / "kesa.toml", tmp_path / "kesa.key.enc")
    assert res["ok"] is False and "password" in res["error"].lower()
    assert called == []


def test_connect_saves_and_returns_balance_when_the_connection_works(tmp_path, monkeypatch):
    import kesa.backends as backends
    from conftest import FakeBackend
    monkeypatch.setattr(backends, "build_backend", lambda *a, **k: FakeBackend())
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    _, res = serve_mod.handle_connect(
        {"api_key": "blink_ok", "wallet_id": "w1", "backend": "blink",
         "password": "pw-twelve-chars"}, cfg, kf)
    assert res["ok"] is True and isinstance(res["balance"], int)
    assert kf.exists() and "blink_ok" not in cfg.read_text(encoding="utf-8")


def test_connect_needs_a_12_character_password(tmp_path, monkeypatch):
    # Round 4a (finding 11): refused before any network call or file write.
    import kesa.backends as backends
    called = []
    monkeypatch.setattr(backends, "build_backend", lambda *a, **k: called.append(1))
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    _, res = serve_mod.handle_connect(
        {"api_key": "blink_ok", "wallet_id": "w1", "backend": "blink",
         "password": "x" * 11}, cfg, kf)
    assert res["ok"] is False and "12 characters" in res["error"]
    assert called == [] and not kf.exists() and not cfg.exists()
    # The client checks it too, with the same number.
    assert "p.length<12" in serve_mod._APP_JS and "at least 12 characters" in serve_mod._APP_JS


def test_a_key_saved_under_a_short_password_still_unlocks(tmp_path):
    # Existing keys keep working: only a NEW password is held to the minimum.
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    serve_mod.handle_setup({"api_key": "blink_old", "wallet_id": "w1", "backend": "blink",
                            "password": "short"}, cfg, kf)
    assert serve_mod._password_ok("short", kf)
    import kesa.backends as backends
    be = serve_mod.build_send_backend("short", cfg, kf)
    be.close()
