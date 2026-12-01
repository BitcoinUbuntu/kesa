"""Password-protected storage for the wallet credential: a Blink API key or an
NWC connection string (which holds the secret that signs NWC requests).

The credential lives ENCRYPTED at rest in a small file (default
``kesa.key.enc`` beside ``kesa.toml``). A password the user types unlocks it
just long enough for one live send; the plaintext is held in memory only and
NEVER written to disk or logs.

Which wallet a file is for: a Blink key is written exactly as before (a
version-2 envelope whose plaintext is the key), so files from earlier versions
open unchanged and an older Kesa still opens a Blink file written by this one.
Any other credential is a version-3 envelope whose plaintext is the JSON
``{"backend": "nwc", "secret": "nostr+walletconnect://..."}``: the backend
name is inside the authenticated ciphertext, so it can't be changed without
the password. ``decrypt_credential`` reads all three versions; the older
``decrypt_key`` returns a Blink key only, so no caller can ever send an NWC
secret to Blink as an API key.

Scheme (authenticated encryption, password-derived key):
  - KDF: **argon2id** (memory-hard; the current password-hashing
    recommendation), a fresh random 16-byte salt per encryption. Older key
    files written with **scrypt** are still read (see "Backward compatibility").
  - Cipher: Fernet (AES-128-CBC + HMAC-SHA256), which authenticates the
    ciphertext. A wrong password derives the wrong Fernet key, so decryption
    raises instead of returning garbage -> we fail CLOSED.

On-disk format is a small JSON envelope (so the salt + KDF id + params travel
with the ciphertext and the file is easy to inspect). A current (argon2id)
envelope looks like:

  {
    "version": 2,
    "kdf": "argon2id",
    "memory_cost": 65536, "iterations": 3, "lanes": 4,
    "salt": "<base64>",
    "ciphertext": "<base64 Fernet token>"
  }

Backward compatibility: a version-1 envelope written by the earlier prototype
(``"kdf": "scrypt"`` with ``n``/``r``/``p``) still decrypts unchanged. The KDF
id in the envelope drives decryption, so old and new files coexist; any write
(``kesa key set`` or ``kesa key rotate``) upgrades the file to argon2id.

Neither the plaintext key nor the password ever appears in that file: the
password is never stored in any form, and the key is only present as an
AEAD ciphertext that cannot be read without the password.

The key file is written with restrictive permissions (0600 on POSIX; a
best-effort owner-only ACL on Windows) so another local user cannot copy it for
an offline brute-force attempt. See docs/security.md for the threat model.
"""

from __future__ import annotations

import base64
import getpass
import json
import os
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

DEFAULT_KEY_FILENAME = "kesa.key.enc"
# The shortest password accepted when a key is newly protected (connecting in
# the app, `kesa key set`, a new password in `kesa key rotate`). Not checked
# when unlocking, so a key saved under a shorter password keeps working.
MIN_PASSWORD_LENGTH = 12

# -- argon2id cost parameters (the current default for new/rotated files) ----
# argon2id is memory-hard, so cost is dominated by `memory_cost` (KiB). These
# guard a money key at rest: ~64 MiB, 3 passes, 4 lanes. Benchmarked at well
# under a second on a normal laptop (see docs/security.md); raise if your
# hardware allows. The params live in the envelope, so an attacker who has the
# file knows them - strength rests on a strong password plus a high-enough cost.
_ARGON2_MEMORY_KIB = 64 * 1024   # 64 MiB
_ARGON2_ITERATIONS = 3
_ARGON2_LANES = 4

# -- legacy scrypt parameters (read-only: only used to decrypt old files) ----
# Kept so version-1 envelopes still open. New files are never written with it.
_SCRYPT_N = 2 ** 15
_SCRYPT_R = 8
_SCRYPT_P = 1

_KEY_LENGTH = 32
_SALT_BYTES = 16

# Current write format. Decryption accepts any version in _SUPPORTED_VERSIONS
# and dispatches on the envelope's `kdf` field, so old files keep working.
_FORMAT_VERSION = 2
_TYPED_VERSION = 3              # plaintext = {"backend": ..., "secret": ...}
_SUPPORTED_VERSIONS = {1, 2, 3}
# The wallets a key file may be for (``kesa.backends`` builds them).
KNOWN_BACKENDS = ("blink", "nwc")
NOT_A_BLINK_KEY = ("The saved connection is not a Blink key. Connect your wallet "
                   "again in Settings.")

_KDF_SCRYPT = "scrypt"
_KDF_ARGON2 = "argon2id"


class KeystoreError(Exception):
    """Raised when a key file is malformed, or a password fails to decrypt it."""


@dataclass(frozen=True)
class Credential:
    """What a key file holds: which wallet, and its secret (never in repr)."""

    backend: str
    secret: str = field(repr=False)


# --------------------------------------------------------------------------- #
# Key derivation.                                                             #
# --------------------------------------------------------------------------- #
def _derive_scrypt(password: str, salt: bytes, *,
                   n: int = _SCRYPT_N, r: int = _SCRYPT_R,
                   p: int = _SCRYPT_P) -> bytes:
    """Derive a urlsafe-b64 Fernet key from password + salt via scrypt (legacy)."""
    kdf = Scrypt(salt=salt, length=_KEY_LENGTH, n=n, r=r, p=p)
    raw = kdf.derive(password.encode("utf-8"))
    return base64.urlsafe_b64encode(raw)


def _derive_argon2id(password: str, salt: bytes, *,
                     memory_cost: int = _ARGON2_MEMORY_KIB,
                     iterations: int = _ARGON2_ITERATIONS,
                     lanes: int = _ARGON2_LANES) -> bytes:
    """Derive a urlsafe-b64 Fernet key from password + salt via argon2id."""
    kdf = Argon2id(salt=salt, length=_KEY_LENGTH, iterations=iterations,
                   lanes=lanes, memory_cost=memory_cost)
    raw = kdf.derive(password.encode("utf-8"))
    return base64.urlsafe_b64encode(raw)


# --------------------------------------------------------------------------- #
# Encrypt / decrypt (a single decryption entry point: ``decrypt_key``).       #
# --------------------------------------------------------------------------- #
def encrypt_key(api_key: str, password: str) -> bytes:
    """Encrypt ``api_key`` under ``password``; return the JSON envelope bytes.

    New envelopes always use argon2id. A fresh random salt is generated on every
    call, so two encryptions of the same key under the same password produce
    different files.
    """
    if not api_key:
        raise KeystoreError("Refusing to encrypt an empty API key.")
    return _seal(api_key.encode("utf-8"), password, _FORMAT_VERSION)


def encrypt_credential(backend: str, secret: str, password: str) -> bytes:
    """Encrypt a wallet credential. A Blink key is written exactly as
    ``encrypt_key`` writes it; any other backend as a version-3 envelope."""
    if backend not in KNOWN_BACKENDS:
        raise KeystoreError(f"Unknown wallet type {backend!r}.")
    if not secret:
        raise KeystoreError("Refusing to encrypt an empty credential.")
    if backend == "blink":
        if _looks_typed(secret):
            raise KeystoreError("That's an NWC connection string, not a Blink API key.")
        return encrypt_key(secret, password)
    payload = json.dumps({"backend": backend, "secret": secret})
    return _seal(payload.encode("utf-8"), password, _TYPED_VERSION)


def _seal(plaintext: bytes, password: str, version: int) -> bytes:
    if not password:
        raise KeystoreError("Refusing to encrypt with an empty password.")

    salt = os.urandom(_SALT_BYTES)
    fernet_key = _derive_argon2id(password, salt)
    token = Fernet(fernet_key).encrypt(plaintext)

    envelope = {
        "version": version,
        "kdf": _KDF_ARGON2,
        "memory_cost": _ARGON2_MEMORY_KIB,
        "iterations": _ARGON2_ITERATIONS,
        "lanes": _ARGON2_LANES,
        "salt": base64.b64encode(salt).decode("ascii"),
        "ciphertext": token.decode("ascii"),
    }
    return json.dumps(envelope, indent=2).encode("utf-8")


def _fernet_key_for_envelope(envelope: dict, password: str) -> bytes:
    """Re-derive the Fernet key for an envelope, dispatching on its KDF id.

    Raises KeystoreError for an unknown KDF or malformed params. This is the one
    place that maps a stored KDF id + params back to a derivation.
    """
    kdf = envelope.get("kdf")
    try:
        salt = base64.b64decode(envelope["salt"])
    except (KeyError, ValueError, TypeError) as exc:
        raise KeystoreError(f"Key file is missing or malformed fields: {exc}") from exc

    if kdf == _KDF_ARGON2:
        try:
            memory_cost = int(envelope["memory_cost"])
            iterations = int(envelope["iterations"])
            lanes = int(envelope["lanes"])
        except (KeyError, ValueError, TypeError) as exc:
            raise KeystoreError(
                f"Key file is missing or malformed fields: {exc}") from exc
        if not (8 * lanes <= memory_cost <= _MAX_MEMORY_KIB and 1 <= iterations <= 64
                and 1 <= lanes <= 64 and 8 <= len(salt) <= 64):
            raise KeystoreError(_ODD_SETTINGS)
        try:
            return _derive_argon2id(password, salt, memory_cost=memory_cost,
                                    iterations=iterations, lanes=lanes)
        except ValueError as exc:
            raise KeystoreError(_ODD_SETTINGS) from exc
    if kdf == _KDF_SCRYPT:
        try:
            n, r, p = int(envelope["n"]), int(envelope["r"]), int(envelope["p"])
        except (KeyError, ValueError, TypeError) as exc:
            raise KeystoreError(
                f"Key file is missing or malformed fields: {exc}") from exc
        if not (2 <= n <= 2 ** 20 and n & (n - 1) == 0 and 1 <= r <= 32 and 1 <= p <= 16
                and 128 * n * r <= _MAX_MEMORY_KIB * 1024):
            raise KeystoreError(_ODD_SETTINGS)
        try:
            return _derive_scrypt(password, salt, n=n, r=r, p=p)
        except ValueError as exc:
            raise KeystoreError(_ODD_SETTINGS) from exc
    raise KeystoreError(f"Unsupported KDF: {kdf!r}")


# The most a key file may ask the KDF for (1 GiB): a file asking more was not
# written by Kesa, and unlocking it could exhaust memory.
_MAX_MEMORY_KIB = 1024 * 1024
_ODD_SETTINGS = ("The key file has unusual settings and may have been altered. "
                 "Delete kesa.key.enc and connect your wallet again.")


def decrypt_key(blob: bytes, password: str) -> str:
    """The Blink API key in an envelope. Raises KeystoreError on a wrong
    password, tampering, a malformed file, or a file for another wallet (so an
    NWC secret can never be used as a Blink key). Goes through
    ``decrypt_credential``."""
    cred = decrypt_credential(blob, password)
    if cred.backend != "blink":
        raise KeystoreError(NOT_A_BLINK_KEY)
    return cred.secret


def decrypt_credential(blob: bytes, password: str) -> Credential:
    """Recover the credential from an envelope. Raises KeystoreError on a wrong
    password, tampering, or a malformed file. NEVER returns on failure.

    This is the single decryption entry point: every unlock (CLI live send, the
    GUI balance check, key rotation) routes through here, so the fail-closed
    behaviour cannot drift as features grow.
    """
    try:
        envelope = json.loads(blob.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise KeystoreError(f"Key file is not valid JSON: {exc}") from exc

    if not isinstance(envelope, dict) or envelope.get("version") not in _SUPPORTED_VERSIONS:
        raise KeystoreError("Unrecognised key file version or format.")

    fernet_key = _fernet_key_for_envelope(envelope, password)
    try:
        token = envelope["ciphertext"].encode("ascii")
    except (KeyError, AttributeError) as exc:
        raise KeystoreError(f"Key file is missing or malformed fields: {exc}") from exc
    try:
        plaintext = Fernet(fernet_key).decrypt(token)
    except InvalidToken as exc:
        # Wrong password or tampered ciphertext -> fail closed, no key returned.
        raise KeystoreError(WRONG_PASSWORD) from exc
    try:
        text = plaintext.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise KeystoreError(UNRECOGNISED_KEY_FILE) from exc
    if envelope.get("version") != _TYPED_VERSION:
        # The version field is outside the encryption: an NWC file relabelled
        # as an older version must not come out as a "Blink key".
        if _looks_typed(text):
            raise KeystoreError(UNRECOGNISED_KEY_FILE)
        return Credential(backend="blink", secret=text)
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise KeystoreError(UNRECOGNISED_KEY_FILE) from exc
    backend = payload.get("backend") if isinstance(payload, dict) else None
    secret = payload.get("secret") if isinstance(payload, dict) else None
    if backend not in KNOWN_BACKENDS or not isinstance(secret, str) or not secret:
        raise KeystoreError(UNRECOGNISED_KEY_FILE)
    if backend == "blink" and _looks_typed(secret):
        raise KeystoreError(UNRECOGNISED_KEY_FILE)      # never an NWC string as a Blink key
    return Credential(backend=backend, secret=secret)


UNRECOGNISED_KEY_FILE = ("The key file holds something this version of Kesa doesn't "
                         "recognise. Delete kesa.key.enc and connect your wallet again.")
# The one message that means the password itself was wrong (or the file altered).
WRONG_PASSWORD = "Could not decrypt the key: wrong password or the key file was altered."


def _looks_typed(text: str) -> bool:
    """True for plaintext that is not a Blink key: an NWC connection string, or
    a version-3 payload (a JSON object naming a backend)."""
    if "walletconnect:" in text.lower():
        return True
    if text.lstrip().startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            return False
        return isinstance(payload, dict) and "backend" in payload
    return False


# --------------------------------------------------------------------------- #
# File writing (restrictive permissions, atomic replace).                     #
# --------------------------------------------------------------------------- #
def _system_tool(name: str) -> str:
    """The full path of a Windows tool in System32 (from Windows itself, not
    the environment), so no copy elsewhere on the search path runs instead."""
    folder = ""
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(260)
        n = ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf))
        if 0 < n < len(buf):
            folder = buf.value
    except Exception:
        pass
    if not folder:
        folder = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32")
    return os.path.join(folder, name)


def _current_user_sid() -> str:
    """The Windows security ID of the account running Kesa ('' if unknown). By
    SID, not name: a bare user name can match the wrong account on a domain."""
    try:
        out = subprocess.run([_system_tool("whoami.exe"), "/user", "/fo", "csv", "/nh"],
                             check=False, capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        sid = out.stdout.strip().rsplit(",", 1)[-1].strip().strip('"')
        return sid if sid.startswith("S-1-") else ""
    except Exception:
        return ""


def _restrict_permissions(path: Path) -> bool:
    """Make the key file readable and writable by its owner only. True when
    that is confirmed, False when it couldn't be (the file is ciphertext either
    way; the caller may say so).

    POSIX: ``chmod 600``. Windows: disable ACL inheritance and grant only the
    current account, by SID, via ``icacls``. See docs/security.md.
    """
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
            return (os.stat(path).st_mode & 0o077) == 0
        except OSError:
            return False
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    try:
        sid = _current_user_sid()
        who = f"*{sid}" if sid else (os.environ.get("USERNAME") or getpass.getuser())
        if not who:
            return False
        # No console window: from the desktop app (no console of its own)
        # Windows would otherwise flash one up for icacls.
        # By full path: the app's own folder (writable by this account) is
        # searched before System32 for a bare name.
        done = subprocess.run(
            [_system_tool("icacls.exe"), str(path), "/inheritance:r", "/grant:r", f"{who}:F"],
            check=False, capture_output=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return done.returncode == 0
    except Exception:
        return False


def _atomic_write_restricted(path: Path, blob: bytes) -> bool:
    """Write ``blob`` to ``path`` atomically with owner-only permissions.
    Returns whether owner-only access was confirmed.

    The temp file (same directory; created 0600 on POSIX by ``mkstemp``) is
    restricted BEFORE the ciphertext is written, then fsynced and
    ``os.replace``d onto the target, so a crash mid-write cannot leave a
    half-written key file, and no one else can copy it in between.
    """
    path = Path(path)
    directory = path.parent if str(path.parent) else Path(".")
    fd, tmp = tempfile.mkstemp(dir=str(directory), prefix=".kesa.key.", suffix=".tmp")
    os.close(fd)
    tmp_path = Path(tmp)
    try:
        restricted = _restrict_permissions(tmp_path)
        with open(tmp_path, "r+b") as fh:
            fh.write(blob)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return _restrict_permissions(path) and restricted


def write_keyfile(path: Path, api_key: str, password: str) -> bool:
    """Encrypt and write the envelope to ``path`` (overwrites, owner-only).
    Returns whether owner-only access was confirmed."""
    return _atomic_write_restricted(Path(path), encrypt_key(api_key, password))


def write_credential(path: Path, backend: str, secret: str, password: str) -> bool:
    """Encrypt a wallet credential to ``path`` (overwrites, owner-only).
    Returns whether owner-only access was confirmed."""
    return _atomic_write_restricted(Path(path), encrypt_credential(backend, secret, password))


def _read_blob(path: Path) -> bytes:
    path = Path(path)
    try:
        return path.read_bytes()
    except OSError as exc:
        raise KeystoreError(f"Could not read key file {path}: {exc}") from exc


def read_keyfile(path: Path, password: str) -> str:
    """Read ``path`` and decrypt its Blink key. Raises KeystoreError on any
    failure, including a file for another wallet."""
    return decrypt_key(_read_blob(path), password)


def read_credential(path: Path, password: str) -> Credential:
    """Read ``path`` and decrypt its credential. Raises KeystoreError on any failure."""
    return decrypt_credential(_read_blob(path), password)


KEY_FILE_BUSY = ("The key file is being changed by another copy of Kesa. Try again in "
                 "a moment.")


@contextmanager
def key_file_lock(path: Path):
    """Hold the key file's lock (``<key file>.lock``, the same OS lock as a
    results file's) for a read-then-write of it, so ``kesa key rotate`` and
    Settings never interleave. Raises KeystoreError(KEY_FILE_BUSY) at once
    when another holder has it, and OSError when its folder doesn't exist (it
    is never created here)."""
    from .runlock import RunLocked, results_lock
    folder = Path(path).parent
    if not folder.is_dir():          # never made here: the key's write would fail too
        raise FileNotFoundError(2, "The folder doesn't exist", str(folder))
    try:
        lock = results_lock(path)
        lock.__enter__()
    except RunLocked as exc:
        raise KeystoreError(KEY_FILE_BUSY) from exc
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def rotate_keyfile(path: Path, old_password: str, new_password: str) -> bool:
    """Re-encrypt the stored key under a new password, in place. Returns
    whether owner-only access was confirmed.

    Fail-closed: the old password must decrypt the file FIRST. A wrong old
    password raises KeystoreError and the file is left untouched (no change).
    The re-encryption also upgrades a legacy scrypt file to argon2id.
    """
    path = Path(path)
    if not new_password:
        raise KeystoreError("Refusing to rotate to an empty password.")
    with key_file_lock(path):
        # Decrypt with the current password before touching anything on disk. A
        # wrong password raises here, before any write -> the file is unchanged.
        cred = read_credential(path, old_password)
        try:
            return _atomic_write_restricted(
                path, encrypt_credential(cred.backend, cred.secret, new_password))
        finally:
            # Drop the plaintext reference promptly (best-effort; Python strings
            # are immutable so this is a hint, not a secure wipe - see
            # docs/security.md).
            cred = None


def remove_keyfile(path: Path, password: str) -> None:
    """Delete the saved key file, after its password opens it.

    Fail-closed: a wrong password (or a file that can't be opened) raises
    KeystoreError and the file stays. Holds the key file's lock, so Settings or
    ``kesa key set`` can't write a new key in between the check and the delete.
    This only removes the saved copy: the connection keeps working until it is
    revoked in the wallet.
    """
    path = Path(path)
    with key_file_lock(path):
        read_credential(path, password)     # raises before anything is deleted
        try:
            path.unlink()
        except OSError as exc:
            raise KeystoreError(f"Could not delete key file {path}: "
                                f"{exc.strerror or exc}") from exc


def default_key_path(config_path: Optional[str] = None) -> Path:
    """Where the encrypted key file lives: beside the config file if one was
    given, else ``kesa.key.enc`` in the CWD."""
    if config_path:
        return Path(config_path).resolve().parent / DEFAULT_KEY_FILENAME
    return Path.cwd() / DEFAULT_KEY_FILENAME
