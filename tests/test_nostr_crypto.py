"""The Nostr crypto in kesa/backends/nostr.py, against published vectors and
against an independent implementation (rust-nostr).

tests/data/nostr_rust_vectors.json was made with rust-nostr's Python bindings
(nostr-sdk 0.44): its keys, its signed events, its NIP-44 and NIP-04 payloads.
The keys in it are throwaway test keys. When it was made, rust-nostr also
accepted Kesa's own events and payloads (the other direction).
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from kesa.backends import nostr
from kesa.backends.nostr import NostrError

VECTORS = json.loads((Path(__file__).parent / "data" / "nostr_rust_vectors.json")
                     .read_text(encoding="utf-8"))


def _int(n: int) -> bytes:
    return n.to_bytes(32, "big")


# --------------------------------------------------------------------------- #
# BIP-340                                                                     #
# --------------------------------------------------------------------------- #
def test_bip340_vector_0():
    # bitcoin/bips bip-0340/test-vectors.csv, index 0.
    assert nostr.xonly_public_key(_int(3)).hex().upper() == \
        "F9308A019258C31049344F85F89D5229B531C845836F99B08601F113BCE036F9"
    sig = nostr.schnorr_sign(bytes(32), _int(3), bytes(32))
    assert sig.hex().upper() == (
        "E907831F80848D1069A5371B402410364BDF1C5F8307B0084C55F1CE2DCA8215"
        "25F66A4A85EA8B71E482A74F382D2CE5EBEEE8FDB2172F477DF4900D310536C0")
    assert nostr.schnorr_verify(bytes(32), nostr.xonly_public_key(_int(3)), sig)


def test_sign_verify_and_every_flipped_bit_fails():
    sk = _int(0x5C0C523F52A5B6FAD39ED2403092DF8CEBC36318B39383BCA6C00808626FAB3A)
    msg = bytes(range(32))
    pub = nostr.xonly_public_key(sk)
    sig = nostr.schnorr_sign(msg, sk)
    assert nostr.schnorr_verify(msg, pub, sig)
    for i in (0, 31, 32, 63):
        bad = bytearray(sig)
        bad[i] ^= 1
        assert not nostr.schnorr_verify(msg, pub, bytes(bad))
    assert not nostr.schnorr_verify(bytes(32), pub, sig)
    assert not nostr.schnorr_verify(msg, nostr.xonly_public_key(_int(7)), sig)


@pytest.mark.parametrize("bad", [b"", bytes(32), _int(nostr._N), b"\xff" * 32, b"x" * 31])
def test_invalid_secret_keys_are_refused(bad):
    with pytest.raises(NostrError):
        nostr.xonly_public_key(bad)


def test_verify_never_raises_on_junk():
    assert not nostr.schnorr_verify(b"x", b"y", b"z")
    assert not nostr.schnorr_verify(bytes(32), b"\xff" * 32, bytes(64))   # x >= p
    assert not nostr.schnorr_verify(bytes(32), _int(5), bytes(64))        # not on curve


# --------------------------------------------------------------------------- #
# Events, cross-checked with rust-nostr                                       #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("v", VECTORS)
def test_rust_nostr_keys_events_and_payloads(v):
    sk1, sk2 = bytes.fromhex(v["sk1"]), bytes.fromhex(v["sk2"])
    pk1, pk2 = bytes.fromhex(v["pk1"]), bytes.fromhex(v["pk2"])
    assert nostr.xonly_public_key(sk1) == pk1 and nostr.xonly_public_key(sk2) == pk2
    assert nostr.verify_event(v["event"])
    ck = nostr.nip44_conversation_key(sk2, pk1)
    assert ck == nostr.nip44_conversation_key(sk1, pk2)
    assert nostr.nip44_decrypt(v["nip44"], ck) == v["text"]
    assert nostr.nip04_decrypt(v["nip04"], sk2, pk1) == v["text"]


@pytest.mark.parametrize("field,value", [("content", "changed"), ("created_at", 1),
                                         ("kind", 1), ("tags", []), ("pubkey", "ab" * 32),
                                         ("id", "00" * 32), ("sig", "00" * 64)])
def test_any_change_to_an_event_breaks_it(field, value):
    ev = dict(VECTORS[0]["event"], **{field: value})
    assert not nostr.verify_event(ev)


@pytest.mark.parametrize("junk", [None, [], "x", {}, {"id": 1},
                                  dict(VECTORS[0]["event"], created_at=True),
                                  dict(VECTORS[0]["event"], tags=[[1]]),
                                  dict(VECTORS[0]["event"], tags=[["p"]] * 65),
                                  dict(VECTORS[0]["event"], id=VECTORS[0]["event"]["id"].upper())])
def test_malformed_events_never_verify(junk):
    assert not nostr.verify_event(junk)


def test_own_events_round_trip_with_unicode_and_escapes():
    sk = _int(11)
    ev = nostr.sign_event(sk, 23194, [["p", "ab" * 32], ["x", 'q"\\\n✓']], 'ünï "q"\n\t✓', 1700000000)
    assert nostr.verify_event(ev)
    assert nostr.tag_values(ev, "p") == ["ab" * 32]


# --------------------------------------------------------------------------- #
# NIP-44 v2                                                                   #
# --------------------------------------------------------------------------- #
def test_nip44_conversation_key_vector():
    # NIP-44 spec: sec1 = 1, sec2 = 2.
    ck = nostr.nip44_conversation_key(_int(1), nostr.xonly_public_key(_int(2)))
    assert ck.hex() == "c41c775356fd92eadc63ff5a0dc1da211b268cbea22316767095b2871ea1412d"


@pytest.mark.parametrize("n,padded", [(1, 32), (32, 32), (33, 64), (37, 64), (64, 64),
                                      (65, 96), (100, 128), (256, 256), (257, 320),
                                      (383, 384), (384, 384), (385, 448), (1000, 1024),
                                      (65535, 65536)])
def test_nip44_padding(n, padded):
    assert nostr.nip44_padded_len(n) == padded


def test_nip44_round_trip_and_fixed_nonce_is_deterministic():
    ck = nostr.nip44_conversation_key(_int(1), nostr.xonly_public_key(_int(2)))
    a = nostr.nip44_encrypt("a", ck, nonce=_int(1))
    assert a == nostr.nip44_encrypt("a", ck, nonce=_int(1))
    assert nostr.nip44_decrypt(a, ck) == "a"
    assert nostr.nip44_encrypt("a", ck) != nostr.nip44_encrypt("a", ck)   # fresh nonces


def _flip(payload: str, index: int) -> str:
    raw = bytearray(base64.b64decode(payload))
    raw[index] ^= 1
    return base64.b64encode(bytes(raw)).decode()


@pytest.mark.parametrize("mangle", [
    lambda p: "#" + p[1:],                         # a future version flag
    lambda p: "",
    lambda p: p[:100],                             # too short
    lambda p: "A" * 90000,                         # too long, refused unread
    lambda p: p[:-4] + "!!!!",                     # not base64
    lambda p: _flip(p, 0),                         # version byte
    lambda p: _flip(p, 5),                         # nonce
    lambda p: _flip(p, 40),                        # ciphertext
    lambda p: _flip(p, -1),                        # MAC
])
def test_nip44_rejects_anything_tampered(mangle):
    ck = nostr.nip44_conversation_key(_int(1), nostr.xonly_public_key(_int(2)))
    payload = nostr.nip44_encrypt("a secret reply", ck)
    with pytest.raises(NostrError):
        nostr.nip44_decrypt(mangle(payload), ck)


def test_nip44_wrong_key_fails():
    ck = nostr.nip44_conversation_key(_int(1), nostr.xonly_public_key(_int(2)))
    other = nostr.nip44_conversation_key(_int(1), nostr.xonly_public_key(_int(3)))
    with pytest.raises(NostrError):
        nostr.nip44_decrypt(nostr.nip44_encrypt("x", ck), other)


def test_nip44_refuses_empty_or_huge_plaintext():
    ck = bytes(32)
    for text in ("", "x" * 65536):
        with pytest.raises(NostrError):
            nostr.nip44_encrypt(text, ck)


def test_nip04_round_trip_and_rejects():
    a, b = _int(21), _int(22)
    c = nostr.nip04_encrypt("hello", a, nostr.xonly_public_key(b))
    assert nostr.nip04_decrypt(c, b, nostr.xonly_public_key(a)) == "hello"
    for bad in ("nope", c.replace("?iv=", "?xx="), c + "?iv=AAAA", "AAAA?iv=AAAA",
                "x" * 200000):
        with pytest.raises(NostrError):
            nostr.nip04_decrypt(bad, b, nostr.xonly_public_key(a))
    with pytest.raises(NostrError):                # wrong key: bad padding or garbage
        nostr.nip04_decrypt(c, _int(23), nostr.xonly_public_key(a))


def test_ecdh_refuses_points_off_the_curve():
    with pytest.raises(NostrError):
        nostr.shared_x(_int(1), _int(5))


# --------------------------------------------------------------------------- #
# The connection string                                                       #
# --------------------------------------------------------------------------- #
PUB = nostr.xonly_public_key(_int(99)).hex()
SECRET = "71a8c14c1407c113601079c4302dab36460f0ccd0ad506f1f2dc73b5100e4f3c"


def test_parses_a_real_shaped_string():
    uri = (f"nostr+walletconnect://{PUB}?relay=wss%3A%2F%2Frelay.getalby.com%2Fv1"
           f"&secret={SECRET}&lud16=me%40getalby.com")
    c = nostr.parse_nwc_uri(uri)
    assert c.wallet_pubkey == PUB and c.relay == "wss://relay.getalby.com/v1"
    assert c.secret == bytes.fromhex(SECRET) and c.lud16 == "me@getalby.com"
    assert SECRET not in repr(c)


def test_several_relays_first_one_used_and_old_scheme_accepted():
    uri = (f"nostrwalletconnect:{PUB.upper()}?relay=wss://a.example&relay=wss://b.example"
           f"&secret={SECRET}")
    c = nostr.parse_nwc_uri(uri)
    assert c.relays == ("wss://a.example", "wss://b.example") and c.relay == "wss://a.example"


@pytest.mark.parametrize("uri", [
    "",
    "https://example.com",
    f"nostr+walletconnect://{PUB}?relay=wss://r.example",                       # no secret
    f"nostr+walletconnect://{PUB}?relay=wss://r.example&secret=xyz",
    f"nostr+walletconnect://{PUB}?relay=wss://r.example&secret={'00' * 32}",    # 0 is no key
    f"nostr+walletconnect://{PUB}?relay=wss://r.example&secret={SECRET}&secret={SECRET}",
    f"nostr+walletconnect://{PUB}?secret={SECRET}",                             # no relay
    f"nostr+walletconnect://{PUB}?relay=ws://r.example&secret={SECRET}",        # not wss
    f"nostr+walletconnect://{PUB}?relay=https://r.example&secret={SECRET}",
    f"nostr+walletconnect://{PUB}?relay=wss://u:p@r.example&secret={SECRET}",
    f"nostr+walletconnect://{PUB}?relay=wss://r.example%20x&secret={SECRET}",
    f"nostr+walletconnect://{'00' * 32}?relay=wss://r.example&secret={SECRET}",  # not a key
    f"nostr+walletconnect://{PUB[:-2]}?relay=wss://r.example&secret={SECRET}",
    f"nostr+walletconnect://{PUB}?relay=wss://r.example&secret={SECRET}​",
    "nostr+walletconnect://" + "a" * 5000,
])
def test_bad_strings_are_refused_without_echoing_the_secret(uri):
    with pytest.raises(NostrError) as exc:
        nostr.parse_nwc_uri(uri)
    assert SECRET not in str(exc.value)


@pytest.mark.parametrize("url,ok", [("wss://relay.getalby.com/v1", True),
                                    ("wss://192.168.1.5:4848", True),   # the user's own LAN relay
                                    ("wss://[::1]:7000/x", True),
                                    ("ws://relay.example", False),
                                    ("wss://", False),
                                    ("wss://a.example#frag", False),
                                    ("wss://a.example:99999", False),
                                    ("wss://a.example/\x00", False)])
def test_relay_urls(url, ok):
    assert nostr.relay_url_ok(url) is ok


def test_spotting_a_connection_string_anywhere():
    assert nostr.looks_like_nwc_uri(f"x NOSTR+WALLETCONNECT://{PUB}")
    assert nostr.looks_like_nwc_uri("nostrwalletconnect:abc")
    assert not nostr.looks_like_nwc_uri("https://getalby.com")
