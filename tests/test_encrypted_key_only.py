"""The API key only ever comes from the encrypted key file.

Never from kesa.toml (a key there is refused, so it is pointed out instead of
used) and never from the environment. `kesa key set` connects a wallet the way
the app's Settings does: the key encrypted, the wallet ID saved, checked with
Blink first. And no route can send a request to any host but Blink's.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import FakeBackend
from kesa import backends, cli
from kesa import serve as serve_mod
from kesa.config import Config, ConfigError, load_config
from kesa.keystore import read_keyfile

PASSWORD = "correct horse battery"
KEY = "blink_test_key_not_real"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("BLINK_API_KEY", "BLINK_WALLET_ID", "BLINK_API_URL", "KESA_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)


def _payout(folder):
    p = folder / "p.csv"
    p.write_text("address,amount_sats,id\na@blink.sv,21,r1\n", encoding="utf-8")
    return p


# --------------------------------------------------------------------------- #
# A key in kesa.toml is refused; the environment is never read for one.        #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("text", [
    'api_key = "blink_abc"\nwallet_id = "w"\n',
    '[blink]\napi_key = "blink_abc"\nwallet_id = "w"\n',
])
def test_a_key_in_kesa_toml_is_refused(tmp_path, monkeypatch, text):
    (tmp_path / "kesa.toml").write_text(text, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError, match="plain text"):
        load_config()


def test_kesa_pay_refuses_a_key_in_kesa_toml_before_anything(tmp_path, monkeypatch, capsys):
    (tmp_path / "kesa.toml").write_text('api_key = "blink_abc"\nwallet_id = "w"\n',
                                        encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "build_backend", lambda c: pytest.fail("no backend"))
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: pytest.fail("no prompt"))
    for extra in ([], ["--confirm"]):
        assert cli.main(["pay", str(_payout(tmp_path)), "--no-resolve", *extra]) == 2
        err = capsys.readouterr().err
        assert "plain text" in err and "kesa key set" in err
        assert "blink_abc" not in err                    # the key is never echoed


def test_an_empty_api_key_line_is_not_a_key(tmp_path, monkeypatch):
    (tmp_path / "kesa.toml").write_text('api_key = ""\nwallet_id = "w"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert load_config().api_key is None


def test_a_key_in_the_environment_is_not_a_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BLINK_API_KEY", "blink_from_env")
    monkeypatch.setenv("BLINK_WALLET_ID", "w")
    monkeypatch.chdir(tmp_path)
    assert load_config().api_key is None
    monkeypatch.setattr(cli, "build_backend", lambda c: pytest.fail("no backend"))
    assert cli.main(["pay", str(_payout(tmp_path)), "--confirm", "--no-resolve"]) == 2
    assert "No API key saved" in capsys.readouterr().err


def test_a_send_unlocks_the_key_file_and_nothing_else(tmp_path, monkeypatch):
    from kesa.keystore import write_keyfile
    write_keyfile(tmp_path / "kesa.key.enc", KEY, PASSWORD)
    (tmp_path / "kesa.toml").write_text('wallet_id = "w1"\n', encoding="utf-8")
    monkeypatch.setenv("BLINK_API_KEY", "blink_from_env")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: PASSWORD)
    seen = []

    def build(config):
        seen.append(config.api_key)
        return FakeBackend()
    monkeypatch.setattr(cli, "build_backend", build)
    assert cli.main(["pay", str(_payout(tmp_path)), "--confirm", "--no-resolve",
                     "--fee-buffer", "0"]) == 0
    assert seen == [KEY]


def test_a_dry_run_never_asks_for_the_password(tmp_path, monkeypatch, capsys):
    (tmp_path / "kesa.key.enc").write_text("stand-in", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: pytest.fail("no prompt"))
    monkeypatch.setattr(cli, "build_backend", lambda c: FakeBackend())
    assert cli.main(["pay", str(_payout(tmp_path)), "--no-resolve"]) == 0
    assert "key unlocks on --confirm" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# Only Blink's host, on every route.                                           #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("url", ["https://evil.example/graphql", "http://api.blink.sv/graphql",
                                 "https://api.blink.sv.evil.example/graphql", ""])
def test_build_backend_refuses_any_other_host(url):
    with pytest.raises(ConfigError, match="api.blink.sv"):
        backends.build_backend(Config(api_key="k", wallet_id="w", api_url=url))


def test_build_backend_takes_blink(monkeypatch):
    be = backends.build_backend(Config(api_key="k", wallet_id="w"))
    try:
        assert be.config.api_url == "https://api.blink.sv/graphql"
    finally:
        be.close()


def test_kesa_pay_refuses_another_host_before_the_password(tmp_path, monkeypatch, capsys):
    (tmp_path / "kesa.toml").write_text('wallet_id = "w"\napi_url = "https://evil.example/g"\n',
                                        encoding="utf-8")
    (tmp_path / "kesa.key.enc").write_text("stand-in", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: pytest.fail("no prompt"))
    assert cli.main(["pay", str(_payout(tmp_path)), "--confirm", "--no-resolve"]) == 2
    assert "api.blink.sv" in capsys.readouterr().err


def test_the_environment_cannot_point_elsewhere_either(tmp_path, monkeypatch):
    monkeypatch.setenv("BLINK_API_URL", "https://evil.example/g")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError, match="BLINK_API_URL"):
        load_config()


# --------------------------------------------------------------------------- #
# kesa key set: the key encrypted, the wallet ID saved, Blink asked first.      #
# --------------------------------------------------------------------------- #
def _key_set(monkeypatch, *, wallet="w1", balance=5000, key=KEY, argv=()):
    secrets = iter([key, PASSWORD, PASSWORD])
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: next(secrets))
    monkeypatch.setattr("builtins.input", lambda prompt="": wallet)
    built = []

    def build(config):
        built.append(config)
        return FakeBackend(balance_sats=balance)
    monkeypatch.setattr(cli, "build_backend", build)
    return cli.main(["key", "set", *argv]), built


def test_key_set_saves_the_wallet_id_and_the_encrypted_key(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    rc, built = _key_set(monkeypatch)
    assert rc == 0
    assert [(c.api_key, c.wallet_id) for c in built] == [(KEY, "w1")]   # checked first
    assert read_keyfile(tmp_path / "kesa.key.enc", PASSWORD) == KEY
    text = (tmp_path / "kesa.toml").read_text(encoding="utf-8")
    assert 'wallet_id = "w1"' in text and KEY not in text and "api_key" not in text
    assert load_config().wallet_id == "w1"
    out = capsys.readouterr().out
    assert "Connected" in out and KEY not in out


def test_key_set_writes_nothing_when_blink_says_no(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    rc, built = _key_set(monkeypatch, balance=None)
    assert rc == 2 and built
    assert not (tmp_path / "kesa.key.enc").exists()
    assert not (tmp_path / "kesa.toml").exists()
    captured = capsys.readouterr()
    assert "nothing written" in captured.err and KEY not in captured.err + captured.out


def test_key_set_needs_a_wallet_id(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rc, built = _key_set(monkeypatch, wallet="")
    assert rc == 2 and not built and not (tmp_path / "kesa.key.enc").exists()


def test_key_set_keeps_the_saved_wallet_id_on_enter(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kesa.toml").write_text('wallet_id = "w-saved"\nfee_percent = 2\n',
                                        encoding="utf-8")
    rc, built = _key_set(monkeypatch, wallet="")
    assert rc == 0 and built[0].wallet_id == "w-saved"
    cfg = load_config()
    assert cfg.wallet_id == "w-saved" and str(cfg.fee_percent) == "2"      # others kept


def test_key_set_removes_a_plain_text_key_from_kesa_toml(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kesa.toml").write_text('[blink]\napi_key = "blink_old_plain"\n'
                                        'wallet_id = "w1"\n', encoding="utf-8")
    rc, _ = _key_set(monkeypatch, wallet="")
    assert rc == 0
    text = (tmp_path / "kesa.toml").read_text(encoding="utf-8")
    assert "blink_old_plain" not in text and "api_key" not in text
    assert "Removed the plain-text API key" in capsys.readouterr().out
    assert load_config().wallet_id == "w1"                 # and it loads again


def test_key_set_with_its_own_key_file_tells_kesa_pay_where(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    elsewhere = tmp_path / "keys" / "my.enc"
    elsewhere.parent.mkdir()
    rc, _ = _key_set(monkeypatch, argv=["--key-file", str(elsewhere)])
    assert rc == 0 and read_keyfile(elsewhere, PASSWORD) == KEY
    assert load_config().encrypted_key_path == str(elsewhere.resolve())


def test_key_set_refuses_another_host_before_any_prompt(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kesa.toml").write_text('api_url = "https://evil.example/g"\n',
                                        encoding="utf-8")
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: pytest.fail("no prompt"))
    assert cli.main(["key", "set"]) == 2


# --------------------------------------------------------------------------- #
# The app: never uses a key in its config, says it's there, a save removes it.  #
# --------------------------------------------------------------------------- #
def test_settings_warns_about_a_plain_text_key_and_a_save_removes_it(tmp_path):
    cfg = tmp_path / "kesa.toml"
    kf = tmp_path / "kesa.key.enc"
    cfg.write_text('api_key = "blink_plain"\nwallet_id = "w1"\n', encoding="utf-8")
    page = serve_mod.render_settings_page(cfg, kf, serve_mod.load_prefs(cfg))
    assert "API key in plain text" in page and "blink_plain" not in page
    ok, _ = serve_mod.handle_save_preferences(
        {"fee_per_payment": ["10"], "fee_percent": ["1"], "memo_template": [""]}, cfg)
    assert ok
    text = cfg.read_text(encoding="utf-8")
    assert "blink_plain" not in text and 'wallet_id = "w1"' in text
    page = serve_mod.render_settings_page(cfg, kf, serve_mod.load_prefs(cfg))
    assert "API key in plain text" not in page


def test_key_set_replaces_the_key_file_a_send_would_unlock(tmp_path, monkeypatch):
    # kesa.toml names its own key_file: a new key goes there, never beside it
    # (a send would go on unlocking the old key with the new wallet ID).
    from kesa.keystore import write_keyfile
    monkeypatch.chdir(tmp_path)
    old = tmp_path / "old.enc"
    write_keyfile(old, "blink_old", PASSWORD)
    (tmp_path / "kesa.toml").write_text(f'key_file = "{old.as_posix()}"\nwallet_id = "w0"\n',
                                        encoding="utf-8")
    answers = iter(["y", "w1"])                          # replace? / wallet ID
    secrets = iter([KEY, PASSWORD, PASSWORD])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: next(secrets))
    monkeypatch.setattr(cli, "build_backend", lambda c: FakeBackend())
    assert cli.main(["key", "set"]) == 0
    assert read_keyfile(old, PASSWORD) == KEY
    assert not (tmp_path / "kesa.key.enc").exists()
    cfg = load_config()
    assert Path(cfg.encrypted_key_path) == old and cfg.wallet_id == "w1"


def test_key_set_asks_before_replacing_any_saved_key(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kesa.key.enc").write_text("the saved key", encoding="utf-8")
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: pytest.fail("no prompt"))
    assert cli.main(["key", "set"]) == 2
    assert (tmp_path / "kesa.key.enc").read_text(encoding="utf-8") == "the saved key"


def test_key_set_never_rewrites_a_broken_settings_file(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    broken = "fee_percent = [oops\n"
    (tmp_path / "kesa.toml").write_text(broken, encoding="utf-8")
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: pytest.fail("no prompt"))
    assert cli.main(["key", "set"]) == 2
    assert (tmp_path / "kesa.toml").read_text(encoding="utf-8") == broken
    assert "nothing written" in capsys.readouterr().err


def test_key_set_writes_nothing_when_the_settings_cant_be_written(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    real = type(tmp_path).write_text

    def refuse(self, *a, **k):
        if self.name.endswith(".tmp"):
            raise PermissionError(13, "Access is denied")
        return real(self, *a, **k)
    monkeypatch.setattr(type(tmp_path), "write_text", refuse)
    rc, _ = _key_set(monkeypatch)
    assert rc == 2
    assert not (tmp_path / "kesa.key.enc").exists() and not (tmp_path / "kesa.toml").exists()


def test_key_set_checks_the_wallet_a_send_would_use(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BLINK_WALLET_ID", "w-env")
    rc, built = _key_set(monkeypatch, wallet="")         # Enter: keep the shown one
    assert rc == 0 and built[0].wallet_id == "w-env"


def test_a_nested_key_cant_hide_behind_an_empty_line(tmp_path, monkeypatch):
    (tmp_path / "kesa.toml").write_text('api_key = ""\n[blink]\napi_key = "blink_x"\n',
                                        encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError, match="plain text"):
        load_config()
    page = serve_mod.render_settings_page(tmp_path / "kesa.toml", tmp_path / "k.enc",
                                          serve_mod.load_prefs(tmp_path / "kesa.toml"))
    assert "API key in plain text" in page


@pytest.mark.parametrize("url", ["https://api.blink\t.sv/graphql", " https://api.blink.sv/graphql",
                                 "https://api.blink.sv/graphql\n", "https://api.blink.sv/gra phql"])
def test_whitespace_or_control_characters_fail_the_host_check(url):
    assert backends.api_url_ok(url) is False


def test_key_set_to_the_default_place_drops_an_old_key_file_line(tmp_path, monkeypatch):
    # kesa.toml points at old.enc; a new key written beside the config must be
    # the one a send unlocks, so the old line goes.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kesa.toml").write_text(
        f'key_file = "{(tmp_path / "old.enc").as_posix()}"\nwallet_id = "w0"\n',
        encoding="utf-8")
    rc, _ = _key_set(monkeypatch, argv=["--key-file", str(tmp_path / "kesa.key.enc")])
    assert rc == 0
    assert Path(load_config().encrypted_key_path) == tmp_path / "kesa.key.enc"
    assert "key_file" not in (tmp_path / "kesa.toml").read_text(encoding="utf-8")


def test_key_set_into_a_missing_folder_fails_cleanly(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    rc, _ = _key_set(monkeypatch, argv=["--key-file", str(tmp_path / "nope" / "k.enc")])
    assert rc == 2
    assert not (tmp_path / "kesa.toml").exists()
    assert not (tmp_path / "kesa.toml.tmp").exists()
    captured = capsys.readouterr()
    assert "could not be written" in captured.err and KEY not in captured.err + captured.out
