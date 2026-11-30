"""Settings' Change the password: the saved key re-encrypted under a new password
(what ``kesa key rotate`` does), without entering the key again. Offline.

It needs the current password (the app's wrong-password pause and lockout
count), never runs while a run is sending, and leaves the key file untouched on
any refusal.
"""
from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import kesa.serve as serve_mod
from kesa.keystore import KeystoreError, read_credential, write_credential
from kesa.serve import (HOST, MAX_WRONG_PASSWORDS, TOO_MANY_WRONG, RunManager, build_server,
                        handle_change_password, render_settings_page)

_KEY = "blink_test_key_do_not_log_1234567890"
_OLD = "old-password-1234"
_NEW = "new-password-5678"


def _saved(tmp_path) -> Path:
    kf = tmp_path / "kesa.key.enc"
    write_credential(kf, "blink", _KEY, _OLD)
    return kf


def _change(kf, current=_OLD, new=_NEW, confirm=None, mgr=None):
    return handle_change_password({"current_password": current, "password": new,
                                   "password2": new if confirm is None else confirm},
                                  kf, mgr)[1]


def test_the_key_is_re_encrypted_under_the_new_password(tmp_path):
    kf = _saved(tmp_path)
    assert _change(kf)["ok"] is True
    assert read_credential(kf, _NEW).secret == _KEY          # same key, new password
    with pytest.raises(KeystoreError):
        read_credential(kf, _OLD)                             # the old one no longer opens it


@pytest.mark.parametrize("kw, words", [
    ({"current": ""}, "Enter your current password"),
    ({"new": "short", "confirm": "short"}, "at least"),
    ({"confirm": "something-else-99"}, "do not match"),
    ({"new": _OLD, "confirm": _OLD}, "same as the current one"),
    ({"current": "wrong-password-00"}, "current password is wrong"),
])
def test_every_refusal_leaves_the_key_file_untouched(tmp_path, kw, words):
    kf = _saved(tmp_path)
    before = kf.read_bytes()
    res = _change(kf, **kw)
    assert res["ok"] is False and words in res["error"]
    assert kf.read_bytes() == before
    assert read_credential(kf, _OLD).secret == _KEY


def test_no_saved_wallet_is_refused(tmp_path):
    res = _change(tmp_path / "kesa.key.enc")
    assert res["ok"] is False and "Connect one first" in res["error"]
    assert not (tmp_path / "kesa.key.enc").exists()


def test_wrong_passwords_count_towards_the_apps_lockout(tmp_path):
    kf = _saved(tmp_path)
    for _ in range(MAX_WRONG_PASSWORDS - 1):
        assert "wrong" in _change(kf, current="wrong-password-00")["error"]
    assert _change(kf, current="wrong-password-00")["error"] == TOO_MANY_WRONG
    # Locked: even the right password is refused now, and nothing changed.
    assert _change(kf)["error"] == TOO_MANY_WRONG
    assert read_credential(kf, _OLD).secret == _KEY


def test_never_while_a_run_is_sending(tmp_path):
    kf = _saved(tmp_path)
    mgr = RunManager(synchronous=True)
    with mgr.exclusive() as free:                 # stands in for a run in flight
        assert free
        res = _change(kf, mgr=mgr)
    assert res["ok"] is False and "busy" in res["error"]
    assert read_credential(kf, _OLD).secret == _KEY
    assert _change(kf, mgr=mgr)["ok"] is True   # free again: it goes ahead


def test_a_failed_write_keeps_the_current_password(tmp_path, monkeypatch):
    kf = _saved(tmp_path)

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(serve_mod, "write_credential", boom)
    res = _change(kf)
    assert res["ok"] is False and "current password still works" in res["error"]
    assert read_credential(kf, _OLD).secret == _KEY


def test_settings_offers_it_only_once_a_wallet_is_saved(tmp_path):
    cfg = tmp_path / "kesa.toml"
    kf = tmp_path / "kesa.key.enc"
    page = render_settings_page(cfg, kf, serve_mod.load_prefs(cfg))
    assert 'id="change-password"' not in page
    write_credential(kf, "blink", _KEY, _OLD)
    page = render_settings_page(cfg, kf, serve_mod.load_prefs(cfg))
    assert '<summary>Change the password</summary>' in page
    assert 'id="cp_current"' in page and 'id="btn-cp"' in page
    assert "add your API key again" not in page and "add your connection string again" not in page
    # The key is never put on the page.
    assert _KEY not in page


def test_the_script_sends_only_the_two_passwords():
    js = serve_mod._APP_JS
    part = js[js.index("function wireChangePassword(){"):js.index("function wireSetup(){")]
    assert "post('/api/change-password', {current_password:cur, password:p, password2:p2})" in part
    assert "api_key" not in part and "nwc_uri" not in part
    assert "wireChangePassword();" in js


def test_over_the_server_it_needs_the_session_token(tmp_path):
    kf = _saved(tmp_path)
    httpd = build_server(None, port=0, config_path=tmp_path / "kesa.toml", key_file=kf)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://{HOST}:{port}"
        with urllib.request.urlopen(base + "/", timeout=60) as r:
            token = re.search(r'name="csrf-token" content="([^"]+)"',
                              r.read().decode("utf-8")).group(1)
        body = json.dumps({"current_password": _OLD, "password": _NEW,
                           "password2": _NEW}).encode("utf-8")

        def post(headers):
            req = urllib.request.Request(base + "/api/change-password", data=body,
                                         headers={"Content-Type": "application/json",
                                                  **headers}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.loads(e.read().decode("utf-8"))
        status, res = post({})                           # no token: refused
        assert status == 403 and res["ok"] is False
        assert read_credential(kf, _OLD).secret == _KEY
        status, res = post({"X-Kesa-Token": token})
        assert status == 200 and res["ok"] is True
        assert read_credential(kf, _NEW).secret == _KEY
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


def test_a_damaged_key_file_is_said_plainly_and_left_alone(tmp_path):
    kf = tmp_path / "kesa.key.enc"
    kf.write_bytes(b"not a kesa key file")
    res = _change(kf)
    assert res["ok"] is False and "can't be opened" in res["error"]
    assert kf.read_bytes() == b"not a kesa key file"


def test_the_key_is_decrypted_once(tmp_path, monkeypatch):
    kf = _saved(tmp_path)
    calls = []
    real = serve_mod.read_credential

    def counting(*a, **k):
        calls.append(1)
        return real(*a, **k)
    monkeypatch.setattr(serve_mod, "read_credential", counting)
    assert _change(kf)["ok"] is True and len(calls) == 1
    assert read_credential(kf, _NEW).secret == _KEY


def test_a_key_file_not_confirmed_private_is_warned_about(tmp_path, monkeypatch):
    kf = _saved(tmp_path)
    real = serve_mod.write_credential
    monkeypatch.setattr(serve_mod, "write_credential",
                        lambda *a, **k: (real(*a, **k), False)[1])
    res = _change(kf)
    assert res["ok"] is True and "only your account" in res["warning"]
