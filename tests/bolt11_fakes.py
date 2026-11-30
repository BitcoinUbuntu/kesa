"""A tiny BOLT11 encoder for tests: a valid bech32 checksum and payment hash,
a dummy signature (Kesa never checks it). Kesa pays only an invoice it can
read, so a test that pays one needs a well-formed invoice."""

from __future__ import annotations

_CS = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_GEN = (0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3)


def _polymod(values):
    chk = 1
    for v in values:
        top = chk >> 25
        chk = ((chk & 0x1ffffff) << 5) ^ v
        for i in range(5):
            if (top >> i) & 1:
                chk ^= _GEN[i]
    return chk


def _int_words(n, count=None):
    out = []
    while n:
        out.append(n & 31)
        n >>= 5
    out = out[::-1] or [0]
    if count is not None:
        out = [0] * (count - len(out)) + out
    return out


def _field(tag, words):
    return [tag, len(words) // 32, len(words) % 32] + words


def _hash_words(hex_hash):
    return _int_words(int(hex_hash, 16) << 4, 52)


def make_invoice(payment_hash, *, timestamp=1_700_000_000, expiry=None,
                 hrp="lnbc210n", extra_hash=None):
    words = _int_words(timestamp, 7)
    if payment_hash:
        words += _field(1, _hash_words(payment_hash))
    if extra_hash:
        words += _field(1, _hash_words(extra_hash))
    words += _field(13, [1, 2, 3])            # a description, ignored
    for x in (expiry if isinstance(expiry, (list, tuple)) else
              [] if expiry is None else [expiry]):       # a list: one x tag each
        words += _field(6, _int_words(x))
    words += [0] * 104                        # dummy signature
    expand = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]
    pm = _polymod(expand + words + [0] * 6) ^ 1
    chk = [(pm >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(_CS[w] for w in words + chk)
