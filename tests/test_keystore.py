"""Offline tests for the password-protected key store.

Everything here uses a DUMMY key string. No network, no real funds, no live
Blink calls. We prove: round-trip recovers the exact key, a wrong password
fails closed (raises, returns nothing), the on-disk file leaks neither the
plaintext key nor the password, and the salt is random per encryption.
"""

from __future__ import annotations

import json

import pytest

import base64
import os

from cryptography.fernet import Fernet

from kesa import cli
from kesa.config import load_config
from kesa.keystore import (
    KeystoreError,
    _derive_scrypt,
    decrypt_key,
    encrypt_key,
    read_keyfile,
    rotate_keyfile,
    write_keyfile,
)

DUMMY_KEY = "blink_dummy_1234567890_NOT_A_REAL_KEY"
PASSWORD = "correct horse battery staple"


def test_round_trip_recovers_exact_key():
    blob = encrypt_key(DUMMY_KEY, PASSWORD)
    assert decrypt_key(blob, PASSWORD) == DUMMY_KEY


def test_wrong_password_raises_and_returns_nothing():
    blob = encrypt_key(DUMMY_KEY, PASSWORD)
    with pytest.raises(KeystoreError):
        decrypt_key(blob, "wrong password")


def test_file_contains_neither_plaintext_key_nor_password(tmp_path):
    path = tmp_path / "kesa.key.enc"
    write_keyfile(path, DUMMY_KEY, PASSWORD)
    raw = path.read_bytes()
    assert DUMMY_KEY.encode("utf-8") not in raw
    assert PASSWORD.encode("utf-8") not in raw
    # The envelope is JSON with only salt + ciphertext + KDF id/params; no
    # key/pw field. New files use argon2id (version 2).
    envelope = json.loads(raw.decode("utf-8"))
    assert envelope["version"] == 2
    assert envelope["kdf"] == "argon2id"
    assert set(envelope) == {"version", "kdf", "memory_cost", "iterations",
                             "lanes", "salt", "ciphertext"}
    assert DUMMY_KEY not in json.dumps(envelope)
    assert PASSWORD not in json.dumps(envelope)


def test_salt_is_random_per_encryption():
    a = json.loads(encrypt_key(DUMMY_KEY, PASSWORD).decode("utf-8"))
    b = json.loads(encrypt_key(DUMMY_KEY, PASSWORD).decode("utf-8"))
    assert a["salt"] != b["salt"]
    # Different salt -> different ciphertext for the same key + password.
    assert a["ciphertext"] != b["ciphertext"]


def test_tampered_ciphertext_fails_closed():
    envelope = json.loads(encrypt_key(DUMMY_KEY, PASSWORD).decode("utf-8"))
    envelope["ciphertext"] = envelope["ciphertext"][:-4] + "AAAA"
    blob = json.dumps(envelope).encode("utf-8")
    with pytest.raises(KeystoreError):
        decrypt_key(blob, PASSWORD)


def test_malformed_file_raises():
    with pytest.raises(KeystoreError):
        decrypt_key(b"not json at all", PASSWORD)


def test_empty_key_or_password_refused():
    with pytest.raises(KeystoreError):
        encrypt_key("", PASSWORD)
    with pytest.raises(KeystoreError):
        encrypt_key(DUMMY_KEY, "")


def test_read_keyfile_round_trip(tmp_path):
    path = tmp_path / "kesa.key.enc"
    write_keyfile(path, DUMMY_KEY, PASSWORD)
    assert read_keyfile(path, PASSWORD) == DUMMY_KEY
    with pytest.raises(KeystoreError):
        read_keyfile(path, "nope")


# -- KDF upgrade: new files are argon2id, old scrypt files still decrypt ------
def test_new_envelope_uses_argon2id():
    envelope = json.loads(encrypt_key(DUMMY_KEY, PASSWORD).decode("utf-8"))
    assert envelope["version"] == 2
    assert envelope["kdf"] == "argon2id"
    # argon2id round-trips exactly.
    assert decrypt_key(json.dumps(envelope).encode("utf-8"), PASSWORD) == DUMMY_KEY


def _legacy_scrypt_envelope(key: str, password: str) -> bytes:
    """Build a version-1 scrypt envelope exactly as the earlier prototype wrote."""
    salt = os.urandom(16)
    fernet_key = _derive_scrypt(password, salt, n=2 ** 15, r=8, p=1)
    token = Fernet(fernet_key).encrypt(key.encode("utf-8"))
    envelope = {
        "version": 1, "kdf": "scrypt", "n": 2 ** 15, "r": 8, "p": 1,
        "salt": base64.b64encode(salt).decode("ascii"),
        "ciphertext": token.decode("ascii"),
    }
    return json.dumps(envelope, indent=2).encode("utf-8")


def test_legacy_scrypt_file_still_decrypts(tmp_path):
    # BACKWARD COMPATIBILITY: a key file written in the old scrypt format must
    # still open with the right password, and fail closed on the wrong one.
    path = tmp_path / "kesa.key.enc"
    path.write_bytes(_legacy_scrypt_envelope(DUMMY_KEY, PASSWORD))
    assert read_keyfile(path, PASSWORD) == DUMMY_KEY
    with pytest.raises(KeystoreError):
        read_keyfile(path, "wrong password")


def test_rotate_upgrades_legacy_scrypt_to_argon2id(tmp_path):
    path = tmp_path / "kesa.key.enc"
    path.write_bytes(_legacy_scrypt_envelope(DUMMY_KEY, PASSWORD))
    rotate_keyfile(path, PASSWORD, "new password")
    envelope = json.loads(path.read_bytes().decode("utf-8"))
    assert envelope["kdf"] == "argon2id"       # upgraded in place
    assert read_keyfile(path, "new password") == DUMMY_KEY


# -- key rotation (change-password), fail-closed -----------------------------
def test_rotate_old_password_fails_after_new_one_works(tmp_path):
    path = tmp_path / "kesa.key.enc"
    write_keyfile(path, DUMMY_KEY, PASSWORD)
    rotate_keyfile(path, PASSWORD, "brand new password")
    # The NEW password works, the OLD password no longer does.
    assert read_keyfile(path, "brand new password") == DUMMY_KEY
    with pytest.raises(KeystoreError):
        read_keyfile(path, PASSWORD)


def test_rotate_wrong_current_password_leaves_file_untouched(tmp_path):
    path = tmp_path / "kesa.key.enc"
    write_keyfile(path, DUMMY_KEY, PASSWORD)
    before = path.read_bytes()
    with pytest.raises(KeystoreError):
        rotate_keyfile(path, "WRONG current", "whatever")
    # Fail-closed: nothing on disk changed, and the original password still works.
    assert path.read_bytes() == before
    assert read_keyfile(path, PASSWORD) == DUMMY_KEY


def test_rotate_refuses_empty_new_password(tmp_path):
    path = tmp_path / "kesa.key.enc"
    write_keyfile(path, DUMMY_KEY, PASSWORD)
    with pytest.raises(KeystoreError):
        rotate_keyfile(path, PASSWORD, "")


# -- restrictive key-file permissions ----------------------------------------
def test_key_file_permissions_are_restrictive(tmp_path):
    path = tmp_path / "kesa.key.enc"
    write_keyfile(path, DUMMY_KEY, PASSWORD)
    if os.name == "posix":
        mode = path.stat().st_mode & 0o777
        assert mode == 0o600, f"expected 0600, got {oct(mode)}"
    else:
        # On Windows the restriction is a best-effort icacls ACL; we cannot
        # portably assert the ACL here, but the file must at least exist and be
        # readable back by its owner (this process).
        assert path.exists()
        assert read_keyfile(path, PASSWORD) == DUMMY_KEY


def test_cli_key_rotate_changes_password(tmp_path, monkeypatch, capsys):
    # Drive `kesa key rotate` end to end: set a key, then rotate it, and prove
    # the old password stops working while the new one unlocks it.
    write_keyfile(tmp_path / "kesa.key.enc", DUMMY_KEY, PASSWORD)
    monkeypatch.chdir(tmp_path)
    prompts = iter([PASSWORD, "rotated password", "rotated password"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: next(prompts))
    rc = cli.main(["key", "rotate"])
    assert rc == 0
    assert read_keyfile(tmp_path / "kesa.key.enc", "rotated password") == DUMMY_KEY
    with pytest.raises(KeystoreError):
        read_keyfile(tmp_path / "kesa.key.enc", PASSWORD)


def test_cli_key_rotate_wrong_current_password_fails_closed(tmp_path, monkeypatch, capsys):
    write_keyfile(tmp_path / "kesa.key.enc", DUMMY_KEY, PASSWORD)
    before = (tmp_path / "kesa.key.enc").read_bytes()
    monkeypatch.chdir(tmp_path)
    prompts = iter(["WRONG", "new password 12", "new password 12"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda *a, **k: next(prompts))
    rc = cli.main(["key", "rotate"])
    assert rc == 2
    # Unchanged on disk; original password still works.
    assert (tmp_path / "kesa.key.enc").read_bytes() == before
    assert read_keyfile(tmp_path / "kesa.key.enc", PASSWORD) == DUMMY_KEY


# -- config wiring (offline) ------------------------------------------------
def test_config_flags_encrypted_key_when_no_plaintext(tmp_path, monkeypatch):
    monkeypatch.delenv("BLINK_API_KEY", raising=False)
    monkeypatch.delenv("KESA_KEY_FILE", raising=False)
    write_keyfile(tmp_path / "kesa.key.enc", DUMMY_KEY, PASSWORD)
    monkeypatch.chdir(tmp_path)
    cfg = load_config()
    assert cfg.api_key is None
    assert cfg.encrypted_key_path is not None


def test_an_api_key_in_the_environment_is_never_used(tmp_path, monkeypatch):
    write_keyfile(tmp_path / "kesa.key.enc", DUMMY_KEY, PASSWORD)
    monkeypatch.setenv("BLINK_API_KEY", "plaintext-not-used")
    monkeypatch.chdir(tmp_path)
    cfg = load_config()
    # The key only ever comes from the encrypted file, unlocked at send time.
    assert cfg.api_key is None
    assert cfg.encrypted_key_path == str(tmp_path / "kesa.key.enc")


# -- CLI live path: wrong password fails CLOSED, no send attempted ----------
def test_cli_live_wrong_password_fails_closed(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("BLINK_API_KEY", raising=False)
    monkeypatch.delenv("KESA_KEY_FILE", raising=False)
    # Encrypted key present, wallet id supplied so only the password can fail.
    write_keyfile(tmp_path / "kesa.key.enc", DUMMY_KEY, PASSWORD)
    monkeypatch.setenv("BLINK_WALLET_ID", "w")
    csv = tmp_path / "in.csv"
    csv.write_text("address,amount_sats,id\nx@blink.sv,21,r1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    # Guard: if anything tried to build a real backend, fail the test loudly.
    import kesa.cli as climod
    monkeypatch.setattr(climod, "build_backend",
                        lambda *a, **k: pytest.fail("no backend may be built on a bad password"))
    monkeypatch.setattr(climod.getpass, "getpass", lambda *a, **k: "WRONG PASSWORD")

    rc = cli.main(["pay", str(csv), "--confirm", "--no-resolve"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "wrong password" in err.lower()


# -- a tampered key file can't make unlocking hang or exhaust memory ---------
@pytest.mark.parametrize("field,value", [("memory_cost", 64 * 1024 * 1024),
                                         ("iterations", 10_000), ("lanes", 1000)])
def test_absurd_argon2_settings_are_refused_before_any_work(tmp_path, field, value):
    import json
    kf = tmp_path / "kesa.key.enc"
    write_keyfile(kf, DUMMY_KEY, PASSWORD)
    env = json.loads(kf.read_text(encoding="utf-8"))
    env[field] = value
    kf.write_text(json.dumps(env), encoding="utf-8")
    with pytest.raises(KeystoreError, match="unusual settings"):
        read_keyfile(kf, PASSWORD)


def test_absurd_scrypt_settings_are_refused(tmp_path):
    import json
    kf = tmp_path / "old.enc"
    kf.write_text(json.dumps({"version": 1, "kdf": "scrypt", "salt": "AAAAAAAAAAAAAAAAAAAAAA==",
                              "n": 2 ** 30, "r": 8, "p": 1, "ciphertext": "x"}),
                  encoding="utf-8")
    with pytest.raises(KeystoreError, match="unusual settings"):
        read_keyfile(kf, PASSWORD)


def test_writing_the_key_reports_owner_only_access(tmp_path):
    assert write_keyfile(tmp_path / "kesa.key.enc", DUMMY_KEY, PASSWORD) is True
    assert read_keyfile(tmp_path / "kesa.key.enc", PASSWORD) == DUMMY_KEY
    assert not list(tmp_path.glob(".kesa.key.*.tmp"))
