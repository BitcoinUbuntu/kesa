"""NWC in the rest of Kesa: the key file, the settings file, the app's
Settings and send path, and `kesa key set --backend nwc`. Offline (the fake
relay and wallet from nwc_fakes)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kesa import backends, cli
from kesa import keystore
from kesa import serve as serve_mod
from kesa.backends.nwc import NwcBackend
from kesa.config import Config, ConfigError, dump_settings, load_config
from kesa.keystore import (Credential, KeystoreError, decrypt_credential, decrypt_key,
                           encrypt_credential, encrypt_key, read_credential,
                           rotate_keyfile, write_credential)

from nwc_fakes import world

PASSWORD = "correct horse battery"


@pytest.fixture
def nwc_world(monkeypatch):
    """A fake wallet + relay; every NWC backend the app builds talks to them."""
    clock, wallet, relay = world()
    real_build = backends.build_backend

    def build(config):
        if (config.backend or "blink") == "nwc":
            return NwcBackend(config, relay_factory=relay.factory, clock=clock)
        return real_build(config)
    monkeypatch.setattr(backends, "build_backend", build)
    monkeypatch.setattr(cli, "build_backend", build)
    return clock, wallet, relay


# --------------------------------------------------------------------------- #
# The key file                                                                #
# --------------------------------------------------------------------------- #
def test_nwc_credential_round_trip_and_never_a_blink_key(nwc_world):
    _, wallet, _ = nwc_world
    blob = encrypt_credential("nwc", wallet.uri(), PASSWORD)
    env = json.loads(blob)
    assert env["version"] == 3 and wallet.client_secret.hex() not in blob.decode()
    assert decrypt_credential(blob, PASSWORD) == Credential("nwc", wallet.uri())
    with pytest.raises(KeystoreError, match="not a Blink key"):
        decrypt_key(blob, PASSWORD)                # never handed to Blink as a key


def test_blink_keys_keep_the_old_format_both_ways():
    new = encrypt_credential("blink", "blink_abc", PASSWORD)
    assert json.loads(new)["version"] == 2         # an older Kesa still opens it
    assert decrypt_key(new, PASSWORD) == "blink_abc"
    old = encrypt_key("blink_old", PASSWORD)       # a file from before NWC
    assert decrypt_credential(old, PASSWORD) == Credential("blink", "blink_old")


def test_rotating_an_nwc_file_keeps_it_nwc(tmp_path, nwc_world):
    _, wallet, _ = nwc_world
    kf = tmp_path / "kesa.key.enc"
    write_credential(kf, "nwc", wallet.uri(), PASSWORD)
    rotate_keyfile(kf, PASSWORD, "another long password")
    assert read_credential(kf, "another long password") == Credential("nwc", wallet.uri())


@pytest.mark.parametrize("payload", [b'{"backend": "lnd", "secret": "x"}', b'{"secret": "x"}',
                                     b'{"backend": "nwc", "secret": ""}', b"[1]", b"not json"])
def test_a_version_3_file_with_odd_contents_is_refused(payload):
    blob = keystore._seal(payload, PASSWORD, 3)
    with pytest.raises(KeystoreError, match="recognise"):
        decrypt_credential(blob, PASSWORD)


def test_unknown_wallet_types_are_never_written():
    with pytest.raises(KeystoreError):
        encrypt_credential("lnd", "x", PASSWORD)


# --------------------------------------------------------------------------- #
# The settings file and the environment                                       #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("text", [
    'nwc_uri = "{uri}"', '[kesa]\nconnection = "{uri}"', '[other]\nx = ["{uri}"]',
])
def test_a_connection_string_in_kesa_toml_is_refused(tmp_path, nwc_world, text):
    _, wallet, _ = nwc_world
    cfg = tmp_path / "kesa.toml"
    cfg.write_text(text.format(uri=wallet.uri()), encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_config(str(cfg))
    assert "NWC connection string" in str(exc.value)
    assert wallet.client_secret.hex() not in str(exc.value)


def test_the_backend_comes_from_kesa_toml(tmp_path):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text('[kesa]\nbackend = "nwc"\n', encoding="utf-8")
    assert load_config(str(cfg)).backend == "nwc"
    cfg.write_text('[kesa]\nbackend = "lnd"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(str(cfg))


def test_dump_settings_never_writes_a_connection_string(nwc_world):
    _, wallet, _ = nwc_world
    text = dump_settings({"backend": "nwc", "note": wallet.uri()})
    assert "walletconnect" not in text and 'backend = "nwc"' in text


def test_a_connection_string_in_the_environment_blocks_an_nwc_send(monkeypatch, nwc_world):
    _, wallet, _ = nwc_world
    monkeypatch.setenv("MY_NWC", wallet.uri())
    cfg = Config(backend="nwc", nwc_uri=wallet.uri())
    with pytest.raises(ConfigError) as exc:
        cfg.require_credentials()
    assert "MY_NWC" in str(exc.value) and wallet.client_secret.hex() not in str(exc.value)


@pytest.mark.parametrize("settings,stored", [("blink", "nwc"), ("nwc", "blink")])
def test_a_key_file_for_another_wallet_is_never_used(settings, stored):
    cfg = Config(backend=settings)
    with pytest.raises(ConfigError, match="Connect your wallet again"):
        cfg.use_credential(Credential(stored, "secret-not-real"))
    assert cfg.api_key is None and cfg.nwc_uri is None


# --------------------------------------------------------------------------- #
# The app: Settings, the send path                                            #
# --------------------------------------------------------------------------- #
def _connect(tmp_path, wallet, **extra):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    payload = {"backend": "nwc", "nwc_uri": wallet.uri(), "password": PASSWORD, **extra}
    _, res = serve_mod.handle_connect(payload, cfg, kf)
    return cfg, kf, res


def test_connect_checks_then_saves_only_in_the_key_file(tmp_path, nwc_world):
    _, wallet, relay = nwc_world
    cfg, kf, res = _connect(tmp_path, wallet)
    assert res == {"ok": True, "balance": 1_000_000, "warnings": []}
    assert read_credential(kf, PASSWORD) == Credential("nwc", wallet.uri())
    text = cfg.read_text(encoding="utf-8")
    assert 'backend = "nwc"' in text and 'nwc_relay = "relay.test"' in text
    assert "walletconnect" not in text and "wallet_id" not in text
    assert wallet.client_secret.hex() not in json.dumps(res)
    assert relay.publishes_of("pay_invoice") == 0  # nothing sent


def test_connect_reports_the_budget_and_missing_lookup(tmp_path):
    clock, wallet, relay = world(methods=("pay_invoice", "get_balance", "get_info",
                                          "get_budget"), budget_total_msat=5_000_000)

    def build(config):
        return NwcBackend(config, relay_factory=relay.factory, clock=clock)
    orig = backends.build_backend
    backends.build_backend = build
    try:
        _, _, res = _connect(tmp_path, wallet)
    finally:
        backends.build_backend = orig
    assert res["ok"] and res["budget"] == 5_000 and res["balance"] == 5_000
    assert any("look payments up" in w for w in res["warnings"])


@pytest.mark.parametrize("uri", ["", "nostr+walletconnect://nope", "https://x"])
def test_connect_refuses_a_bad_string_and_writes_nothing(tmp_path, nwc_world, uri):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    _, res = serve_mod.handle_connect({"backend": "nwc", "nwc_uri": uri,
                                       "password": PASSWORD}, cfg, kf)
    assert not res["ok"] and not kf.exists() and not cfg.exists()


def test_connect_writes_nothing_when_the_wallet_cant_pay(tmp_path, nwc_world):
    _, wallet, _ = nwc_world
    wallet.methods = ["get_balance", "get_info"]
    cfg, kf, res = _connect(tmp_path, wallet)
    assert not res["ok"] and "pay invoices" in res["error"] and not kf.exists()


def test_connect_refuses_while_the_environment_holds_a_string(tmp_path, nwc_world, monkeypatch):
    _, wallet, _ = nwc_world
    monkeypatch.setenv("NWC_URL", wallet.uri())
    cfg, kf, res = _connect(tmp_path, wallet)
    assert not res["ok"] and "NWC_URL" in res["error"] and not kf.exists()


def test_the_send_path_builds_nwc_from_the_key_file(tmp_path, nwc_world):
    _, wallet, _ = nwc_world
    cfg, kf, _ = _connect(tmp_path, wallet)
    be = serve_mod.build_send_backend(PASSWORD, cfg, kf)
    try:
        assert isinstance(be, NwcBackend) and be.conn.wallet_pubkey == wallet.pubkey
        assert be.balance() == 1_000_000
    finally:
        be.close()


def test_the_send_path_keeps_the_nwc_environment_refusal(tmp_path, nwc_world, monkeypatch):
    # The app's wallet-ID check (17 Dec 2026) must not turn this into "connect
    # your wallet again", which would not help.
    _, wallet, _ = nwc_world
    cfg, kf, _ = _connect(tmp_path, wallet)
    monkeypatch.setenv("NWC_URL", wallet.uri())
    with pytest.raises(serve_mod.SendError) as err:
        serve_mod.build_send_backend(PASSWORD, cfg, kf)
    assert "NWC_URL" in str(err.value) and "wallet ID" not in str(err.value)


def test_the_send_path_refuses_a_mismatched_key_file(tmp_path, nwc_world):
    _, wallet, _ = nwc_world
    cfg, kf, _ = _connect(tmp_path, wallet)
    cfg.write_text('[kesa]\nbackend = "blink"\nwallet_id = "w1"\n', encoding="utf-8")
    with pytest.raises(serve_mod.SendError, match="different wallet"):
        serve_mod.build_send_backend(PASSWORD, cfg, kf)


def test_switching_back_to_blink_clears_the_nwc_settings(tmp_path, nwc_world, monkeypatch):
    _, wallet, _ = nwc_world
    cfg, kf, _ = _connect(tmp_path, wallet)
    _, res = serve_mod.handle_setup({"backend": "blink", "api_key": "blink_x",
                                     "wallet_id": "w1", "password": PASSWORD}, cfg, kf)
    assert res["ok"]
    text = cfg.read_text(encoding="utf-8")
    assert "nwc_relay" not in text and 'backend = "blink"' in text
    assert read_credential(kf, PASSWORD) == Credential("blink", "blink_x")


def test_pages_name_the_nwc_wallet(tmp_path, nwc_world):
    _, wallet, _ = nwc_world
    cfg, kf, _ = _connect(tmp_path, wallet)
    prefs = serve_mod.load_prefs(cfg)
    assert prefs["wallet"] == "your wallet"
    home = serve_mod.render_home_page(cfg, kf, None, prefs)
    assert "NWC wallet via <code>relay.test</code>" in home
    settings = serve_mod.render_settings_page(cfg, kf, prefs)
    assert '<div id="nwc-fields">' in settings and '<div id="blink-fields" hidden>' in settings
    assert "relay.test" in settings and "walletconnect" not in settings.replace(
        'placeholder="nostr+walletconnect://..."', "")
    assert serve_mod._held_actions("r1", 2, check=True, wallet=prefs["wallet"]).count(
        "Check with your wallet") == 1


# --------------------------------------------------------------------------- #
# kesa key set --backend nwc                                                  #
# --------------------------------------------------------------------------- #
def _key_set_nwc(monkeypatch, uri, passwords=(PASSWORD, PASSWORD)):
    answers = iter([uri, *passwords])
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: next(answers))
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    return cli.main(["key", "set", "--backend", "nwc"])


def test_key_set_nwc(tmp_path, monkeypatch, capsys, nwc_world):
    _, wallet, relay = nwc_world
    monkeypatch.chdir(tmp_path)
    assert _key_set_nwc(monkeypatch, wallet.uri()) == 0
    assert read_credential(tmp_path / "kesa.key.enc", PASSWORD) == Credential("nwc", wallet.uri())
    assert load_config().backend == "nwc"
    out = capsys.readouterr()
    assert "Balance: 1,000,000 sats" in out.out
    assert wallet.client_secret.hex() not in out.out + out.err
    assert relay.publishes_of("pay_invoice") == 0


def test_key_set_nwc_writes_nothing_when_the_check_fails(tmp_path, monkeypatch, capsys, nwc_world):
    _, wallet, relay = nwc_world
    monkeypatch.chdir(tmp_path)
    relay.down = True
    assert _key_set_nwc(monkeypatch, wallet.uri()) == 2
    assert not (tmp_path / "kesa.key.enc").exists() and not (tmp_path / "kesa.toml").exists()
    assert wallet.client_secret.hex() not in capsys.readouterr().err


def test_key_set_nwc_waits_for_no_one_holding_the_key_file(tmp_path, monkeypatch, capsys,
                                                           nwc_world):
    """Settings in the app holds the key file's lock for its read-then-write:
    `kesa key set` refuses meanwhile, and writes nothing."""
    from kesa.runlock import results_lock
    _, wallet, _ = nwc_world
    monkeypatch.chdir(tmp_path)
    with results_lock(tmp_path / "kesa.key.enc"):
        assert _key_set_nwc(monkeypatch, wallet.uri()) == 2
    assert "another copy" in capsys.readouterr().err
    assert not (tmp_path / "kesa.key.enc").exists() and not (tmp_path / "kesa.toml").exists()
    assert not (tmp_path / "kesa.toml.tmp").exists()


def test_key_set_nwc_short_password(tmp_path, monkeypatch, nwc_world):
    _, wallet, _ = nwc_world
    monkeypatch.chdir(tmp_path)
    assert _key_set_nwc(monkeypatch, wallet.uri(), ("short", "short")) == 2
    assert not (tmp_path / "kesa.key.enc").exists()


def test_kesa_pay_refuses_a_key_file_for_another_wallet(tmp_path, monkeypatch, capsys, nwc_world):
    _, wallet, _ = nwc_world
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kesa.toml").write_text('[kesa]\nwallet_id = "w1"\n', encoding="utf-8")
    write_credential(tmp_path / "kesa.key.enc", "nwc", wallet.uri(), PASSWORD)
    (tmp_path / "pay.csv").write_text("address,amount_sats\nbob@example.com,100\n",
                                      encoding="utf-8")
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: PASSWORD)
    built = []
    monkeypatch.setattr(cli, "build_backend", lambda c: built.append(c))
    assert cli.main(["pay", "pay.csv", "--confirm", "--no-resolve"]) == 2
    assert not built and "for nwc" in capsys.readouterr().err
