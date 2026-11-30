"""Web-hardening tests (docs/security.md, "The app").

Everything here is offline and money-free. We prove the loopback app defends
itself: a per-session token is required on every state-changing POST, the
Host/Origin headers are checked (anti DNS-rebinding), the api_url is constrained
to an https allowlist (anti SSRF), a strict CSP is sent with no inline scripts,
and server-supplied messages are inserted via textContent (not innerHTML).
"""

from __future__ import annotations

import json
import re
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

import kesa.serve as serve_mod
from kesa import backends
from kesa.serve import HOST, build_server
from conftest import app_cookie

_PAYOUT_CSV = ("address,amount_sats,memo\n"
               "a@blink.sv,21,first\nb@blink.sv,50,second\n")


@pytest.fixture
def app(tmp_path):
    httpd = build_server(None, port=0, config_path=tmp_path / "kesa.toml",
                         key_file=tmp_path / "kesa.key.enc")
    assert httpd.server_address[0] == HOST          # loopback ONLY
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield (HOST, port)
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


def _base(app):
    return f"http://{app[0]}:{app[1]}"


def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status, r.read().decode("utf-8"), r.headers


def _csrf_token(app):
    _, body, _ = _get(_base(app) + "/")
    m = re.search(r'name="csrf-token" content="([^"]+)"', body)
    assert m, "served page is missing the CSRF token meta tag"
    return m.group(1)


def _raw(app, method, path, headers, body=b""):
    """Send a fully hand-rolled HTTP/1.1 request so we control Host/Origin."""
    s = socket.create_connection(app, timeout=5)
    cookie = app_cookie(app[1])
    if cookie and not any(k.lower() == 'cookie' for k in headers):
        headers = {**headers, 'Cookie': cookie}
    try:
        lines = [f"{method} {path} HTTP/1.1"]
        for k, v in headers.items():
            lines.append(f"{k}: {v}")
        lines.append(f"Content-Length: {len(body)}")
        lines.append("Connection: close")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body
        s.sendall(raw)
        buf = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    status_line = buf.split(b"\r\n", 1)[0]
    status = int(status_line.split(b" ")[1])
    return status, buf


# --------------------------------------------------------------------------- #
# Per-session token: forged POST without it is rejected (CSRF defence).       #
# --------------------------------------------------------------------------- #
def test_form_post_without_token_is_rejected(app):
    base = _base(app)
    data = urllib.parse.urlencode({"payout_csv": _PAYOUT_CSV}).encode("utf-8")
    req = urllib.request.Request(
        base + "/review", data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=60)
    exc.value.close()       # never left for the garbage collector to close later
    assert exc.value.code == 403


def test_form_post_with_wrong_token_is_rejected(app):
    base = _base(app)
    data = urllib.parse.urlencode(
        {"payout_csv": _PAYOUT_CSV, "csrf_token": "not-the-real-token"}).encode("utf-8")
    req = urllib.request.Request(
        base + "/review", data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=60)
    exc.value.close()       # never left for the garbage collector to close later
    assert exc.value.code == 403


def test_form_post_with_valid_token_is_accepted(app):
    base = _base(app)
    token = _csrf_token(app)
    data = urllib.parse.urlencode(
        {"payout_csv": _PAYOUT_CSV, "csrf_token": token}).encode("utf-8")
    req = urllib.request.Request(
        base + "/review", data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        assert r.status == 200
        assert "71 sats" in r.read().decode("utf-8")   # 21 + 50


def test_json_post_without_token_header_is_rejected(app):
    base = _base(app)
    payload = json.dumps({"api_key": "k", "wallet_id": "w", "backend": "blink"}).encode()
    req = urllib.request.Request(
        base + "/api/setup", data=payload,
        headers={"Content-Type": "application/json"}, method="POST")
    # No X-Kesa-Token header -> 403 (as JSON).
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=60)
    exc.value.close()       # never left for the garbage collector to close later
    assert exc.value.code == 403


# --------------------------------------------------------------------------- #
# Host / Origin checks (anti DNS-rebinding).                                  #
# --------------------------------------------------------------------------- #
def test_bad_host_header_is_rejected(app):
    # A DNS-rebinding page reaches the server with the attacker's Host value.
    status, _ = _raw(app, "GET", "/", {"Host": "evil.example.com"})
    assert status == 403


def test_good_host_header_is_accepted(app):
    status, _ = _raw(app, "GET", "/", {"Host": f"127.0.0.1:{app[1]}"})
    assert status == 200


def test_post_with_foreign_origin_is_rejected(app):
    # Correct Host (so it is not the Host check firing) but a cross-site Origin.
    token = _csrf_token(app)
    body = urllib.parse.urlencode(
        {"payout_csv": _PAYOUT_CSV, "csrf_token": token}).encode("utf-8")
    status, _ = _raw(app, "POST", "/review",
                     {"Host": f"127.0.0.1:{app[1]}",
                      "Origin": "http://evil.example.com",
                      "Content-Type": "application/x-www-form-urlencoded"}, body)
    assert status == 403


def test_post_with_own_origin_is_accepted(app):
    token = _csrf_token(app)
    body = urllib.parse.urlencode(
        {"payout_csv": _PAYOUT_CSV, "csrf_token": token}).encode("utf-8")
    status, raw = _raw(app, "POST", "/review",
                       {"Host": f"127.0.0.1:{app[1]}",
                        "Origin": f"http://127.0.0.1:{app[1]}",
                        "Content-Type": "application/x-www-form-urlencoded"}, body)
    assert status == 200


# --------------------------------------------------------------------------- #
# SSRF: api_url constrained to https + an allowlisted host.                    #
# --------------------------------------------------------------------------- #
def test_api_url_validator_allows_only_https_allowlisted_host():
    assert backends.api_url_ok("https://api.blink.sv/graphql") is True
    assert backends.api_url_ok("http://api.blink.sv/graphql") is False   # not https
    assert backends.api_url_ok("https://evil.example.com/graphql") is False
    assert backends.api_url_ok("https://169.254.169.254/latest/meta-data") is False
    assert backends.api_url_ok("file:///etc/passwd") is False
    assert backends.api_url_ok("") is False


def test_test_connection_rejects_off_allowlist_url(monkeypatch):
    # Even with a backend available, an off-allowlist URL must never be called.
    import kesa.backends as backends
    monkeypatch.setattr(backends, "build_backend",
                        lambda *a, **k: pytest.fail("must not build a backend for a bad URL"))
    status, res = serve_mod.handle_test_connection(
        {"api_key": "k", "wallet_id": "w", "backend": "blink",
         "api_url": "https://evil.example.com/graphql"})
    assert status == 200 and res["ok"] is False
    assert "approved" in res["error"].lower() or "https" in res["error"].lower()


def test_setup_rejects_off_allowlist_url(tmp_path):
    config_path = tmp_path / "kesa.toml"
    key_file = tmp_path / "kesa.key.enc"
    status, res = serve_mod.handle_setup(
        {"api_key": "k", "wallet_id": "w", "backend": "blink",
         "api_url": "http://api.blink.sv/graphql", "password": "pw"},
        config_path, key_file)
    assert res["ok"] is False
    assert not key_file.exists()           # nothing written for a bad URL


# --------------------------------------------------------------------------- #
# CSP + no inline script + externalised assets.                               #
# --------------------------------------------------------------------------- #
_APP_PAGES = ("/", "/settings", "/build", "/docs", "/docs/csv")


def test_csp_header_present_and_strict(app):
    for path in _APP_PAGES:
        _, _, headers = _get(_base(app) + path)
        csp = headers.get("Content-Security-Policy", "")
        assert "default-src 'self'" in csp, f"{path} missing default-src"
        assert "script-src 'self'" in csp, f"{path} missing script-src"
        # Scripts must NOT be allowed inline or from remote origins.
        assert "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";", 1)[0]
        assert headers.get("X-Content-Type-Options") == "nosniff"


def test_referrer_policy_keeps_form_origin(app):
    # Regression (GUI dogfood, 25 Nov 2026): "no-referrer" makes browsers send
    # `Origin: null` on form POSTs, which the origin check refuses, breaking every
    # form in a real browser. "same-origin" sends the real Origin to this app and
    # still leaks no referrer elsewhere.
    for path in _APP_PAGES:
        _, _, headers = _get(_base(app) + path)
        assert headers.get("Referrer-Policy") == "same-origin", path


def test_null_origin_post_is_still_refused(app):
    # The fix must not loosen the guard: an opaque (null) Origin stays refused,
    # even WITH a valid session token, on a plain form route and on the money
    # route. The token is valid so only the Origin check can be what refuses it.
    import urllib.parse
    host, port = app
    token = _csrf_token(app)
    body = urllib.parse.urlencode(
        {"payout_csv": _PAYOUT_CSV, "csrf_token": token}).encode("utf-8")
    for path in ("/build", "/send"):
        status, raw = _raw(app, "POST", path, {
            "Host": f"127.0.0.1:{port}", "Origin": "null",
            "Content-Type": "application/x-www-form-urlencoded"}, body)
        assert status == 403, path
        assert b"Request origin is not this local app." in raw, path


def test_app_pages_have_no_inline_script(app):
    for path in _APP_PAGES:
        _, body, _ = _get(_base(app) + path)
        for tag in re.findall(r"<script\b[^>]*>", body):
            assert "src=" in tag, f"inline <script> found on {path}: {tag}"


def test_static_assets_are_served(app):
    base = _base(app)
    status, css, headers = _get(base + "/static/app.css")
    assert status == 200
    assert "text/css" in headers.get("Content-Type", "")
    assert ".wrap" in css                       # it is the real stylesheet
    status, js, headers = _get(base + "/static/app.js")
    assert status == 200
    assert "javascript" in headers.get("Content-Type", "")
    assert "/api/setup" in js                   # behaviour lives here now


def _get_bytes(app, path):
    req = urllib.request.Request(_base(app) + path)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as exc:
        return exc.code, b"", exc.headers


def test_brand_assets_are_served_from_the_allowlist(app):
    # Brand pass: the wordmark, favicon and self-hosted IBM Plex fonts are served
    # same-origin (CSP font-src/img-src 'self'), each with its real type.
    for path, ctype, magic in (
            ("/static/wordmark.svg", "image/svg+xml", b"<svg"),
            ("/static/icon.svg", "image/svg+xml", b"<svg"),
            ("/static/fonts/IBMPlexSans-SemiBold-Latin1.woff2", "font/woff2", b"wOF2"),
            ("/static/fonts/IBMPlexMono-Regular-Latin1.woff2", "font/woff2", b"wOF2")):
        status, body, headers = _get_bytes(app, path)
        assert status == 200, path
        assert headers.get("Content-Type") == ctype, path
        assert magic in body[:400], path
        assert "default-src 'self'" in headers.get("Content-Security-Policy", "")
    # Every page links the favicon and shows the wordmark, not the old text logo.
    _, page, _ = _get(_base(app) + "/")
    assert 'href="/static/icon.svg"' in page
    assert 'src="/static/wordmark.svg"' in page
    assert "Lightning batch payouts" not in page


def test_only_allowlisted_static_files_are_served(app):
    # The asset route is a fixed map: anything else under /static - the licence
    # file, an unknown font, a traversal attempt - is not served.
    for path in ("/static/fonts/OFL.txt", "/static/fonts/evil.woff2",
                 "/static/../serve.py", "/static/fonts/../../serve.py",
                 "/static/%2e%2e/serve.py", "/static/"):
        status, body, _ = _get_bytes(app, path)
        assert status != 200 or b"def serve" not in body, path
        assert b"import" not in body, path
        if path != "/static/":
            assert status == 404, path


def test_every_shipped_brand_asset_exists():
    # The allowlist must not point at a missing file (packaging regression).
    for rel, _ in serve_mod._STATIC_FILES.values():
        assert (serve_mod._STATIC_DIR / rel).is_file(), rel


def test_app_js_uses_textcontent_not_innerhtml():
    # Gate 5: server-supplied messages are inserted with textContent / text
    # nodes, NEVER innerHTML, so an echoed value cannot inject markup.
    js = serve_mod._APP_JS
    assert "innerHTML" not in js
    assert "textContent" in js


# --------------------------------------------------------------------------- #
# The /report page keeps a strict (nonce-based) script policy.                #
# --------------------------------------------------------------------------- #
def test_report_served_with_nonce_csp(tmp_path):
    results = tmp_path / "batch.results.csv"
    results.write_text(
        "address,amount_sats,memo,id,status,tx_id,fee_sats,settled_at,error\n"
        "a@blink.sv,21,first,r1,paid,txAAA,1,2026-11-24T00:00:00Z,\n",
        encoding="utf-8")
    httpd = build_server(results, port=0, config_path=tmp_path / "kesa.toml",
                         key_file=tmp_path / "kesa.key.enc")
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        _, body, headers = _get(f"http://{HOST}:{port}/report")
        csp = headers.get("Content-Security-Policy", "")
        # The report's one trusted inline script runs via a nonce; no
        # 'unsafe-inline' for scripts anywhere.
        assert "nonce-" in csp
        m = re.search(r"script-src\b([^;]*)", csp)
        assert m and "'unsafe-inline'" not in m.group(1)
        assert re.search(r"<script nonce=", body)
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)
