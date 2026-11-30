"""The Nostr pieces Nostr Wallet Connect (NIP-47) needs, and nothing more.

  * BIP-340 Schnorr signatures (NIP-01 events are signed with them);
  * secp256k1 ECDH, NIP-44 v2 encryption (the default) and NIP-04 (only for a
    wallet that offers nothing newer);
  * NIP-01 events: id, signing, strict checking of events that come back;
  * the ``nostr+walletconnect://`` connection string.

No new cryptography dependency. ``cryptography`` (already required) does the
work that touches a secret: every secret-scalar multiplication (the public key,
the signing nonce's point, ECDH) runs in OpenSSL's secp256k1, and ChaCha20,
HKDF, HMAC-SHA256 and AES come from it too. The only curve arithmetic written
here is the point addition and multiplication used to VERIFY a signature, which
works on public data only (the event, its signature, the signer's public key),
so its timing reveals nothing secret.

Checked against BIP-340's and NIP-44's published test vectors and against an
independent implementation (rust-nostr); see tests/test_nostr_crypto.py.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import struct
import unicodedata
from dataclasses import dataclass, field
from typing import List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDFExpand


class NostrError(Exception):
    """A malformed key, signature, payload or connection string. Its message
    never contains a secret."""


# --------------------------------------------------------------------------- #
# secp256k1                                                                   #
# --------------------------------------------------------------------------- #
_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
      0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)
_CURVE = ec.SECP256K1()

Point = Optional[Tuple[int, int]]      # None is the point at infinity


def _tagged_hash(tag: str, msg: bytes) -> bytes:
    t = hashlib.sha256(tag.encode()).digest()
    return hashlib.sha256(t + t + msg).digest()


def _secret_point(scalar: int) -> Tuple[int, int]:
    """scalar * G, computed by OpenSSL (the scalar is secret)."""
    numbers = ec.derive_private_key(scalar, _CURVE).public_key().public_numbers()
    return numbers.x, numbers.y


# Public-data arithmetic, for signature verification only.
def _add(p1: Point, p2: Point) -> Point:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    if p1[0] == p2[0] and p1[1] != p2[1]:
        return None
    if p1 == p2:
        lam = 3 * p1[0] * p1[0] * pow(2 * p1[1], -1, _P) % _P
    else:
        lam = (p2[1] - p1[1]) * pow(p2[0] - p1[0], -1, _P) % _P
    x3 = (lam * lam - p1[0] - p2[0]) % _P
    return x3, (lam * (p1[0] - x3) - p1[1]) % _P


def _mul(point: Point, k: int) -> Point:
    result = None
    for i in range(k.bit_length() - 1, -1, -1):
        result = _add(result, result)
        if (k >> i) & 1:
            result = _add(result, point)
    return result


def _lift_x(x: int) -> Point:
    """The curve point with x-coordinate ``x`` and an even y (BIP-340), or None."""
    if not 0 <= x < _P:
        return None
    c = (pow(x, 3, _P) + 7) % _P
    y = pow(c, (_P + 1) // 4, _P)
    if y * y % _P != c:
        return None
    return x, (y if y % 2 == 0 else _P - y)


def _secret_int(secret: bytes) -> int:
    if not isinstance(secret, (bytes, bytearray)) or len(secret) != 32:
        raise NostrError("A secret key is 32 bytes.")
    d = int.from_bytes(secret, "big")
    if not 1 <= d < _N:
        raise NostrError("That secret key is not valid.")
    return d


def xonly_public_key(secret: bytes) -> bytes:
    """The 32-byte x-only public key (BIP-340) for a 32-byte secret key."""
    return _secret_point(_secret_int(secret))[0].to_bytes(32, "big")


def is_xonly_public_key(pub: bytes) -> bool:
    return isinstance(pub, (bytes, bytearray)) and len(pub) == 32 and \
        _lift_x(int.from_bytes(pub, "big")) is not None


def schnorr_sign(msg: bytes, secret: bytes, aux: Optional[bytes] = None) -> bytes:
    """BIP-340 signature of the 32-byte ``msg``. ``aux`` is fresh randomness
    (32 bytes; random when not given, as BIP-340 recommends). The signature is
    verified before it is returned."""
    if len(msg) != 32:
        raise NostrError("BIP-340 signs a 32-byte message.")
    aux = os.urandom(32) if aux is None else aux
    if len(aux) != 32:
        raise NostrError("BIP-340 auxiliary randomness is 32 bytes.")
    d0 = _secret_int(secret)
    px, py = _secret_point(d0)
    d = d0 if py % 2 == 0 else _N - d0
    pub = px.to_bytes(32, "big")
    t = bytes(a ^ b for a, b in zip(d.to_bytes(32, "big"), _tagged_hash("BIP0340/aux", aux)))
    k0 = int.from_bytes(_tagged_hash("BIP0340/nonce", t + pub + msg), "big") % _N
    if k0 == 0:                                         # probability ~2^-256
        raise NostrError("Signing failed; try again.")
    rx, ry = _secret_point(k0)
    k = k0 if ry % 2 == 0 else _N - k0
    r = rx.to_bytes(32, "big")
    e = int.from_bytes(_tagged_hash("BIP0340/challenge", r + pub + msg), "big") % _N
    sig = r + ((k + e * d) % _N).to_bytes(32, "big")
    if not schnorr_verify(msg, pub, sig):               # never hand out a bad signature
        raise NostrError("Signing failed a self-check.")
    return sig


def schnorr_verify(msg: bytes, pub: bytes, sig: bytes) -> bool:
    """BIP-340 verification. Public inputs only. Never raises."""
    try:
        if len(msg) != 32 or len(pub) != 32 or len(sig) != 64:
            return False
        point = _lift_x(int.from_bytes(pub, "big"))
        r = int.from_bytes(sig[:32], "big")
        s = int.from_bytes(sig[32:], "big")
        if point is None or r >= _P or s >= _N:
            return False
        e = int.from_bytes(_tagged_hash("BIP0340/challenge", sig[:32] + pub + msg), "big") % _N
        big_r = _add(_mul(_G, s), _mul(point, _N - e))
        return big_r is not None and big_r[1] % 2 == 0 and big_r[0] == r
    except Exception:
        return False


def shared_x(secret: bytes, peer_xonly: bytes) -> bytes:
    """secp256k1 ECDH: the unhashed x-coordinate of secret * peer (OpenSSL).
    The peer's even-y point is used; the x of the product is the same for
    either y, so this matches every Nostr implementation."""
    if not isinstance(peer_xonly, (bytes, bytearray)) or len(peer_xonly) != 32:
        raise NostrError("A public key is 32 bytes.")
    try:
        peer = ec.EllipticCurvePublicKey.from_encoded_point(_CURVE, b"\x02" + bytes(peer_xonly))
    except ValueError as exc:
        raise NostrError("That public key is not on the curve.") from exc
    return ec.derive_private_key(_secret_int(secret), _CURVE).exchange(ec.ECDH(), peer)


# --------------------------------------------------------------------------- #
# NIP-44 v2                                                                   #
# --------------------------------------------------------------------------- #
# NWC messages are small. Kesa encrypts and accepts at most 65,535 bytes of
# plaintext (the 2-byte length prefix); anything bigger is refused, unread.
NIP44_MAX_PLAINTEXT = 65535
_NIP44_MAX_PAYLOAD = 87472          # base64 of 1 + 32 + (2 + 65536) + 32 bytes


def nip44_conversation_key(secret: bytes, peer_xonly: bytes) -> bytes:
    """HKDF-extract(salt="nip44-v2", IKM=shared x). The same both ways."""
    return hmac.new(b"nip44-v2", shared_x(secret, peer_xonly), hashlib.sha256).digest()


def _nip44_keys(conversation_key: bytes, nonce: bytes):
    keys = HKDFExpand(algorithm=hashes.SHA256(), length=76, info=nonce).derive(conversation_key)
    return keys[0:32], keys[32:44], keys[44:76]


def nip44_padded_len(length: int) -> int:
    if length <= 32:
        return 32
    next_power = 1 << (length - 1).bit_length()
    chunk = 32 if next_power <= 256 else next_power // 8
    return chunk * ((length - 1) // chunk + 1)


def _chacha20(key: bytes, nonce12: bytes, data: bytes) -> bytes:
    # cryptography's ChaCha20 nonce = 4-byte little-endian counter + 12-byte nonce.
    return Cipher(algorithms.ChaCha20(key, b"\x00\x00\x00\x00" + nonce12),
                  mode=None).encryptor().update(data)


def nip44_encrypt(plaintext: str, conversation_key: bytes,
                  nonce: Optional[bytes] = None) -> str:
    raw = plaintext.encode("utf-8")
    if not 1 <= len(raw) <= NIP44_MAX_PLAINTEXT:
        raise NostrError("The message is empty or too long to encrypt.")
    nonce = os.urandom(32) if nonce is None else nonce
    if len(nonce) != 32:
        raise NostrError("A NIP-44 nonce is 32 bytes.")
    chacha_key, chacha_nonce, hmac_key = _nip44_keys(conversation_key, nonce)
    padded = struct.pack(">H", len(raw)) + raw + b"\x00" * (nip44_padded_len(len(raw)) - len(raw))
    ciphertext = _chacha20(chacha_key, chacha_nonce, padded)
    mac = hmac.new(hmac_key, nonce + ciphertext, hashlib.sha256).digest()
    return base64.b64encode(b"\x02" + nonce + ciphertext + mac).decode("ascii")


def nip44_decrypt(payload: str, conversation_key: bytes) -> str:
    """Decrypt a NIP-44 v2 payload. Raises NostrError for anything that is not
    a well-formed v2 payload under this key: the MAC is checked (in constant
    time) before any decryption, then the padding is checked exactly."""
    if not isinstance(payload, str) or not payload or payload[0] == "#":
        raise NostrError("Unsupported encryption version.")
    if not 132 <= len(payload) <= _NIP44_MAX_PAYLOAD:
        raise NostrError("The encrypted message has an impossible length.")
    try:
        data = base64.b64decode(payload, validate=True)
    except (ValueError, TypeError) as exc:
        raise NostrError("The encrypted message is not base64.") from exc
    if not 99 <= len(data) <= 65603 or data[0] != 2:
        raise NostrError("Unsupported encryption version.")
    nonce, ciphertext, mac = data[1:33], data[33:-32], data[-32:]
    chacha_key, chacha_nonce, hmac_key = _nip44_keys(conversation_key, nonce)
    if not hmac.compare_digest(hmac.new(hmac_key, nonce + ciphertext, hashlib.sha256).digest(), mac):
        raise NostrError("The encrypted message failed its integrity check.")
    padded = _chacha20(chacha_key, chacha_nonce, ciphertext)
    length = struct.unpack(">H", padded[:2])[0]
    if length == 0 or len(padded) != 2 + nip44_padded_len(length):
        raise NostrError("The encrypted message has bad padding.")
    try:
        return padded[2:2 + length].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise NostrError("The decrypted message is not UTF-8.") from exc


# --------------------------------------------------------------------------- #
# NIP-04 (deprecated; used only when the wallet offers nothing newer)          #
# --------------------------------------------------------------------------- #
# AES-256-CBC, key = the unhashed shared x, content "<b64 ct>?iv=<b64 iv>". It
# has no MAC: what makes a NIP-04 reply trustworthy is the event signature,
# which is always checked before the content is read.
_NIP04_MAX_CONTENT = 128 * 1024


def nip04_encrypt(plaintext: str, secret: bytes, peer_xonly: bytes,
                  iv: Optional[bytes] = None) -> str:
    iv = os.urandom(16) if iv is None else iv
    padder = padding.PKCS7(128).padder()
    data = padder.update(plaintext.encode("utf-8")) + padder.finalize()
    enc = Cipher(algorithms.AES(shared_x(secret, peer_xonly)), modes.CBC(iv)).encryptor()
    ct = enc.update(data) + enc.finalize()
    return base64.b64encode(ct).decode("ascii") + "?iv=" + base64.b64encode(iv).decode("ascii")


def nip04_decrypt(content: str, secret: bytes, peer_xonly: bytes) -> str:
    if not isinstance(content, str) or len(content) > _NIP04_MAX_CONTENT or content.count("?iv=") != 1:
        raise NostrError("Not a NIP-04 message.")
    ct_b64, iv_b64 = content.split("?iv=")
    try:
        ct = base64.b64decode(ct_b64, validate=True)
        iv = base64.b64decode(iv_b64, validate=True)
    except (ValueError, TypeError) as exc:
        raise NostrError("Not a NIP-04 message.") from exc
    if len(iv) != 16 or not ct or len(ct) % 16:
        raise NostrError("Not a NIP-04 message.")
    dec = Cipher(algorithms.AES(shared_x(secret, peer_xonly)), modes.CBC(iv)).decryptor()
    try:
        unpadder = padding.PKCS7(128).unpadder()
        raw = unpadder.update(dec.update(ct) + dec.finalize()) + unpadder.finalize()
        return raw.decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise NostrError("The NIP-04 message could not be decrypted.") from exc


# --------------------------------------------------------------------------- #
# NIP-01 events                                                               #
# --------------------------------------------------------------------------- #
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX128 = re.compile(r"^[0-9a-f]{128}$")
MAX_TAGS = 64


def _serialize(pubkey: str, created_at: int, kind: int, tags: list, content: str) -> bytes:
    return json.dumps([0, pubkey, created_at, kind, tags, content],
                      separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def event_id(pubkey: str, created_at: int, kind: int, tags: list, content: str) -> str:
    return hashlib.sha256(_serialize(pubkey, created_at, kind, tags, content)).hexdigest()


def sign_event(secret: bytes, kind: int, tags: list, content: str, created_at: int) -> dict:
    pubkey = xonly_public_key(secret).hex()
    eid = event_id(pubkey, created_at, kind, tags, content)
    sig = schnorr_sign(bytes.fromhex(eid), secret)
    return {"id": eid, "pubkey": pubkey, "created_at": created_at, "kind": kind,
            "tags": tags, "content": content, "sig": sig.hex()}


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def verify_event(ev) -> bool:
    """True only for a well-formed event whose id is the hash of its contents
    and whose signature verifies for its pubkey. Never raises."""
    try:
        if not isinstance(ev, dict):
            return False
        eid, pub, sig = ev.get("id"), ev.get("pubkey"), ev.get("sig")
        created, kind, tags, content = (ev.get("created_at"), ev.get("kind"),
                                        ev.get("tags"), ev.get("content"))
        if not (isinstance(eid, str) and _HEX64.match(eid) and isinstance(pub, str)
                and _HEX64.match(pub) and isinstance(sig, str) and _HEX128.match(sig)):
            return False
        if not (_is_int(created) and 0 <= created < 2 ** 40 and _is_int(kind)
                and 0 <= kind <= 65535 and isinstance(content, str)):
            return False
        if not (isinstance(tags, list) and len(tags) <= MAX_TAGS and all(
                isinstance(t, list) and all(isinstance(x, str) for x in t) for t in tags)):
            return False
        if event_id(pub, created, kind, tags, content) != eid:
            return False
        return schnorr_verify(bytes.fromhex(eid), bytes.fromhex(pub), bytes.fromhex(sig))
    except Exception:
        return False


def tag_values(ev: dict, name: str) -> List[str]:
    """The first value of every ``name`` tag of an event."""
    return [t[1] for t in ev.get("tags") or [] if len(t) >= 2 and t[0] == name]


# --------------------------------------------------------------------------- #
# The connection string                                                       #
# --------------------------------------------------------------------------- #
NWC_SCHEMES = ("nostr+walletconnect", "nostrwalletconnect")
_MAX_URI = 4096


def looks_like_nwc_uri(value) -> bool:
    """True when ``value`` (any text) carries an NWC connection string."""
    s = str(value or "").lower()
    return any(f"{scheme}:" in s for scheme in NWC_SCHEMES)


def _has_hidden(s: str) -> bool:
    return any(c.isspace() or unicodedata.category(c) in ("Cc", "Cf") for c in s)


def relay_url_ok(url: str) -> bool:
    """A relay Kesa will connect to: ``wss://`` only, a host name, nothing that
    a URL parser could read two ways (no spaces, control or hidden characters,
    no user:password@). The relay is the one the user's own connection string
    names - public, private or on the LAN alike - and the TLS certificate must
    verify for that name either way."""
    if not isinstance(url, str) or not url or len(url) > 512 or _has_hidden(url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == "wss" and bool(parts.hostname) and "@" not in parts.netloc
            and not parts.fragment and (port is None or 0 < port < 65536))


@dataclass(frozen=True)
class NwcConnection:
    """A parsed connection string. ``secret`` is the client's secret key (it
    signs and decrypts); it never appears in repr()."""

    wallet_pubkey: str                       # hex, the wallet service's key
    relays: Tuple[str, ...]
    secret: bytes = field(repr=False)
    lud16: str = ""

    @property
    def client_pubkey(self) -> str:
        return xonly_public_key(self.secret).hex()

    @property
    def relay(self) -> str:
        """The relay Kesa uses: the first one the string names."""
        return self.relays[0]


BAD_URI = ("That isn't an NWC connection string. It starts with "
           "nostr+walletconnect:// - copy it again from your wallet.")


def parse_nwc_uri(uri: str) -> NwcConnection:
    """Parse and check a connection string. Raises NostrError with a plain,
    secret-free message for anything Kesa won't use."""
    s = (uri or "").strip()
    if not s or len(s) > _MAX_URI or _has_hidden(s):
        raise NostrError(BAD_URI)
    scheme, sep, rest = s.partition(":")
    if not sep or scheme.lower() not in NWC_SCHEMES:
        raise NostrError(BAD_URI)
    rest = rest[2:] if rest.startswith("//") else rest
    pub, _, query = rest.partition("?")
    pub = pub.rstrip("/").lower()
    if not _HEX64.match(pub) or not is_xonly_public_key(bytes.fromhex(pub)):
        raise NostrError(BAD_URI)
    try:
        params = parse_qs(query, keep_blank_values=True, strict_parsing=bool(query),
                          max_num_fields=32)
    except ValueError as exc:
        raise NostrError(BAD_URI) from exc
    secrets_ = params.get("secret") or []
    if len(secrets_) != 1 or not _HEX64.match(secrets_[0].lower()):
        raise NostrError("The connection string has no valid secret. Copy it again "
                         "from your wallet.")
    secret = bytes.fromhex(secrets_[0].lower())
    try:
        _secret_int(secret)
    except NostrError as exc:
        raise NostrError("The connection string has no valid secret. Copy it again "
                         "from your wallet.") from exc
    relays = tuple(dict.fromkeys(r.strip() for r in params.get("relay") or [] if r.strip()))
    if not relays:
        raise NostrError("The connection string names no relay.")
    if not all(relay_url_ok(r) for r in relays):
        raise NostrError("Kesa only connects to a relay over wss://. This connection "
                         "string names another kind of relay.")
    lud16 = (params.get("lud16") or [""])[0].strip()[:200]
    return NwcConnection(wallet_pubkey=pub, relays=relays, secret=secret,
                         lud16=lud16 if not _has_hidden(lud16) else "")
