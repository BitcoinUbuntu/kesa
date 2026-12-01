"""One rule for where the encrypted key file is, for every command and the app:
KESA_KEY_FILE, else ``key_file`` in kesa.toml, else kesa.key.enc beside it.

Before, the app (serve / desktop), ``kesa key rotate`` and ``kesa resolve``
looked only beside kesa.toml, while a send, ``kesa key set`` and ``kesa key
remove`` followed the setting: with a ``key_file`` setting, Settings' Change the
password and Remove this wallet acted on a different file from the one a send
unlocks. Offline.
"""
from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from kesa import cli
from kesa.config import ConfigError, configured_key_file, load_config, settings_key_file
from kesa.keystore import read_credential, write_credential
from kesa.serve import HOST, app_key_file, build_server

_KEY = "blink_test_key_do_not_log_1234567890"
_PW = "the-password-1234"
_NEW = "the-new-password-5678"


@pytest.fixture(autouse=True)
def _no_key_file_in_env(monkeypatch):
    monkeypatch.delenv("KESA_KEY_FILE", raising=False)


def _toml(folder: Path, key_file=None) -> Path:
    cfg = folder / "kesa.toml"
    line = f"key_file = {json.dumps(str(key_file))}\n" if key_file is not None else ""
    cfg.write_text(f'[kesa]\nwallet_id = "w1"\n{line}', encoding="utf-8")
    return cfg


def _key(path: Path, pw: str = _PW) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_credential(path, "blink", _KEY, pw)
    return path


# -- the rule ------------------------------------------------------------------
def test_a_relative_setting_is_read_from_the_config_folder(tmp_path, monkeypatch):
    conf = tmp_path / "conf"
    conf.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)              # the app's folder could be anywhere
    cfg = _toml(conf, "keys/kesa.key.enc")
    assert settings_key_file(cfg) == conf.resolve() / "keys" / "kesa.key.enc"


def test_an_absolute_setting_stays_as_it_is(tmp_path):
    target = tmp_path / "other" / "k.enc"
    (tmp_path / "conf").mkdir()
    cfg = _toml(tmp_path / "conf", target)
    assert settings_key_file(cfg) == target


def test_without_a_config_path_a_relative_setting_is_read_from_here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert configured_key_file({"key_file": "k.enc"}) == tmp_path / "k.enc"


def test_the_variable_beats_the_setting_and_stays_relative_to_here(tmp_path, monkeypatch):
    cfg = _toml(tmp_path, tmp_path / "setting.enc")
    monkeypatch.setenv("KESA_KEY_FILE", "env.enc")
    assert settings_key_file(cfg) == Path("env.enc")


def test_no_setting_means_beside_the_config(tmp_path):
    cfg = _toml(tmp_path)
    assert settings_key_file(cfg) == tmp_path.resolve() / "kesa.key.enc"


def test_an_unreadable_config_is_never_guessed_past(tmp_path):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text("this is = = not toml", encoding="utf-8")
    with pytest.raises(ConfigError):
        settings_key_file(cfg)


def test_a_send_unlocks_the_relative_setting_beside_the_config(tmp_path, monkeypatch):
    conf = tmp_path / "conf"
    kf = _key(conf / "keys" / "kesa.key.enc")
    cfg = _toml(conf, "keys/kesa.key.enc")
    monkeypatch.chdir(tmp_path)               # not the config's folder
    assert Path(load_config(str(cfg)).encrypted_key_path) == kf.resolve()


# -- the app -------------------------------------------------------------------
def test_app_key_file_falls_back_when_the_config_cant_be_read(tmp_path, monkeypatch):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text("this is = = not toml", encoding="utf-8")
    last = tmp_path / "last.enc"
    assert app_key_file(cfg, fallback=last) == last
    assert app_key_file(cfg) == tmp_path.resolve() / "kesa.key.enc"
    monkeypatch.setenv("KESA_KEY_FILE", str(tmp_path / "env.enc"))
    assert app_key_file(cfg) == tmp_path / "env.enc"     # the variable still wins


class _App:
    """The app over HTTP, with key_file left to the rule (as the desktop app does)."""

    def __init__(self, cfg: Path, key_file=None):
        self.httpd = build_server(None, port=0, config_path=cfg, key_file=key_file)
        self.base = f"http://{HOST}:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def get(self, path: str) -> str:
        with urllib.request.urlopen(self.base + path, timeout=60) as r:
            return r.read().decode("utf-8")

    def post(self, path: str, payload: dict) -> dict:
        page = self.get("/")
        token = re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)
        req = urllib.request.Request(
            self.base + path, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Kesa-Token": token},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            with e:
                return json.loads(e.read().decode("utf-8"))


def test_settings_changes_the_password_of_the_file_a_send_unlocks(tmp_path):
    beside = _key(tmp_path / "kesa.key.enc")          # an old key, not the one in use
    used = _key(tmp_path / "keys" / "used.enc")
    cfg = _toml(tmp_path, used)
    with _App(cfg) as app:
        assert str(used) in app.get("/settings")
        res = app.post("/api/change-password",
                       {"current_password": _PW, "password": _NEW, "password2": _NEW})
        assert res["ok"] is True, res
    assert read_credential(used, _NEW).secret == _KEY
    assert read_credential(beside, _PW).secret == _KEY    # untouched


def test_settings_removes_the_file_a_send_unlocks(tmp_path):
    beside = _key(tmp_path / "kesa.key.enc")
    used = _key(tmp_path / "keys" / "used.enc")
    cfg = _toml(tmp_path, used)
    with _App(cfg) as app:
        assert app.post("/api/remove-wallet", {"current_password": _PW})["ok"] is True
        assert "<b>Not connected</b>" in app.get("/settings")
    assert not used.exists() and beside.exists()


def test_the_app_follows_the_variable(tmp_path, monkeypatch):
    used = _key(tmp_path / "env.enc")
    cfg = _toml(tmp_path)
    monkeypatch.setenv("KESA_KEY_FILE", str(used))
    with _App(cfg) as app:
        page = app.get("/settings")
        assert str(used) in page and "<b>Connected</b>" in page


def test_the_app_follows_a_setting_changed_while_it_is_open(tmp_path):
    """`kesa key set --key-file` while the app is open: the next request uses
    the new file, so the two never act on different files."""
    first = _key(tmp_path / "kesa.key.enc")
    cfg = _toml(tmp_path)
    with _App(cfg) as app:
        assert str(first) in app.get("/settings")
        moved = _key(tmp_path / "moved" / "k.enc")
        _toml(tmp_path, moved)
        assert str(moved) in app.get("/settings")
        assert app.post("/api/remove-wallet", {"current_password": _PW})["ok"] is True
    assert not moved.exists() and first.exists()


_PW_CHANGE = {"current_password": _PW, "password": _NEW, "password2": _NEW}


def test_while_the_config_cant_be_read_pages_show_the_last_file_and_changes_refuse(tmp_path):
    used = _key(tmp_path / "keys" / "used.enc")
    beside = _key(tmp_path / "kesa.key.enc")
    cfg = _toml(tmp_path, used)
    with _App(cfg) as app:
        assert str(used) in app.get("/settings")
        cfg.write_text("this is = = not toml", encoding="utf-8")
        assert str(used) in app.get("/settings")         # shown: the last one found
        for path, payload in (("/api/remove-wallet", {"current_password": _PW}),
                              ("/api/change-password", _PW_CHANGE)):
            res = app.post(path, payload)
            assert res["ok"] is False and "Nothing changed" in res["error"], res
    assert read_credential(used, _PW).secret == _KEY
    assert read_credential(beside, _PW).secret == _KEY


def test_an_app_started_on_an_unreadable_config_never_guesses(tmp_path):
    """No file found yet: the one beside kesa.toml is only a guess (the broken
    file may say key_file elsewhere), so nothing is changed on it."""
    beside = _key(tmp_path / "kesa.key.enc")
    cfg = tmp_path / "kesa.toml"
    cfg.write_text("this is = = not toml", encoding="utf-8")
    with _App(cfg) as app:
        res = app.post("/api/remove-wallet", {"current_password": _PW})
        assert res["ok"] is False and "Fix or delete the file" in res["error"]
        res = app.post("/api/setup", {"backend": "blink", "api_key": _KEY,
                                      "wallet_id": "w2", "password": _NEW,
                                      "password2": _NEW, "current_password": _PW})
        assert res["ok"] is False and "Fix or delete the file" in res["error"], res
    assert read_credential(beside, _PW).secret == _KEY


@pytest.mark.parametrize("setting", [r"\\srv\share\k.enc", "//srv/share/k.enc",
                                     r"\\?\C:\k.enc", r"\/srv/k.enc"])
def test_a_key_file_on_another_computer_is_refused(tmp_path, setting):
    cfg = _toml(tmp_path, setting)
    with pytest.raises(ConfigError, match="another computer"):
        settings_key_file(cfg)
    with pytest.raises(ConfigError, match="another computer"):
        load_config(str(cfg))                           # a send


def test_a_key_file_with_a_nul_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="can't have"):
        configured_key_file({"key_file": "a\x00b"}, str(tmp_path / "kesa.toml"))


def test_a_relative_setting_is_shown_without_dots(tmp_path):
    cfg = _toml(tmp_path, "keys/../other/k.enc")
    assert settings_key_file(cfg) == tmp_path.resolve() / "other" / "k.enc"


def test_the_app_never_touches_a_key_file_on_another_computer(tmp_path, monkeypatch):
    """Pages never look there (they show the file beside kesa.toml, for display
    only), and a remove is refused: nothing written to or deleted from another
    machine."""
    beside = _key(tmp_path / "kesa.key.enc")
    cfg = _toml(tmp_path, "//srv/share/k.enc")
    looked = []
    real_exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self, *a, **k: (
        looked.append(str(self)) if "srv" in str(self) else None) or real_exists(self, *a, **k))
    with _App(cfg) as app:
        app.get("/settings")
        res = app.post("/api/remove-wallet", {"current_password": _PW})
        assert res["ok"] is False and "another computer" in res["error"]
    assert looked == []
    assert beside.exists()


def test_key_set_refuses_a_key_file_on_another_computer(tmp_path, monkeypatch, capsys):
    _toml(tmp_path, "//srv/share/k.enc")
    monkeypatch.chdir(tmp_path)
    _pw(monkeypatch, _PW, _PW)
    assert cli.main(["key", "set"]) == 2
    err = capsys.readouterr().err
    assert "another computer" in err and "nothing written" in err


def test_a_given_key_file_is_kept_over_the_setting(tmp_path):
    given = _key(tmp_path / "given.enc")
    setting = _key(tmp_path / "setting.enc")
    cfg = _toml(tmp_path, setting)
    with _App(cfg, key_file=given) as app:
        assert app.post("/api/remove-wallet", {"current_password": _PW})["ok"] is True
    assert not given.exists() and setting.exists()


def test_the_desktop_app_leaves_the_key_file_to_the_rule(tmp_path, monkeypatch):
    """run_app hands build_server key_file=None unless --key-file is given."""
    from kesa import desktop
    seen = {}

    def fake_build(results, port, config_path, key_file, run_manager=None):
        seen["key_file"] = key_file
        raise desktop.PortInUse("stop here")
    monkeypatch.setattr(desktop, "build_server", fake_build)

    class _Webview:
        errors = None
    assert desktop.run_app(tmp_path / "kesa.toml", None, 0, webview_module=_Webview,
                           notify=lambda _m: None) == 2
    assert seen == {"key_file": None}


# -- the CLI -------------------------------------------------------------------
def _pw(monkeypatch, *answers):
    it = iter(answers)
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: next(it))


def test_rotate_changes_the_file_a_send_unlocks(tmp_path, monkeypatch, capsys):
    beside = _key(tmp_path / "kesa.key.enc")
    used = _key(tmp_path / "keys" / "used.enc")
    _toml(tmp_path, used)
    monkeypatch.chdir(tmp_path)
    _pw(monkeypatch, _PW, _NEW, _NEW)
    assert cli.main(["key", "rotate"]) == 0
    assert f"Key re-encrypted at: {used}" in capsys.readouterr().out
    assert read_credential(used, _NEW).secret == _KEY
    assert read_credential(beside, _PW).secret == _KEY


def test_rotate_follows_the_variable(tmp_path, monkeypatch):
    used = _key(tmp_path / "env.enc")
    _toml(tmp_path)
    monkeypatch.setenv("KESA_KEY_FILE", str(used))
    monkeypatch.chdir(tmp_path)
    _pw(monkeypatch, _PW, _NEW, _NEW)
    assert cli.main(["key", "rotate"]) == 0
    assert read_credential(used, _NEW).secret == _KEY


def test_rotate_never_guesses_past_an_unreadable_config(tmp_path, monkeypatch, capsys):
    beside = _key(tmp_path / "kesa.key.enc")
    (tmp_path / "kesa.toml").write_text("this is = = not toml", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    _pw(monkeypatch, _PW, _NEW, _NEW)
    assert cli.main(["key", "rotate"]) == 2
    assert "nothing changed" in capsys.readouterr().err
    assert read_credential(beside, _PW).secret == _KEY


def test_resolve_unlocks_the_file_a_send_unlocks(tmp_path, monkeypatch):
    """`kesa resolve ... not-sent` asks for the password of the key in use."""
    used = _key(tmp_path / "keys" / "used.enc")
    _toml(tmp_path, used)
    monkeypatch.chdir(tmp_path)
    args = cli.build_parser().parse_args(["resolve", "results.csv", "1", "not-sent"])
    unlocked = []
    monkeypatch.setattr(cli, "_unlock_key_file",
                        lambda p: unlocked.append(p) or (_ for _ in ()).throw(
                            cli.KeystoreError("stop")))
    monkeypatch.setattr(cli, "_find_row", lambda *_a: _HeldRow())
    assert cli.cmd_resolve(args) == 2
    assert unlocked == [used]


class _HeldRow:
    index = 1
    row_id = ""
    amount_sats = 1
    address = "a@b.c"
    status = "unknown"
    error = ""
    tx_id = ""


def test_key_remove_with_key_file_names_the_key_kesa_uses(tmp_path, monkeypatch, capsys):
    used = _key(tmp_path / "keys" / "used.enc")
    old = _key(tmp_path / "old.enc")
    _toml(tmp_path, used)
    monkeypatch.chdir(tmp_path)
    _pw(monkeypatch, _PW)
    assert cli.main(["key", "remove", "--key-file", str(old)]) == 0
    out = capsys.readouterr().out
    assert f"another saved key is still at {used}, and Kesa uses that one" in out
    assert not old.exists() and used.exists()


def test_a_send_never_unlocks_a_guess(tmp_path):
    """A refused key_file: the send stops before any key is unlocked, though
    a key sits beside kesa.toml (the page's fallback, for display only)."""
    _key(tmp_path / "kesa.key.enc")
    cfg = _toml(tmp_path, "//srv/share/k.enc")
    with _App(cfg) as app:
        page = app.get("/")
        token = re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)
        for route in ("/send", "/resolve", "/check"):
            req = urllib.request.Request(
                app.base + route, data=f"csrf_token={token}".encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded",
                         "X-Kesa-Token": token}, method="POST")
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(req, timeout=60)
            with err.value as e:
                assert e.code == 400
                assert "another computer" in e.read().decode("utf-8"), route
