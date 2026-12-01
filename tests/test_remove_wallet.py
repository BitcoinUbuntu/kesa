"""Remove this wallet (Settings) and ``kesa key remove``: the saved key file
deleted from this computer, behind its password. Offline.

It needs the current password (in the app through the wrong-password pause and
lockout), never runs while a run is sending, holds the key file's lock for its
check-then-delete, and leaves the file in place on any refusal. Afterwards
Settings shows Not connected. Not a revoke: the page says so.
"""
from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import kesa.serve as serve_mod
from kesa import cli
from kesa.keystore import KeystoreError, read_credential, remove_keyfile, write_credential
from kesa.runlock import results_lock
from kesa.serve import (HOST, MAX_WRONG_PASSWORDS, TOO_MANY_WRONG, RunManager, build_server,
                        handle_remove_wallet, render_settings_page)

_KEY = "blink_test_key_do_not_log_1234567890"
_PW = "the-password-1234"


@pytest.fixture(autouse=True)
def _no_key_file_in_env(monkeypatch):
    # (conftest already drops the wrong-password pause and resets the count.)
    monkeypatch.delenv("KESA_KEY_FILE", raising=False)


def _saved(tmp_path) -> Path:
    (tmp_path / "kesa.toml").write_text('[kesa]\nwallet_id = "w1"\n', encoding="utf-8")
    kf = tmp_path / "kesa.key.enc"
    write_credential(kf, "blink", _KEY, _PW)
    return kf


def _remove(kf, current=_PW, mgr=None):
    return handle_remove_wallet({"current_password": current}, kf, mgr)[1]


def _flat(text: str) -> str:
    return " ".join(text.split())


def _settings(tmp_path, kf) -> str:
    cfg = tmp_path / "kesa.toml"
    return render_settings_page(cfg, kf, serve_mod.load_prefs(cfg))


# -- the app ------------------------------------------------------------------
def test_the_key_file_goes_and_settings_shows_not_connected(tmp_path):
    kf = _saved(tmp_path)
    assert "<b>Connected</b>" in _settings(tmp_path, kf)
    assert _remove(kf)["ok"] is True
    assert not kf.exists()
    page = _settings(tmp_path, kf)
    assert "<b>Not connected</b>" in page and "<b>Connected</b>" not in page
    # Nothing left to remove or re-encrypt; connecting needs no current password.
    assert 'id="remove-wallet"' not in page and 'id="change-password"' not in page
    assert 'id="current_password"' not in page


@pytest.mark.parametrize("current, words", [
    ("", "Enter your current password"),
    ("wrong-password-00", "current password is wrong"),
])
def test_a_refusal_leaves_the_key_file_untouched(tmp_path, current, words):
    kf = _saved(tmp_path)
    before = kf.read_bytes()
    res = _remove(kf, current=current)
    assert res["ok"] is False and words in res["error"]
    assert kf.read_bytes() == before
    assert read_credential(kf, _PW).secret == _KEY


def test_no_saved_wallet_is_refused(tmp_path):
    res = _remove(tmp_path / "kesa.key.enc")
    assert res["ok"] is False and "No wallet is saved" in res["error"]
    # Not even its folder (a stale page): the same answer, not "couldn't be saved".
    res = _remove(tmp_path / "gone" / "kesa.key.enc", mgr=RunManager(synchronous=True))
    assert res == {"ok": False, "error": "No wallet is saved."}


def test_wrong_passwords_count_towards_the_apps_lockout(tmp_path):
    kf = _saved(tmp_path)
    for _ in range(MAX_WRONG_PASSWORDS - 1):
        assert "wrong" in _remove(kf, current="wrong-password-00")["error"]
    assert _remove(kf, current="wrong-password-00")["error"] == TOO_MANY_WRONG
    # Locked: even the right password is refused now, and the file stays.
    assert _remove(kf)["error"] == TOO_MANY_WRONG
    assert kf.exists()


def test_never_while_a_run_is_sending(tmp_path):
    kf = _saved(tmp_path)
    mgr = RunManager(synchronous=True)
    with mgr.exclusive() as free:                 # stands in for a run in flight
        assert free
        res = _remove(kf, mgr=mgr)
    assert res["ok"] is False and "busy" in res["error"]
    assert read_credential(kf, _PW).secret == _KEY
    assert _remove(kf, mgr=mgr)["ok"] is True    # free again: it goes ahead
    assert not kf.exists()


def test_never_while_a_run_sends_in_another_copy_of_kesa(tmp_path, monkeypatch):
    """A run in another copy (the desktop app beside `kesa serve`, or `kesa
    pay`) holds the machine-wide run mutex, which this app's own lock can't
    see: Remove refuses, before the password, and deletes nothing."""
    kf = _saved(tmp_path)
    monkeypatch.setattr(serve_mod.runlock, "run_live_on_this_machine", lambda name=None: True)
    for mgr in (None, RunManager(synchronous=True)):
        res = _remove(kf, current="wrong-password-00", mgr=mgr)
        assert res == {"ok": False, "error": serve_mod.runlock.REMOVE_WHILE_SENDING}
    assert read_credential(kf, _PW).secret == _KEY
    # Never asked about the password, so no wrong guess was counted.
    assert serve_mod._PASSWORD_GATE.wrong == 0
    monkeypatch.setattr(serve_mod.runlock, "run_live_on_this_machine", lambda name=None: False)
    assert _remove(kf)["ok"] is True and not kf.exists()


def test_never_while_someone_else_holds_the_key_file(tmp_path):
    """`kesa key set` / `rotate` in another window hold the key file's lock for
    their read-then-write: Remove refuses meanwhile, and deletes nothing."""
    kf = _saved(tmp_path)
    with results_lock(kf):
        res = _remove(kf)
    assert res["ok"] is False and "another copy" in res["error"]
    assert read_credential(kf, _PW).secret == _KEY


def test_a_damaged_key_file_is_said_plainly_and_left_alone(tmp_path):
    kf = tmp_path / "kesa.key.enc"
    kf.write_bytes(b"not a kesa key file")
    res = _remove(kf)
    assert res["ok"] is False and "can't be opened" in res["error"]
    assert kf.read_bytes() == b"not a kesa key file"


def test_a_failed_delete_says_nothing_changed(tmp_path, monkeypatch):
    kf = _saved(tmp_path)
    real = Path.unlink

    def boom(self, *a, **k):
        if self == kf:
            raise PermissionError("in use")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", boom)
    res = _remove(kf)
    assert res["ok"] is False and "couldn't be deleted" in res["error"]
    assert read_credential(kf, _PW).secret == _KEY


def test_settings_offers_it_beside_connect_a_different_wallet(tmp_path):
    kf = tmp_path / "kesa.key.enc"
    assert 'id="remove-wallet"' not in _settings(tmp_path, kf)     # nothing saved yet
    kf = _saved(tmp_path)
    page = _settings(tmp_path, kf)
    assert '<summary>Remove this wallet</summary>' in page
    assert page.index("Connect a different") < page.index("Remove this wallet")
    assert 'id="rw_current"' in page and 'id="btn-rw"' in page
    # Says plainly it isn't a revoke.
    assert "It keeps working until you revoke it in your wallet." in _flat(page)
    assert _KEY not in page


def test_the_script_sends_only_the_password():
    js = serve_mod._APP_JS
    part = js[js.index("function wireRemoveWallet(){"):js.index("function wireSetup(){")]
    assert "post('/api/remove-wallet', {current_password:cur})" in part
    assert "window.location='/settings'" in part
    assert "wireRemoveWallet();" in js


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
        body = json.dumps({"current_password": _PW}).encode("utf-8")

        def post(headers):
            req = urllib.request.Request(base + "/api/remove-wallet", data=body,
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
        assert kf.exists()
        status, res = post({"X-Kesa-Token": token})
        assert status == 200 and res["ok"] is True
        assert not kf.exists()
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


# -- the keystore ---------------------------------------------------------------
def test_remove_keyfile_needs_the_password(tmp_path):
    kf = _saved(tmp_path)
    with pytest.raises(KeystoreError):
        remove_keyfile(kf, "wrong-password-00")
    assert read_credential(kf, _PW).secret == _KEY
    remove_keyfile(kf, _PW)
    assert not kf.exists()


def test_remove_keyfile_refuses_while_the_key_file_is_held(tmp_path):
    kf = _saved(tmp_path)
    with results_lock(kf):
        with pytest.raises(KeystoreError, match="another copy"):
            remove_keyfile(kf, _PW)
    assert kf.exists()


# -- kesa key remove ------------------------------------------------------------
def _cli(monkeypatch, argv, password=_PW):
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: password)
    return cli.main(["key", "remove", *argv])


def test_cli_removes_the_key_and_the_app_shows_not_connected(tmp_path, monkeypatch, capsys):
    kf = _saved(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert _cli(monkeypatch, []) == 0
    out = capsys.readouterr().out
    assert "revoke it in your wallet" in out and f"Removed: {kf}" in out
    assert "another saved key" not in out
    assert not kf.exists()
    assert "<b>Not connected</b>" in _settings(tmp_path, kf)


def test_cli_wrong_password_removes_nothing(tmp_path, monkeypatch, capsys):
    kf = _saved(tmp_path)
    before = kf.read_bytes()
    monkeypatch.chdir(tmp_path)
    assert _cli(monkeypatch, [], password="wrong-password-00") == 2
    assert "Nothing was removed." in capsys.readouterr().err
    assert kf.read_bytes() == before


def test_cli_refuses_while_settings_holds_the_key_file(tmp_path, monkeypatch, capsys):
    """Settings holds the key file's lock for its read-then-write: `kesa key
    remove` refuses meanwhile, and deletes nothing."""
    kf = _saved(tmp_path)
    monkeypatch.chdir(tmp_path)
    with results_lock(kf):
        assert _cli(monkeypatch, []) == 2
    assert "another copy" in capsys.readouterr().err
    assert read_credential(kf, _PW).secret == _KEY


def test_cli_refuses_while_a_run_sends_on_this_computer(tmp_path, monkeypatch, capsys):
    """A live run anywhere on this computer (the app, kesa serve, kesa pay):
    `kesa key remove` refuses without asking for the password."""
    kf = _saved(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "run_live_on_this_machine", lambda name=None: True)
    asked = []
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: asked.append(1) or _PW)
    assert cli.main(["key", "remove"]) == 2
    assert "A payout is sending on this computer" in capsys.readouterr().err and not asked
    assert read_credential(kf, _PW).secret == _KEY


def test_cli_refuses_when_a_run_starts_while_the_password_is_typed(tmp_path, monkeypatch,
                                                                   capsys):
    kf = _saved(tmp_path)
    monkeypatch.chdir(tmp_path)
    live = [False]
    monkeypatch.setattr(cli, "run_live_on_this_machine", lambda name=None: live[0])

    def typed(*a, **k):
        live[0] = True                   # a run started meanwhile
        return _PW
    monkeypatch.setattr(cli.getpass, "getpass", typed)
    assert cli.main(["key", "remove"]) == 2
    assert "A payout is sending on this computer" in capsys.readouterr().err
    assert read_credential(kf, _PW).secret == _KEY


@pytest.mark.real_run_mutex
@pytest.mark.skipif(os.name != "nt", reason="the run mutex is Windows only")
def test_the_run_mutex_is_seen_from_here_while_held():
    """The real Windows call, on a mutex name of its own (a real Kesa sending
    on this computer never changes the answer)."""
    from kesa.runlock import run_live_on_this_machine, windows_mutex
    name = f"Kesa-test-{os.getpid()}-{threading.get_ident()}"
    assert run_live_on_this_machine(name) is False
    with windows_mutex(name):
        assert run_live_on_this_machine(name) is True
    assert run_live_on_this_machine(name) is False


@pytest.mark.real_run_mutex
@pytest.mark.skipif(os.name == "nt", reason="elsewhere there is no run mutex")
def test_without_a_run_mutex_nothing_is_seen():
    from kesa.runlock import run_live_on_this_machine
    assert run_live_on_this_machine() is False


def test_cli_with_no_saved_key(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kesa.toml").write_text("", encoding="utf-8")
    asked = []
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: asked.append(1) or _PW)
    assert cli.main(["key", "remove"]) == 2
    assert "no saved key" in capsys.readouterr().err and not asked


def test_cli_removes_the_key_file_a_send_would_unlock(tmp_path, monkeypatch):
    """key_file in kesa.toml (as `kesa key set --key-file` writes it) is the one
    removed, never the default one beside the config."""
    elsewhere = tmp_path / "keys" / "mine.enc"
    elsewhere.parent.mkdir()
    write_credential(elsewhere, "blink", _KEY, _PW)
    beside = tmp_path / "kesa.key.enc"
    write_credential(beside, "blink", _KEY, "another-password-9")
    (tmp_path / "kesa.toml").write_text(
        f'[kesa]\nwallet_id = "w1"\nkey_file = {json.dumps(str(elsewhere))}\n',
        encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert _cli(monkeypatch, []) == 0
    assert not elsewhere.exists() and beside.exists()


def test_cli_with_key_file_given(tmp_path, monkeypatch, capsys):
    kf = tmp_path / "other.enc"
    write_credential(kf, "nwc", "nostr+walletconnect://x", _PW)
    monkeypatch.chdir(tmp_path)
    assert _cli(monkeypatch, ["--key-file", str(kf)]) == 0
    assert not kf.exists()
    assert "another saved key" not in capsys.readouterr().out


def test_cli_says_when_the_apps_key_is_still_there(tmp_path, monkeypatch, capsys):
    """Removing some other key file never claims the app is disconnected: the
    one beside the config (the app's) is named when it is still there."""
    kf = _saved(tmp_path)
    old = tmp_path / "old.enc"
    write_credential(old, "blink", _KEY, _PW)
    monkeypatch.chdir(tmp_path)
    assert _cli(monkeypatch, ["--key-file", str(old)]) == 0
    assert not old.exists() and kf.exists()
    assert f"another saved key is still at {kf}" in capsys.readouterr().out


def test_cli_kesa_key_file_wins_over_the_setting(tmp_path, monkeypatch):
    from_env = tmp_path / "env.enc"
    from_setting = tmp_path / "setting.enc"
    for f in (from_env, from_setting):
        write_credential(f, "blink", _KEY, _PW)
    (tmp_path / "kesa.toml").write_text(
        f'[kesa]\nkey_file = {json.dumps(str(from_setting))}\n', encoding="utf-8")
    monkeypatch.setenv("KESA_KEY_FILE", str(from_env))
    monkeypatch.chdir(tmp_path)
    assert _cli(monkeypatch, []) == 0
    assert not from_env.exists() and from_setting.exists()     # as a send would unlock


def test_cli_a_damaged_key_file_is_kept_and_says_what_to_do(tmp_path, monkeypatch, capsys):
    kf = tmp_path / "kesa.key.enc"
    kf.write_bytes(b"not a kesa key file")
    monkeypatch.chdir(tmp_path)
    assert _cli(monkeypatch, []) == 2
    err = capsys.readouterr().err
    assert "Nothing was removed." in err and "delete the file by hand" in err
    assert kf.read_bytes() == b"not a kesa key file"


def test_cli_wrong_password_gives_no_delete_hint(tmp_path, monkeypatch, capsys):
    _saved(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert _cli(monkeypatch, [], password="wrong-password-00") == 2
    assert "by hand" not in capsys.readouterr().err


def test_cli_a_failed_delete_keeps_the_file(tmp_path, monkeypatch, capsys):
    kf = _saved(tmp_path)
    real = Path.unlink

    def boom(self, *a, **k):
        if self == kf:
            raise PermissionError(13, "in use")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", boom)
    monkeypatch.chdir(tmp_path)
    assert _cli(monkeypatch, []) == 2
    assert "Could not delete key file" in capsys.readouterr().err
    assert read_credential(kf, _PW).secret == _KEY


def test_cli_never_guesses_past_an_unreadable_config(tmp_path, monkeypatch, capsys):
    kf = _saved(tmp_path)
    (tmp_path / "kesa.toml").write_text("this is = = not toml", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert _cli(monkeypatch, []) == 2
    assert "nothing removed" in capsys.readouterr().err
    assert kf.exists()
