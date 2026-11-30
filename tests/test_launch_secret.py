"""The app answers only the person who started it, and password guessing is slow.

Any program on the computer can reach 127.0.0.1, so the app needs a secret no
page reveals: the launch secret, handed over once as /?k=<secret> (the desktop
window opens with it; `kesa serve` prints it) and kept in an HttpOnly,
SameSite=Strict cookie. Every unlock goes through one rate-limited gate.
Offline: a fake backend, a throwaway key.
"""

from __future__ import annotations

import http.client
import re
import threading

import pytest

from kesa import serve as serve_mod
from kesa.keystore import KeystoreError, write_keyfile
from kesa.serve import HOST, build_server

PASSWORD = "correct horse battery"

pytestmark = pytest.mark.no_app_session


@pytest.fixture
def app(tmp_path):
    httpd = build_server(None, port=0, config_path=tmp_path / "kesa.toml",
                         key_file=tmp_path / "kesa.key.enc")
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


def _req(httpd, method, path, headers=None, body=b""):
    port = httpd.server_address[1]
    conn = http.client.HTTPConnection(HOST, port, timeout=5)
    try:
        conn.request(method, path, body=body,
                     headers={"Host": f"127.0.0.1:{port}", **(headers or {})})
        r = conn.getresponse()
        return r.status, dict(r.getheaders()), r.read().decode("utf-8", "replace")
    finally:
        conn.close()


def _cookie(httpd):
    port = httpd.server_address[1]
    return f"kesa_{port}={httpd.RequestHandlerClass.launch_secret}"


# --------------------------------------------------------------------------- #
# The launch secret.                                                          #
# --------------------------------------------------------------------------- #
def test_without_the_secret_every_page_and_action_is_refused(app):
    for path in ("/", "/settings", "/runs", "/build", "/docs", "/report", "/results.csv"):
        status, _, body = _req(app, "GET", path)
        assert status == 403, path
        assert "csrf-token" not in body                 # no token handed out either
    status, _, _ = _req(app, "POST", "/settings", {"Content-Type":
                        "application/x-www-form-urlencoded"}, b"fee_percent=0")
    assert status == 403


def test_the_secret_link_sets_the_cookie_and_drops_the_secret_from_the_url(app):
    secret = app.RequestHandlerClass.launch_secret
    status, headers, _ = _req(app, "GET", f"/settings?k={secret}&saved=1")
    assert status == 303
    assert headers["Location"] == "/settings?saved=1"       # the secret is gone
    cookie = headers["Set-Cookie"]
    assert cookie.startswith(f"kesa_{app.server_address[1]}={secret}")
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    status, _, body = _req(app, "GET", "/settings", {"Cookie": _cookie(app)})
    assert status == 200 and "csrf-token" in body


def test_the_secret_link_never_leads_off_the_app(app):
    secret = app.RequestHandlerClass.launch_secret
    for path in ("/\\evil.example", "//evil.example", "/x\\y"):
        status, headers, _ = _req(app, "GET", f"{path}?k={secret}")
        where = headers["Location"]
        assert status == 303 and where.startswith("/"), path
        assert not where.startswith("//") and "\\" not in where, path   # stays on the app


def test_a_wrong_or_old_secret_is_refused(app):
    assert _req(app, "GET", "/?k=not-the-secret")[0] == 403
    assert _req(app, "GET", "/?k=%C3%A9")[0] == 403              # non-ASCII: refused, no crash
    assert _req(app, "GET", "/", {"Cookie": f"kesa_{app.server_address[1]}=old"})[0] == 403


def test_each_launch_has_its_own_secret(tmp_path):
    a = build_server(None, port=0, config_path=tmp_path / "kesa.toml")
    b = build_server(None, port=0, config_path=tmp_path / "kesa.toml")
    try:
        assert a.RequestHandlerClass.launch_secret != b.RequestHandlerClass.launch_secret
        assert serve_mod.app_url(a).endswith(f"/?k={a.RequestHandlerClass.launch_secret}")
    finally:
        a.server_close()
        b.server_close()


def test_static_files_need_no_secret(app):
    assert _req(app, "GET", "/static/app.css")[0] == 200


def test_requests_another_site_started_are_refused(app):
    for site in ("cross-site", "same-site"):
        status, _, _ = _req(app, "GET", "/results.csv",
                            {"Cookie": _cookie(app), "Sec-Fetch-Site": site})
        assert status == 403, site
    for site in ("same-origin", "none"):
        assert _req(app, "GET", "/", {"Cookie": _cookie(app), "Sec-Fetch-Site": site})[0] == 200


def test_a_port_in_use_never_sends_the_user_to_whatever_is_there(tmp_path):
    first = build_server(None, port=0, config_path=tmp_path / "kesa.toml")
    try:
        with pytest.raises(serve_mod.PortInUse) as exc:
            build_server(None, port=first.server_address[1],
                         config_path=tmp_path / "kesa.toml")
        assert "http://" not in str(exc.value)
    finally:
        first.server_close()


# --------------------------------------------------------------------------- #
# Password attempts.                                                          #
# --------------------------------------------------------------------------- #
def test_wrong_passwords_are_limited_then_refused_until_restart(tmp_path, monkeypatch):
    kf = tmp_path / "kesa.key.enc"
    write_keyfile(kf, "blink_test_not_real", PASSWORD)
    for _ in range(serve_mod.MAX_WRONG_PASSWORDS - 1):
        with pytest.raises(KeystoreError):
            serve_mod._unlock_key(kf, "wrong guess")
    assert serve_mod._unlock_key(kf, PASSWORD).secret == "blink_test_not_real"   # resets
    for _ in range(serve_mod.MAX_WRONG_PASSWORDS):
        with pytest.raises(KeystoreError):
            serve_mod._unlock_key(kf, "wrong guess")
    # Locked: even the right password is refused now.
    with pytest.raises(KeystoreError, match="Too many wrong passwords"):
        serve_mod._unlock_key(kf, PASSWORD)
    with pytest.raises(serve_mod.SendError, match="Too many wrong passwords"):
        serve_mod.build_send_backend(PASSWORD, tmp_path / "kesa.toml", kf)


def test_each_wrong_password_waits(tmp_path, monkeypatch):
    kf = tmp_path / "kesa.key.enc"
    write_keyfile(kf, "blink_test_not_real", PASSWORD)
    slept = []
    monkeypatch.setattr(serve_mod, "WRONG_PASSWORD_DELAY", 1.0)
    monkeypatch.setattr(serve_mod, "_pause", slept.append)
    with pytest.raises(KeystoreError):
        serve_mod._unlock_key(kf, "wrong guess")
    assert slept == [1.0]
    serve_mod._unlock_key(kf, PASSWORD)
    assert slept == [1.0]                                    # no wait when right


def test_the_banner_link_carries_the_secret(tmp_path, capsys, monkeypatch):
    def stop(self):
        raise KeyboardInterrupt
    monkeypatch.setattr(serve_mod._LoopbackServer, "serve_forever", stop)
    serve_mod.serve(port=0, config_path=tmp_path / "kesa.toml")
    out = capsys.readouterr().out
    assert re.search(r"http://127\.0\.0\.1:\d+/\?k=[A-Za-z0-9_-]{20,}", out)


def test_a_results_file_being_replaced_is_waited_for(tmp_path, monkeypatch):
    # The runner replacing the file makes a read fail for a moment on Windows;
    # the report and the CSV download wait it out instead of dropping.
    f = tmp_path / "r.results.csv"
    f.write_text("address,amount_sats\n", encoding="utf-8")
    real = type(f).read_text
    fails = [PermissionError(13, "in use"), PermissionError(13, "in use")]

    def flaky(self, *a, **k):
        if fails:
            raise fails.pop()
        return real(self, *a, **k)
    monkeypatch.setattr(type(f), "read_text", flaky)
    monkeypatch.setattr(serve_mod.time, "sleep", lambda s: None)
    assert serve_mod._read_text_retrying(f) == "address,amount_sats\n"
