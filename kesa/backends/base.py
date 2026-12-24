"""The one interface the core depends on.

A backend orchestrates sends FROM the user's own wallet. It never receives
funds; it holds the rail's credential, which can spend. Every rail (Blink and
NWC now; phoenixd / LND / CLN later) implements:

    resolve(address)        -> ResolveResult   validate an address, no sats sent
    prepare(address, amt)   -> PreparedPayment fetch the invoice (hash), no sats sent
    pay_prepared(prepared)  -> PayResult        pay that invoice once, classified
    pay(address, amt, memo) -> PayResult        prepare + pay_prepared
    status(payment_hash)    -> WalletStatus     look up a past payment (read-only)
    balance()               -> Optional[int]    spendable sats, or None if unreadable

`resolve` is backend-agnostic LUD-16 and lives here so every rail inherits it —
a Lightning address is a Lightning address whatever pays it. Also provided here:
a public-host guard (no loopback / private / link-local targets) so resolving an
arbitrary address from a CSV can never be turned into a request against something
on the operator's own network.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import ssl
import threading
import time
import unicodedata
import zlib
from abc import ABC, abstractmethod
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import TYPE_CHECKING, Dict, Iterable, Optional, Tuple
from urllib.parse import quote, urljoin, urlsplit

import certifi
import httpcore
import httpx

from ..models import (Outcome, PayResult, PreparedPayment, ResolveResult,
                      WalletStatus)

if TYPE_CHECKING:
    from ..config import Config

# LUD-16 default limits, in case a server omits them.
_DEFAULT_MIN_MSAT = 1_000          # 1 sat
_DEFAULT_MAX_MSAT = 1_000_000_000  # 1,000,000 sats


# How long an address lookup (a row's, just before its invoice, or the app's
# Check addresses') is reused for that address's invoice request, so a run asks each payee's server once per row
# instead of twice. Only a successful lookup is reused. Every check on the
# invoice itself (its server is public, https on every hop, its amount exact,
# its hash not already used) still runs on each fetch; the lookup only names
# where to ask and the limits the payee's server states.
RESOLVE_REUSE_SECONDS = 300.0

# A lookup with the ``time.monotonic()`` it was made at.
Lookup = Tuple[float, ResolveResult]


def lookup_is_fresh(at: float, now: Optional[float] = None) -> bool:
    """True while a lookup made at ``at`` (monotonic) is under
    ``RESOLVE_REUSE_SECONDS`` old. The age is always counted from the lookup
    itself: reusing an answer never restarts its clock."""
    now = time.monotonic() if now is None else now
    return 0 <= now - at < RESOLVE_REUSE_SECONDS


# Most addresses the app keeps checked lookups for (one entry per address).
MAX_CHECKED_LOOKUPS = 5000
# A longer callback is never kept or reused (it is looked up again), so the
# kept lookups stay small whatever a payee's server answers.
MAX_REUSED_CALLBACK_CHARS = 2048


def _reusable(res: object) -> bool:
    return (isinstance(res, ResolveResult) and res.ok is True
            and isinstance(res.callback, str) and bool(res.callback)
            and len(res.callback) <= MAX_REUSED_CALLBACK_CHARS)


class CheckedLookups:
    """The app's (``kesa serve``) successful Check addresses lookups, kept so
    the send that usually follows asks each payee's server once per row, not
    twice. In this process's memory only: never written to disk and never
    taken from a form, so a posted page can't name a callback. Keyed by the
    exact address string (a server may treat "Alice@" and "alice@" as two
    payees); an entry is handed out only while the ORIGINAL lookup is under
    ``RESOLVE_REUSE_SECONDS`` old - by the monotonic clock AND the wall
    clock, so a lookup kept across a sleep or hibernate the monotonic clock
    may not count is still refused. One check feeds at most one send: the send
    takes its rows' lookups out (``fresh_for(..., take=True)``), so a resume
    or a later send looks up afresh, as a payee may have broken since.
    Thread-safe (the app serves requests on threads); bounded to
    ``max_entries``, oldest dropped first."""

    def __init__(self, max_entries: int = MAX_CHECKED_LOOKUPS):
        self._lock = threading.Lock()
        # address -> (monotonic time of the lookup, its wall time, lookup)
        self._entries: Dict[str, Tuple[float, float, ResolveResult]] = {}
        self._max = max(0, int(max_entries))

    def record(self, looked_up: Iterable[str], found: Dict[str, Lookup]) -> None:
        """Keep one check's answers. ``looked_up``: every address the check
        asked about (a failed one drops any earlier success for it);
        ``found``: the check backend's successful lookups with their times.
        Only an address in ``looked_up`` is kept, and only a success. Every
        address in ``looked_up`` loses what was kept for it first, including a
        spelling the plan answered from another's lookup (a case twin): it is
        then simply looked up again at send time."""
        asked = {a for a in looked_up if isinstance(a, str)}
        now, wall = time.monotonic(), time.time()
        with self._lock:
            for address in asked:
                self._entries.pop(address, None)
            for address, hit in found.items():
                if address not in asked:
                    continue
                try:
                    at, res = hit
                    at = float(at)
                except (TypeError, ValueError):
                    continue
                if _reusable(res) and lookup_is_fresh(at, now):
                    self._entries[address] = (at, wall - (now - at), replace(res))
            self._prune(now)

    def forget(self, addresses: Iterable[str]) -> None:
        """Drop any kept lookup of ``addresses`` (a check that could not run)."""
        with self._lock:
            for address in addresses:
                self._entries.pop(address, None)

    def fresh_for(self, addresses: Iterable[str], *, take: bool = False
                  ) -> Dict[str, Lookup]:
        """Copies of the kept lookups of ``addresses`` (exact strings) that are
        still fresh; an address with none is simply absent (look it up).
        ``take`` (the send) also removes them, so each is used by one send."""
        now = time.monotonic()
        out: Dict[str, Lookup] = {}
        with self._lock:
            self._prune(now)
            for address in set(addresses):
                hit = (self._entries.pop(address, None) if take
                       else self._entries.get(address))
                if hit is not None:
                    out[address] = (hit[0], replace(hit[2]))
        return out

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def _prune(self, now: float) -> None:
        wall = time.time()
        for address in [a for a, (at, at_wall, _r) in self._entries.items()
                        if not (lookup_is_fresh(at, now)
                                and lookup_is_fresh(at_wall, wall))]:
            del self._entries[address]
        extra = len(self._entries) - self._max
        if extra > 0:
            oldest = sorted(self._entries, key=lambda a: self._entries[a][0])[:extra]
            for address in oldest:
                del self._entries[address]

_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
# IPv6 ranges Python's is_global lets through that are never a payee's server:
# deprecated site-local, all of the reserved ::/8 (IPv4-compatible ::a.b.c.d,
# which some stacks route to that IPv4 address, and SIIT ::ffff:0:a.b.c.d among
# them; an IPv4-mapped address is read as IPv4 above), and 5f00::/8 (SRv6).
_NEVER_PUBLIC_V6 = tuple(ipaddress.ip_network(n) for n in (
    "fec0::/10", "::/8", "5f00::/8"))


def _ip_is_public(ip: str) -> bool:
    """True only for a globally routable unicast address (not private, loopback,
    link-local, carrier-grade NAT 100.64/10, reserved or multicast)."""
    try:
        addr = ipaddress.ip_address(str(ip).split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif addr in _NAT64_WELL_KNOWN:          # 64:ff9b::/96 embeds an IPv4 address
            addr = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
        elif addr in _NAT64_LOCAL:               # 64:ff9b:1::/48: local use only
            return False
        elif any(addr in net for net in _NEVER_PUBLIC_V6):
            return False
    return addr.is_global and not addr.is_multicast


def _getaddrinfo(hostname: str, timeout: float) -> list:
    """``socket.getaddrinfo`` within ``timeout`` seconds: it has no time limit
    of its own, and a payee runs its own name server. The lookup runs on a
    daemon thread, left behind on a timeout (the system's resolver ends it
    by itself; it holds nothing). Raises OSError on a timeout; any other
    error is the lookup's own."""
    if timeout <= 0:
        raise OSError("no time left for the name lookup")
    box: dict = {}

    def look():
        try:
            box["infos"] = socket.getaddrinfo(hostname, None)
        except BaseException as exc:          # handed back to the caller
            box["error"] = exc

    worker = threading.Thread(target=look, name="kesa-dns", daemon=True)
    worker.start()
    worker.join(max(0.0, timeout))
    if worker.is_alive():
        raise OSError("the name lookup took too long")
    if "error" in box:
        raise box["error"]
    return box["infos"]


def _public_ips(hostname: Optional[str], timeout: Optional[float] = None) -> list:
    """The addresses ``hostname`` resolves to, or [] unless EVERY one is public.
    The lookup counts against the current payee request's deadline."""
    if not hostname:
        return []
    if timeout is None:
        timeout = _deadline() - time.monotonic()
    try:
        infos = _getaddrinfo(hostname, timeout)
    except (OSError, ValueError):     # ValueError: a label over 63 characters, a NUL
        return []
    ips = [info[4][0] for info in infos]
    return ips if ips and all(_ip_is_public(ip) for ip in ips) else []


def callback_url(callback: str, params: Dict[str, object]) -> str:
    """The LNURL callback with ``params`` ADDED to its own query (LUD-06:
    ``<callback><?|&>amount=<milliSatoshi>``), the rest of it left exactly as
    the payee's server gave it.

    A callback may already carry a query that says who is being paid, or a
    token (``.../cb?user=alice``). Dropping it asks the server a different
    question: at best that row fails, at worst the server answers with a
    default account's invoice for the same amount, and every check passes.
    A fragment is never sent, so it is left off."""
    base = callback.partition("#")[0]
    extra = str(httpx.QueryParams(params))
    if "?" not in base:
        return f"{base}?{extra}"
    return base + ("" if base.endswith(("?", "&")) else "&") + extra


def _host_is_public(hostname: Optional[str]) -> bool:
    """True only if the name resolves and EVERY address it resolves to is public."""
    return bool(_public_ips(hostname))


# --------------------------------------------------------------------------- #
# Connections. Nothing from the environment steers them: no proxy variables  #
# or system proxy, no certificate overrides (SSL_CERT_FILE), no TLS key log   #
# (SSLKEYLOGFILE) - the API key travels on one of them.                       #
# --------------------------------------------------------------------------- #
LNURL_MAX_BYTES = 512 * 1024       # a payee server's whole answer
LNURL_DEADLINE = 20.0              # seconds for one whole request, start to end
LNURL_MAX_IPS = 4                  # addresses of one name tried, at most
LNURL_MIN_CONNECT = 3.5            # seconds each try gets at least (a lost SYN is resent at ~3 s)

# When the payee request now being made must be over (time.monotonic()): one
# deadline for its name lookups, connect, TLS, request and answer. Set by
# ``_payee_deadline``.
_request_deadline: ContextVar[Optional[float]] = ContextVar("kesa_payee_deadline",
                                                            default=None)


def _deadline() -> float:
    """The current payee request's deadline, or LNURL_DEADLINE from now."""
    deadline = _request_deadline.get()
    return deadline if deadline is not None else time.monotonic() + LNURL_DEADLINE


@contextmanager
def _payee_deadline():
    """Everything in the block is one request: LNURL_DEADLINE from now, in
    total. Nested, the outer block's deadline holds."""
    if _request_deadline.get() is not None:
        yield
        return
    token = _request_deadline.set(time.monotonic() + LNURL_DEADLINE)
    try:
        yield
    finally:
        _request_deadline.reset(token)


def _tls_context() -> ssl.SSLContext:
    """Certificate checks against certifi's roots, TLS 1.2 or newer. Built by
    hand: ssl.create_default_context would open the SSLKEYLOGFILE file."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)      # verifies certs and hostnames
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_verify_locations(cafile=certifi.where())
    return ctx


class _DeadlineStream(httpcore.NetworkStream):
    """A connection on which every request must finish by its deadline (the
    one it was written under, ``_deadline``): the TLS handshake and reads of
    the status line, headers and body all count, so a server can't trickle
    them out for hours."""

    def __init__(self, stream):
        self._stream = stream
        self._deadline = _deadline()

    def _left(self, timeout):
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise httpcore.ReadTimeout("the answer took too long")
        return left if timeout is None else min(timeout, left)

    def read(self, max_bytes, timeout=None):
        return self._stream.read(max_bytes, self._left(timeout))

    def write(self, buffer, timeout=None):
        self._deadline = _deadline()                # a new request
        self._stream.write(buffer, self._left(timeout))

    def close(self):
        self._stream.close()

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return _DeadlineStream(self._stream.start_tls(ssl_context, server_hostname,
                                                      self._left(timeout)))

    def get_extra_info(self, info):
        return self._stream.get_extra_info(info)


class _PublicOnlyNetwork(httpcore.SyncBackend):
    """Connects only to a public address, and to the very address it checked,
    so a name can't pass the check and then point somewhere local (DNS
    rebinding). The first LNURL_MAX_IPS checked addresses are tried in turn,
    all within one deadline (``timeout`` or the request's own, whichever
    ends first, name lookup included), so a name with many unreachable
    addresses can't stretch one connect. IPv6 and IPv4 addresses take turns,
    and each try gets an equal share of the time still left (at least
    LNURL_MIN_CONNECT), so one dead address or family (a broken IPv6 route)
    doesn't use up the others' time. TLS still verifies the certificate
    against the name."""

    def connect_tcp(self, host, port, timeout=None, local_address=None,
                    socket_options=None):
        deadline = _deadline()
        if timeout is not None:
            deadline = min(deadline, time.monotonic() + timeout)
        ips = _public_ips(host, deadline - time.monotonic())
        if not ips:
            if time.monotonic() >= deadline:
                raise httpcore.ConnectTimeout(f"{host} took too long to look up")
            raise httpcore.ConnectError(f"{host} is not a public host")
        last = None
        tries = _alternate_families(list(dict.fromkeys(ips)))[:LNURL_MAX_IPS]
        for n, ip in enumerate(tries):
            left = deadline - time.monotonic()
            if left <= 0:
                break
            share = min(left, max(left / (len(tries) - n), LNURL_MIN_CONNECT))
            try:
                return _DeadlineStream(super().connect_tcp(
                    ip, port, timeout=share,
                    local_address=local_address, socket_options=socket_options))
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        raise last or httpcore.ConnectTimeout(f"{host} took too long to connect")


def _alternate_families(ips: list) -> list:
    """``ips`` with IPv6 and IPv4 taking turns, the resolver's first family
    first, each family in the resolver's order."""
    v6 = [ip for ip in ips if ":" in ip]
    v4 = [ip for ip in ips if ":" not in ip]
    first, second = (v6, v4) if ips and ":" in ips[0] else (v4, v6)
    out = []
    for i in range(max(len(first), len(second))):
        out += first[i:i + 1] + second[i:i + 1]
    return out


class _LimitedStream(httpx.SyncByteStream):
    def __init__(self, stream, deadline: float):
        self._stream = stream
        self._deadline = deadline

    def __iter__(self):
        total = 0
        for chunk in self._stream:
            total += len(chunk)
            if total > LNURL_MAX_BYTES:
                raise httpx.ReadError("the answer is too large")
            if time.monotonic() > self._deadline:
                raise httpx.ReadTimeout("the answer took too long")
            yield chunk

    def close(self):
        self._stream.close()


class _PayeeTransport(httpx.HTTPTransport):
    """For payees' Lightning address servers (anyone can run one): public
    hosts only, a size cap (after decompression too) and time limits."""

    def __init__(self):
        super().__init__(verify=_tls_context(), trust_env=False)
        self._pool.close()
        self._pool = httpcore.ConnectionPool(ssl_context=_tls_context(),
                                             network_backend=_PublicOnlyNetwork(),
                                             max_connections=100,
                                             max_keepalive_connections=20,
                                             keepalive_expiry=5.0)

    def handle_request(self, request):
        with _payee_deadline():
            deadline = _deadline()
            request.headers["Accept-Encoding"] = "gzip, deflate, identity"
            response = super().handle_request(request)
        encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
        if encoding in ("", "identity"):
            response.stream = _LimitedStream(response.stream, deadline)
            return response
        try:
            if encoding not in ("gzip", "x-gzip", "deflate"):
                raise httpx.DecodingError(f"{encoding} answers are not accepted")
            raw = b"".join(_LimitedStream(response.stream, deadline))
        finally:
            response.close()
        # Decoded with a cap, so a small bomb can't expand in memory.
        # gzip; deflate with its zlib header, or raw (servers send both).
        for wbits in ((31,) if "gzip" in encoding else (15, -15)):
            try:
                d = zlib.decompressobj(wbits)
                body = d.decompress(raw, LNURL_MAX_BYTES + 1)
                break
            except zlib.error:
                continue
        else:
            raise httpx.DecodingError("the compressed answer is damaged")
        if len(body) > LNURL_MAX_BYTES or d.unconsumed_tail:
            raise httpx.ReadError("the answer is too large")
        if not d.eof:
            raise httpx.DecodingError("the compressed answer was cut short")
        headers = [(k, v) for k, v in response.headers.raw
                   if k.lower() not in (b"content-encoding", b"content-length",
                                        b"transfer-encoding")]
        return httpx.Response(response.status_code, headers=headers, content=body,
                              request=request, extensions=response.extensions)


# Characters a payee's or relay's text never keeps: control and hidden ones
# become a space; a lone surrogate (a JSON "\ud800"-style escape decodes to
# one), a private-use or an unassigned code point becomes U+FFFD. A lone
# surrogate can't be written as UTF-8 at all: kept, it would stop the run at
# the next results-file write.
_PLAIN_SPACE = frozenset(("Cc", "Cf", "Zl", "Zp"))
_PLAIN_REPLACE = frozenset(("Cs", "Co", "Cn"))


def _plain_char(c: str) -> str:
    cat = unicodedata.category(c)
    if cat in _PLAIN_SPACE:
        return " "
    return "\N{REPLACEMENT CHARACTER}" if cat in _PLAIN_REPLACE else c


def _plain(text: object, limit: int = 200) -> str:
    """Text from a payee's server, safe to show and store: no control or hidden
    characters, nothing that can't be written as UTF-8, whitespace collapsed,
    at most ``limit`` characters. Never raises."""
    try:
        raw = str(text)
    except Exception:
        raw = "(unreadable text)"
    s = "".join(_plain_char(c) for c in raw)
    s = " ".join(s.split())
    return s[:limit] + ("…" if len(s) > limit else "")


# BOLT11 human-readable-part multipliers, in msat per unit digit.
#   none = whole BTC (1e11 msat), m = 1e-3 BTC, u = 1e-6, n = 1e-9, p = 1e-12.
_BOLT11_MSAT_PER_DIGIT = {"": 100_000_000_000, "m": 100_000_000, "u": 100_000, "n": 100}
# Bitcoin's main network only ("bc"): a test network's invoice (tb, tbs, bcrt,
# sb) is refused before the wallet sees it. At most 20 amount digits.
_BOLT11_HRP_RE = re.compile(r"^bc(\d{0,20})([munp]?)$", re.ASCII)


def strip_lightning_prefix(pr: str) -> str:
    """``pr`` without surrounding whitespace or a ``lightning:`` URI prefix."""
    s = (pr or "").strip()
    return s[len("lightning:"):] if s.lower().startswith("lightning:") else s


def bolt11_amount_msat(pr: str) -> Optional[int]:
    """The exact amount (in msat) encoded in a BOLT11 invoice's prefix, or None
    when it has none or it can't be read. A ``lightning:`` prefix is allowed."""
    s = strip_lightning_prefix(pr).lower()
    if not s:
        return None
    sep = s.rfind("1")  # bech32 separator is the LAST '1'
    if sep <= 2 or not s.startswith("ln"):
        return None
    m = _BOLT11_HRP_RE.match(s[2:sep])
    if not m:
        return None
    digits, mult = m.group(1), m.group(2)
    if not digits:
        return None  # a no-amount invoice
    value = int(digits)
    if mult == "p":
        # 1 pico-BTC = 0.1 msat; only whole-msat amounts are representable.
        return value // 10 if value % 10 == 0 else None
    return value * _BOLT11_MSAT_PER_DIGIT[mult]


def bolt11_amount_sats(pr: str):
    """The amount (in whole sats) encoded in a BOLT11 invoice, or None if it
    has none, can't be read, or isn't a whole number of sats."""
    msat = bolt11_amount_msat(pr)
    if msat is None or msat % 1000 != 0:
        return None
    return msat // 1000


# BOLT11 is bech32 (no 90-char limit). Enough of a decoder to read the payment
# hash (tag p) and the expiry (tag x, default 3600 s) from an invoice whose
# checksum verifies. The signature is not checked: these fields are only used
# to LOOK UP a payment later, never to decide whether to pay.
_BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_BECH32_GEN = (0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3)
_BOLT11_DEFAULT_EXPIRY = 3600
_BOLT11_SIG_WORDS = 104          # 65-byte signature = 520 bits
_BOLT11_TS_WORDS = 7             # 35-bit timestamp


def _bech32_polymod(values) -> int:
    chk = 1
    for v in values:
        top = chk >> 25
        chk = ((chk & 0x1ffffff) << 5) ^ v
        for i in range(5):
            if (top >> i) & 1:
                chk ^= _BECH32_GEN[i]
    return chk


def _words_int(words) -> int:
    n = 0
    for w in words:
        n = (n << 5) | w
    return n


def bolt11_fields(pr: str) -> Optional[dict]:
    """``{"payment_hash": hex, "expires_at": epoch secs}`` from a BOLT11
    invoice, or None when it is not a well-formed invoice (bad checksum, no or
    more than one payment hash, more than one expiry). Never raises. Both
    times are the payee's own: callers never take the expiry as the send
    time, nor as proof a payment is over (``held.failed_final_after``)."""
    try:
        if not isinstance(pr, str):
            return None
        s = pr.strip()
        if s.lower().startswith("lightning:"):
            s = s[len("lightning:"):]
        if not s.isascii():
            return None              # bech32 is printable ASCII only
        if s != s.lower() and s != s.upper():
            return None              # bech32 forbids mixed case
        s = s.lower()
        sep = s.rfind("1")
        if sep < 3 or not s.startswith("ln"):
            return None
        hrp, rest = s[:sep], s[sep + 1:]
        if any(not 33 <= ord(c) <= 126 for c in hrp):
            return None
        if any(c not in _BECH32_CHARSET for c in rest):
            return None
        data = [_BECH32_CHARSET.index(c) for c in rest]
        expand = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]
        if _bech32_polymod(expand + data) != 1:
            return None
        words = data[:-6]                                 # drop the checksum
        if len(words) < _BOLT11_TS_WORDS + _BOLT11_SIG_WORDS:
            return None
        timestamp = _words_int(words[:_BOLT11_TS_WORDS])
        tagged = words[_BOLT11_TS_WORDS:-_BOLT11_SIG_WORDS]
        hashes, expiries, i = [], [], 0
        while i < len(tagged):
            if i + 3 > len(tagged):
                return None
            tag, length = tagged[i], tagged[i + 1] * 32 + tagged[i + 2]
            field = tagged[i + 3:i + 3 + length]
            if len(field) != length:
                return None
            if tag == 1 and length == 52:                 # p: payment hash
                bits = _words_int(field) >> 4             # 260 bits -> 256
                hashes.append(f"{bits:064x}")
            elif tag == 6:                                # x: expiry seconds
                expiries.append(_words_int(field))
            i += 3 + length
        if len(hashes) != 1 or len(expiries) > 1:
            # Two expiries: decoders differ on which one counts (some take the
            # first, this loop would take the last), so the wallet and Kesa
            # could each read a different one.
            return None
        expiry = expiries[0] if expiries else _BOLT11_DEFAULT_EXPIRY
        return {"payment_hash": hashes[0], "expires_at": timestamp + expiry}
    except Exception:
        return None


UNREADABLE_INVOICE = "Kesa couldn't read the payee's invoice, so nothing was sent."


class PaymentBackend(ABC):
    """Base class for all rails. Holds the shared LUD-16 resolver."""

    name: str = "base"
    # True only for a rail whose "no such payment" is its complete record (the
    # send would be there, pending or failed, if it had been made): then a
    # person's "It didn't go out" is confirmed at once. Every other rail's
    # "not found" waits (runner._confirm_not_sent).
    not_found_is_final: bool = False

    def __init__(self, config: "Config", client: Optional[httpx.Client] = None):
        self.config = config
        # A caller may inject a client (tests do: it then serves both roles);
        # otherwise we own two: one for the wallet's API, one for payees.
        self._client = client
        self._payee_client = client
        self._owns_client = client is None

    # -- lifecycle ---------------------------------------------------------
    @property
    def client(self) -> httpx.Client:
        """The wallet API's connection (it carries the API key)."""
        if self._client is None:
            self._client = httpx.Client(timeout=30.0, trust_env=False,
                                        verify=_tls_context())
        return self._client

    @property
    def payee_client(self) -> httpx.Client:
        """Payees' Lightning address servers: untrusted, so locked down."""
        if self._payee_client is None:
            self._payee_client = httpx.Client(timeout=10.0, trust_env=False,
                                              transport=_PayeeTransport())
        return self._payee_client

    def close(self) -> None:
        if self._owns_client:
            for c in (self._client, self._payee_client):
                if c is not None:
                    c.close()
            self._client = self._payee_client = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- shared LUD-16 resolve --------------------------------------------
    def resolve(self, address: str) -> ResolveResult:
        """Validate a Lightning address over LUD-16. No sats are sent.

        Returns ResolveResult(ok, detail, min_sats, max_sats). Works for every
        provider (a blink.sv address is just another LUD-16 host). Refuses any
        hop whose host is not publicly routable. A success is remembered for
        ``resolve_to_bolt11``; a failure forgets any earlier success.
        """
        res = self._lookup(address)
        recent = self.__dict__.setdefault("_recent_resolves", {})
        if res.ok:
            # Keyed by the exact address: "Alice@" and "alice@" may be two
            # payees to their server, so one never gets the other's callback.
            recent[address] = (time.monotonic(), res)
        else:
            recent.pop(address, None)
        return res

    def _lookup(self, address: str) -> ResolveResult:
        if not address or "@" not in address:
            return ResolveResult(ok=False, detail="not a lightning address")
        user, _, domain = address.rpartition("@")
        if not user or not domain:
            return ResolveResult(ok=False, detail="malformed address")

        url = f"https://{domain}/.well-known/lnurlp/{quote(user, safe='')}"
        resp = self._safe_get(url)
        if resp is None:
            return ResolveResult(ok=False, detail="host not allowed / unreachable")
        if resp.status_code != 200:
            return ResolveResult(ok=False, detail=f"http {resp.status_code}")
        try:
            data = resp.json()
        except (ValueError, RecursionError):  # RecursionError: nested too deep
            return ResolveResult(ok=False, detail="invalid LNURL response")
        if not isinstance(data, dict):
            return ResolveResult(ok=False, detail="invalid LNURL response")
        if data.get("tag") != "payRequest" or not isinstance(data.get("callback"), str) \
                or not data.get("callback"):
            reason = _plain(data.get("reason") or data.get("status") or "no payRequest", 80)
            return ResolveResult(ok=False, detail=reason)

        min_msat = data.get("minSendable") or _DEFAULT_MIN_MSAT
        max_msat = data.get("maxSendable") or _DEFAULT_MAX_MSAT
        try:
            min_sats = int(min_msat) // 1000
            max_sats = int(max_msat) // 1000
        except (TypeError, ValueError, OverflowError):    # OverflowError: Infinity
            min_sats, max_sats = None, None
        try:
            comment_allowed = int(data.get("commentAllowed") or 0)
        except (TypeError, ValueError, OverflowError):
            comment_allowed = 0
        return ResolveResult(ok=True, detail="ok", min_sats=min_sats, max_sats=max_sats,
                             callback=data.get("callback"), comment_allowed=comment_allowed)

    def _recent_resolve(self, address: str) -> Optional[ResolveResult]:
        """This backend's own successful lookup of ``address`` (or one seeded by
        ``seed_lookups``), if it is under ``RESOLVE_REUSE_SECONDS`` old; else
        None (look it up again)."""
        hit = self.__dict__.get("_recent_resolves", {}).get(address)
        if hit is None:
            return None
        at, res = hit
        if not lookup_is_fresh(at):
            return None
        return res

    def reusable_lookup(self, address: str) -> Optional[ResolveResult]:
        """A fresh successful lookup of exactly ``address`` this backend holds,
        or None. A row's lookup uses it in place of ``resolve`` (see
        ``seed_lookups``)."""
        return self._recent_resolve(address)

    def recent_lookups(self) -> Dict[str, Lookup]:
        """A copy of this backend's successful lookups, each with the monotonic
        time it was made (the app keeps its address check's, CheckedLookups)."""
        return dict(self.__dict__.get("_recent_resolves", {}))

    def seed_lookups(self, lookups: Dict[str, Lookup]) -> None:
        """Take lookups made moments ago by the app's address check (from its
        own memory, CheckedLookups, never a form), each keeping the time it was
        ORIGINALLY made, so it is reused only while that is under
        ``RESOLVE_REUSE_SECONDS`` old. A lookup this backend made itself is
        never replaced. Every check on the invoice still runs on each fetch."""
        recent = self.__dict__.setdefault("_recent_resolves", {})
        for address, hit in (lookups or {}).items():
            try:
                at, res = hit
                at = float(at)
            except (TypeError, ValueError):
                continue
            if (isinstance(address, str) and address not in recent
                    and _reusable(res) and lookup_is_fresh(at)):
                recent[address] = (at, replace(res))

    def _safe_get(self, url: str, max_hops: int = 3) -> Optional[httpx.Response]:
        """GET following at most max_hops redirects, refusing non-public hosts.

        ``url`` is requested exactly as given, its query included (never with
        httpx's ``params=``, which REPLACES a URL's own query).
        """
        # One deadline (LNURL_DEADLINE) for the whole fetch: every hop, and
        # each hop's name lookup too.
        with _payee_deadline():
            for hop in range(max_hops + 1):
                parts = urlsplit(url)
                # https on every hop (LUD-06/16): over plain http anyone on the
                # path could swap in their own invoice for the same amount.
                if parts.scheme != "https" or not _host_is_public(parts.hostname):
                    return None
                try:
                    r = self.payee_client.request("GET", url, follow_redirects=False,
                                                  timeout=10.0)
                except httpx.HTTPError:
                    return None
                if r.is_redirect and r.headers.get("location"):
                    url = urljoin(url, r.headers["location"])
                    continue
                return r
        return None

    # -- shared LNURL -> bolt11 (the open-standard path every rail uses) ----
    def resolve_to_bolt11(self, address: str, amount_sats: int, memo: str = ""):
        """Turn a Lightning address + amount into a bolt11 invoice to pay.

        This is the provider-agnostic core: resolve LUD-16, check the amount is
        in range, fetch an invoice for exactly that amount, and refuse one whose
        amount differs from what we asked for. Every backend pays the bolt11 it
        returns — no rail needs a special "pay an address" call.

        Returns (bolt11, "") on success, or (None, reason) on any failure. Every
        failure here means NOTHING has been sent (a definite FAILURE for the caller).
        """
        # A live run looks the row's address up just before this (or the
        # app's Check addresses did, minutes ago): reuse that answer while it
        # is fresh (``RESOLVE_REUSE_SECONDS``) rather than ask the payee's
        # server again.
        reused = self._recent_resolve(address)
        if reused is not None:
            pr, why = self._invoice_via(reused, amount_sats, memo)
            if not pr:
                # Its callback may have carried a short-lived token: look the
                # address up afresh, once, and ask again.
                self.__dict__.get("_recent_resolves", {}).pop(address, None)
                reused = None
        if reused is None:
            pr, why = self._invoice_via(self.resolve(address), amount_sats, memo)
        if not pr:
            return None, why

        # Pay only an invoice for exactly what this row asks: the wallet pays
        # whatever amount the invoice says, so one whose amount can't be read
        # (none, a fraction of a sat, an odd prefix) is never paid.
        pr = strip_lightning_prefix(pr)
        low = pr.lower()
        # Mainnet: "lnbc", then the amount's digits (or the bech32 "1").
        if low.startswith("ln") and not (low.startswith("lnbc")
                                         and low[4:5] in tuple("0123456789")):
            return None, "the payee's invoice isn't for Bitcoin's main network"
        inv_msat = bolt11_amount_msat(pr)
        if inv_msat is None:
            return None, "the payee's invoice has no amount Kesa can read"
        if inv_msat != amount_sats * 1000:
            shown = (f"{inv_msat // 1000:,}" if inv_msat % 1000 == 0
                     else f"{inv_msat / 1000:,.3f}")
            return None, f"invoice is for {shown} sats, not the requested {amount_sats}"
        return pr, ""

    def _invoice_via(self, r: ResolveResult, amount_sats: int, memo: str):
        """Ask the callback of lookup ``r`` for an invoice: (pr, "") or (None, why)."""
        if not r.ok:
            return None, f"resolve failed: {r.detail}"
        if r.min_sats is not None and amount_sats < r.min_sats:
            return None, f"amount {amount_sats} below min {r.min_sats} sats"
        if r.max_sats is not None and amount_sats > r.max_sats:
            return None, f"amount {amount_sats} above max {r.max_sats} sats"
        if not r.callback:
            return None, "no LNURL callback to fetch an invoice from"
        pr, ferr = self._fetch_invoice(r.callback, amount_sats, memo, r.comment_allowed)
        if not pr:
            return None, f"invoice fetch failed: {ferr}"
        return pr, ""

    def _fetch_invoice(self, callback: str, amount_sats: int, memo: str,
                       comment_allowed: int):
        """GET the LNURL callback for a bolt11. Returns (pr, "") or (None, reason).

        Attaches the memo as a LUD-12 comment where the service allows one.
        """
        params = {"amount": amount_sats * 1000}
        if memo and comment_allowed and comment_allowed > 0:
            params["comment"] = memo[:comment_allowed]
        resp = self._safe_get(callback_url(callback, params))
        if resp is None:
            return None, "callback host not allowed / unreachable"
        if resp.status_code != 200:
            return None, f"callback http {resp.status_code}"
        try:
            data = resp.json()
        except (ValueError, RecursionError):
            return None, "invalid callback response"
        if not isinstance(data, dict):
            return None, "invalid callback response"
        pr = data.get("pr")
        if not pr or not isinstance(pr, str):
            return None, _plain(data.get("reason") or data.get("status")
                                or "no invoice (pr) in callback response")
        return pr, ""

    def prepare(self, address: str, amount_sats: int, memo: str = ""):
        """Fetch the invoice for one payment, BEFORE any money moves.

        Returns (PreparedPayment, "") or (None, reason). A failure means nothing
        was sent (a definite FAILURE for the caller). The payment hash and expiry
        are read from the invoice so the runner can record them with the
        ``sending`` mark. An invoice they can't be read from (not ASCII bech32,
        a bad checksum, no payment hash or more than one, two expiries) is never paid, on
        any rail: its row could never be looked up in the wallet, and the
        checks against an invoice handed out twice need its hash.
        """
        pr, reason = self.resolve_to_bolt11(address, amount_sats, memo)
        if not pr:
            return None, reason
        fields = bolt11_fields(pr)
        if fields is None or pr.strip().lower().startswith("lightning:"):
            # (A second "lightning:" prefix: what was read must be what is sent.)
            return None, UNREADABLE_INVOICE
        return PreparedPayment(bolt11=pr, payment_hash=fields["payment_hash"],
                               expires_at=fields.get("expires_at")), ""

    # -- rail-specific -----------------------------------------------------
    @abstractmethod
    def pay_prepared(self, prepared: PreparedPayment, address: str, amount_sats: int,
                     known_tx_ids: frozenset = frozenset()) -> PayResult:
        """Pay the invoice ``prepare`` fetched, once, classifying the outcome into
        exactly one Outcome. `address`/`amount_sats` are carried for a wallet
        reconcile; `known_tx_ids` is the set of tx ids already recorded, so that
        reconcile can tell our new send from earlier ones."""

    def pay(self, address: str, amount_sats: int, memo: str = "",
            known_tx_ids: frozenset = frozenset()) -> PayResult:
        """Pay `amount_sats` to `address` from the user's wallet, once
        (``prepare`` then ``pay_prepared``). The runner calls the two halves
        itself, so it can record the payment hash in between."""
        prepared, reason = self.prepare(address, amount_sats, memo)
        if prepared is None:
            return PayResult(outcome=Outcome.FAILURE, error=reason)
        return self.pay_prepared(prepared, address, amount_sats, known_tx_ids)

    @abstractmethod
    def balance(self) -> Optional[int]:
        """Spendable balance in sats, or None if it cannot be read (fail closed)."""

    def status(self, payment_hash: str, amount_sats: Optional[int] = None) -> WalletStatus:
        """What the wallet says about the payment with ``payment_hash``. Read-only.
        A rail that cannot look payments up says UNKNOWN (the row stays held)."""
        return WalletStatus(outcome=Outcome.UNKNOWN, detail="this wallet can't be asked",
                            cannot_check=True)
