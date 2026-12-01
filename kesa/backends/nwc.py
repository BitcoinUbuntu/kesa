"""Nostr Wallet Connect (NIP-47) backend.

One connection string reaches many wallets (Alby Hub, Coinos, Primal, LNbits,
Zeus ...). Kesa signs a request with the connection's secret, encrypts it for
the wallet (NIP-44 v2; NIP-04 only for a wallet that offers nothing newer) and
publishes it to the relay the connection string names. The wallet answers the
same way. The relay only passes sealed messages along: it can drop, delay or
replay them, never read or forge them.

The pay path is the same open-standard one as every rail: the core resolves the
Lightning address to a bolt11 (``prepare``) and the runner records its payment
hash BEFORE ``pay_prepared`` publishes ONE ``pay_invoice`` request for it.

Outcomes (the rules that do not bend):

  * SUCCESS  - the wallet's signed reply carries a preimage whose sha256 is the
               invoice's payment hash: proof the invoice was paid. Nothing else
               counts as paid.
  * FAILURE  - the request was never published (the relay could not be reached
               or would not take the subscription first), or the wallet refused
               it with a code that means it did not try to pay:
                 INSUFFICIENT_BALANCE  QUOTA_EXCEEDED  RATE_LIMITED  RESTRICTED
                 UNAUTHORIZED  NOT_IMPLEMENTED  UNSUPPORTED_ENCRYPTION
               or PAYMENT_FAILED *and* ``lookup_invoice`` then says "failed".
  * UNKNOWN  - everything else: no reply in time, the relay dropped or refused
               the request after it was sent, a reply that can't be read or
               doesn't prove payment, PAYMENT_FAILED the wallet can't (or won't)
               confirm as failed, INTERNAL, OTHER, NOT_FOUND or any code this
               version doesn't know. Before saying UNKNOWN, ``lookup_invoice``
               is asked (read-only); a settled answer with the right preimage
               is SUCCESS. Nothing else is.

A ``pay_invoice`` request is published once. If the relay drops while Kesa
waits, Kesa reconnects and listens again for the reply to THAT request; it
never publishes another. (Before the publish, a connection the relay closed
while it sat idle is replaced by a fresh one: nothing has gone out yet.) Each
request carries an ``expiration`` tag, so a relay that delivers it late can't
have it paid much later, and Kesa refuses to send
while this computer's clock is far from the wallet's. Replies are matched to
the request by its id (the ``e`` tag), signed by the wallet's key, and read
once: a duplicate or a stale reply is ignored.

The connection string holds the secret that signs. It is only ever in memory
(from the encrypted key file) and is never logged or shown.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

from ..held import failed_final_after, when_words
from ..models import NO_ANSWER_MARK, Outcome, PayResult, WalletStatus
from .base import PaymentBackend, _plain
from .nostr import (NostrError, nip04_decrypt, nip04_encrypt, nip44_conversation_key,
                    nip44_decrypt, nip44_encrypt, parse_nwc_uri, sign_event, tag_values,
                    verify_event)
from .relay import RelayConnection, RelayError, RelayRefused

log = logging.getLogger("kesa.nwc")

KIND_INFO = 13194
KIND_REQUEST = 23194
KIND_RESPONSE = 23195

# What Kesa needs from a connection, and what makes it much safer.
NEEDED_METHODS = ("pay_invoice", "get_balance")
# A reply signed by the wallet whose content can't be decrypted.
_UNREADABLE = "the wallet's answer couldn't be read"
_METHOD_WORDS = {"pay_invoice": "pay invoices", "get_balance": "read its balance",
                 "lookup_invoice": "look payments up"}
NO_LOOKUP_WARNING = ("This connection can't look payments up, so an unclear payment "
                     "has to be checked in your wallet by hand.")

# Wallet error codes that mean it refused BEFORE trying to pay: nothing moved.
REFUSED_BEFORE_SEND = {
    "INSUFFICIENT_BALANCE": "Not enough balance – top up and resume.",
    "QUOTA_EXCEEDED": "The connection's budget is used up – raise it in your wallet, "
                      "then resume.",
    "RATE_LIMITED": "The wallet asked Kesa to slow down – resume in a minute.",
    "RESTRICTED": "This connection isn't allowed to send payments – check its "
                  "permissions in your wallet.",
    "UNAUTHORIZED": "The wallet doesn't recognise this connection – connect again in "
                    "Settings.",
    "NOT_IMPLEMENTED": "This wallet can't pay invoices over NWC.",
    "UNSUPPORTED_ENCRYPTION": "The wallet refused Kesa's encryption.",
}

PENDING = "Still pending in the wallet."
NO_ANSWER_IN_TIME = "no answer from the wallet in time"
# A lookup the wallet got but never answered (some wallets don't answer
# lookups at all): asked once, not twice. The row just stays held: never a
# resend.
NO_LOOKUP_ANSWER = f"Your wallet {NO_ANSWER_MARK}."
# Some NWC wallets can only look up invoices they issued, not payments they
# made, so "not found" is never proof that nothing went out.
NOT_FOUND_WORDS = ("Your wallet has no record of this payment. That doesn't prove it "
                   "wasn't paid: check your wallet's history.")
# Refusals after which nothing more is sent in this run (the rest would be
# refused too). RATE_LIMITED only slows the next request down.
_STOP_CODES = frozenset(REFUSED_BEFORE_SEND) - {"RATE_LIMITED"}
# Refusals a second copy of a request can draw while the first copy is paying
# (its budget or balance used, or "too fast"): never final on "no record"
# alone.
_RACE_CODES = frozenset({"QUOTA_EXCEEDED", "INSUFFICIENT_BALANCE", "RATE_LIMITED"})

# A settled payment dated this long before our send started is not our send.
_SEND_TIME_SLACK_SECONDS = 300


class NwcError(Exception):
    """A connection problem, in plain words. Never carries a secret."""


@dataclass
class _Reply:
    """What came back for one request.

    kind: "result" | "error" (the wallet answered) |
          "not_sent" (the request never left: safe) |
          "no_reply" (sent, then nothing usable came back) |
          "garbled"  (a reply signed by the wallet that can't be read)."""

    kind: str
    result: Optional[dict] = None
    code: str = ""
    message: str = ""
    detail: str = ""
    created_at: Optional[int] = None


def _env_float(name: str, default: float, low: float, high: float) -> float:
    """An environment timing, kept to a sane finite range (nan, inf, negatives
    and junk fall back to the default)."""
    try:
        value = float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default
    if value != value or not low <= value <= high:
        return default
    return value


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _msat(value) -> Optional[int]:
    """A non-negative whole number of msat, or None."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _hex64(value) -> str:
    s = value.lower() if isinstance(value, str) else ""
    return s if len(s) == 64 and all(c in "0123456789abcdef" for c in s) else ""


def preimage_matches(preimage, payment_hash: str) -> bool:
    """True when ``preimage`` (hex) hashes to ``payment_hash``: proof of payment."""
    p = _hex64(preimage)
    return bool(p) and hashlib.sha256(bytes.fromhex(p)).hexdigest() == payment_hash.lower()


class NwcBackend(PaymentBackend):
    name = "nwc"
    label = "your wallet"

    def __init__(self, config, client=None, *,
                 relay_factory: Optional[Callable[[str], object]] = None,
                 clock=None):
        super().__init__(config, client)
        uri = getattr(config, "nwc_uri", None)
        # A backend with no connection still resolves addresses (the review's
        # address check builds one without unlocking anything).
        self.conn = parse_nwc_uri(uri) if uri else None
        self.pay_timeout = _env_float("KESA_NWC_PAY_TIMEOUT", 90.0, 5.0, 600.0)
        self.request_timeout = 20.0
        self.subscribe_timeout = 10.0
        self.expiry_seconds = 60          # the request's expiration tag
        self.max_clock_skew = 30.0        # seconds between this computer and the wallet
        self.lookup_delay = _env_float("KESA_NWC_LOOKUP_DELAY", 10.0, 0.0, 60.0)
        self.lookup_tries = 3
        # After a refusal, how long to keep listening for another answer to the
        # same request (a relay may have delivered it twice: one copy refused,
        # the other paying).
        self.refusal_grace = 8.0
        # When the wallet says "slow down": the pause before the next request,
        # doubling up to the cap while it keeps saying so.
        self.rate_pause_start, self.rate_pause_cap = 5.0, 60.0
        self._rate_pause = 0.0
        # A definite refusal (budget, balance, permission) stops this backend
        # sending more in its run: the rest would be refused too.
        self.stopped_reason = ""
        self._lookup_covers: Optional[bool] = None
        self._paid_here: list = []        # (hash, sats) paid with proof by this backend
        self._relay_factory = relay_factory or RelayConnection
        # Injectable for tests: wall clock (event times), monotonic (deadlines), sleep.
        self._time = getattr(clock, "time", time.time)
        self._monotonic = getattr(clock, "monotonic", time.monotonic)
        self._sleep = getattr(clock, "sleep", time.sleep)
        self._relay = None
        # A connection left idle this long (seconds) is replaced before its
        # next use. Between requests nothing reads the socket, so the relay's
        # pings go unanswered and it closes the connection without Kesa
        # noticing until then (relay.coinos.io: after 75-90 s, measured 1 Dec
        # 2026; other relays and proxies may be quicker).
        self.idle_reopen = 45.0
        # The first subscription on a reused connection: a live relay
        # confirms in well under a second, so a silent (half-open) one is
        # given up on quickly and the request goes out on a fresh connection.
        self.reused_subscribe_timeout = 3.0
        # A FRESH connection that fails before the publish (the websocket
        # handshake stalled, or the subscription wasn't confirmed; not a
        # relay that said no) gets one more try on another new connection
        # after this pause (seconds): relay.coinos.io stalled one handshake in
        # a 210-payment run on 1 Dec 2026 and the next row's connection was
        # fine. Only when the first fresh try gave up within
        # ``fresh_retry_within`` seconds of starting, and, for a request with
        # an expiration, only while at least ``fresh_retry_min_left`` seconds
        # remain before its publish-by time (see ``_publish_by``); the second
        # try's subscription never waits past that time.
        self.fresh_retry_pause = 1.5
        self.fresh_retry_within = 15.0
        self.fresh_retry_min_left = 5.0
        # Kept clear of a request's expiration when publishing it, on top of
        # the largest clock difference Kesa accepts (``max_clock_skew``).
        self.publish_margin = 5.0
        self._idle_since = 0.0
        self._lock = threading.RLock()
        self._ck: Optional[bytes] = None
        self._ready = False
        self.encryption = ""
        self.methods: frozenset = frozenset()
        self.network = ""
        self.warnings: list = []
        self.clock_skew: Optional[float] = None
        self.budget_sats: Optional[int] = None     # what the connection may still spend
        self.ignored_events = 0                    # bad or foreign events seen (tests)
        self.last_error = ""

    # -- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        with self._lock:
            relay, self._relay = self._relay, None
            if relay is not None:
                try:
                    relay.close()
                except Exception:
                    pass
        super().close()

    @property
    def wallet_identity(self) -> str:
        """The wallet this sends from, and through which connection (hashed
        before it is recorded). The wallet service's key alone may be shared
        by every account on a custodial service, so the connection's own key
        is part of it: a different connection counts as a different wallet."""
        if self.conn is None:
            return ""
        return f"{self.conn.wallet_pubkey}:{self.conn.client_pubkey}"

    def set_evidence(self, records, earlier) -> None:
        """The runner's rows for this run (updated as they are paid) and a few
        paid rows from earlier payouts: what ``lookup_covers_payments`` may
        check this wallet's lookup against. Read only."""
        self._evidence_rows = (records, earlier)

    def _evidence(self) -> list:
        records, earlier = getattr(self, "_evidence_rows", ([], []))
        return list(records or []) + list(earlier or [])

    @property
    def relay_host(self) -> str:
        if self.conn is None:
            return ""
        from urllib.parse import urlsplit
        return urlsplit(self.conn.relay).hostname or ""

    def _open(self):
        if self._relay is not None and not getattr(self._relay, "closed", False):
            return self._relay
        self._relay = None
        relay = self._relay_factory(self.conn.relay)
        try:
            relay.open()
        except BaseException:
            try:
                relay.close()               # a half-made connection is not kept
            except Exception:
                pass
            raise
        self._relay = relay
        return relay

    def _publish_by(self, event: dict) -> Optional[float]:
        """For a request with an expiration: the monotonic time by which it
        must be published for the wallet to still take it, even when the
        wallet's clock is ahead by as much as Kesa accepts. None otherwise."""
        exp = tag_values(event, "expiration")
        try:
            left = int(exp[0]) - self._time() if exp else None
        except (ValueError, TypeError):
            return None
        if left is None:
            return None
        return self._monotonic() + left - self.max_clock_skew - self.publish_margin

    def _open_subscribed(self, sub: str, filt: dict, *, publish_by: Optional[float] = None,
                         fresh_retry: bool = True):
        """The relay connection with ``sub`` confirmed on it: (relay, the
        events it sent first). Nothing is published here.

        A relay closes a connection that sits idle (relay.coinos.io did
        within the 2-minute wait between payments of a long run), and Kesa
        only learns of it on its next use. So a connection idle longer than
        ``idle_reopen`` is replaced before use, and if a REUSED connection
        still fails here it is dropped and this is tried on a fresh one. A
        fresh connection that fails without being refused (a stalled
        handshake, an unconfirmed subscription) is closed and, after a short
        pause, tried once more on another new one (``fresh_retry``; see
        ``fresh_retry_within``). That second try is only made while there is
        time before ``publish_by``, and its subscription never waits past it.
        All of this happens before anything is published, so none of it can
        send a request twice. Raises what the last fresh connection raised
        (RelayError or another error); the caller treats it as "not sent"."""
        started = self._monotonic()
        reused = self._relay is not None and not getattr(self._relay, "closed", False)
        if reused and self._monotonic() - self._idle_since > self.idle_reopen:
            self._drop()
            reused = False
        if reused:
            try:
                relay = self._relay
                return relay, self._subscribe(relay, sub, filt,
                                              timeout=self.reused_subscribe_timeout)
            except RelayError as exc:
                self._drop()
                # RelayError messages are Kesa's own words (a relay's reason
                # is cleaned and cut short): never a secret.
                log.info("The relay connection had gone stale (%s); opening a fresh one.",
                         str(exc).rstrip("."))
        try:
            relay = self._open()
            return relay, self._subscribe(relay, sub, filt)
        except Exception as exc:
            self._drop()
            now = self._monotonic()
            if (not fresh_retry or isinstance(exc, RelayRefused)
                    or now - started > self.fresh_retry_within
                    or (publish_by is not None and publish_by - now - self.fresh_retry_pause
                        < self.fresh_retry_min_left)):
                raise
            # Kesa's own words or an exception's type: never a secret.
            why = str(exc).rstrip(".") if isinstance(exc, RelayError) else type(exc).__name__
            log.info("A new relay connection failed (%s); trying once more.", why)
        self._sleep(self.fresh_retry_pause)
        relay = self._open()
        timeout = None
        if publish_by is not None:
            timeout = min(self.subscribe_timeout, publish_by - self._monotonic())
            if timeout <= 0:
                raise RelayError("The relay took too long to answer.")
        return relay, self._subscribe(relay, sub, filt, timeout=timeout)

    def _drop(self) -> None:
        relay, self._relay = self._relay, None
        if relay is not None:
            try:
                relay.close()
            except Exception:
                pass

    # -- sealing -----------------------------------------------------------
    def _seal(self, text: str) -> str:
        if self.encryption == "nip04":
            return nip04_encrypt(text, self.conn.secret, bytes.fromhex(self.conn.wallet_pubkey))
        if self._ck is None:
            self._ck = nip44_conversation_key(self.conn.secret,
                                              bytes.fromhex(self.conn.wallet_pubkey))
        return nip44_encrypt(text, self._ck)

    def _unseal(self, content: str) -> str:
        if self.encryption == "nip04":
            return nip04_decrypt(content, self.conn.secret, bytes.fromhex(self.conn.wallet_pubkey))
        if self._ck is None:
            self._ck = nip44_conversation_key(self.conn.secret,
                                              bytes.fromhex(self.conn.wallet_pubkey))
        return nip44_decrypt(content, self._ck)

    def _request_event(self, method: str, params: dict, *, expires: bool = False) -> dict:
        """A signed, sealed request. Only a spending request carries an
        ``expiration`` tag: a read-only one delivered late is harmless, and
        without the tag a wallet whose clock is ahead still answers it, so
        the clock difference can be measured and named before any send."""
        now = int(self._time())
        content = self._seal(json.dumps({"method": method, "params": params},
                                        separators=(",", ":")))
        tags = [["p", self.conn.wallet_pubkey]]
        if self.encryption == "nip44_v2":
            tags.append(["encryption", "nip44_v2"])
        if expires:
            tags.append(["expiration", str(now + int(self.expiry_seconds))])
        return sign_event(self.conn.secret, KIND_REQUEST, tags, content, now)

    # -- relay exchange ----------------------------------------------------
    def _subscribe(self, relay, sub: str, filt: dict, timeout: Optional[float] = None) -> list:
        """REQ, then wait for the relay's EOSE. Returns the events it sent first.
        Raises RelayError when it can't be confirmed (nothing published yet)."""
        relay.send(["REQ", sub, filt])
        deadline = self._monotonic() + (self.subscribe_timeout if timeout is None else timeout)
        early = []
        while True:
            left = deadline - self._monotonic()
            if left <= 0:
                raise RelayError("The relay didn't confirm the subscription.")
            msg = relay.recv(left)
            if msg is None:
                continue
            if msg[0] == "EOSE" and len(msg) >= 2 and msg[1] == sub:
                return early
            if msg[0] == "CLOSED" and len(msg) >= 2 and msg[1] == sub:
                why = _plain(msg[2], 80) if len(msg) > 2 else ""
                raise RelayRefused("The relay refused the subscription"
                                 + (f" ({why})." if why else "."))
            if msg[0] == "EVENT" and len(msg) >= 3 and msg[1] == sub:
                if len(early) < 32:
                    early.append(msg[2])

    def _unsubscribe(self, sub: str) -> None:
        self._idle_since = self._monotonic()  # the connection sits idle from here
        relay = self._relay
        if relay is not None and not getattr(relay, "closed", False):
            try:
                relay.send(["CLOSE", sub])
            except Exception:
                self._drop()

    def _read_reply(self, ev, request_id: str, method: str) -> Optional[_Reply]:
        """The wallet's reply to ``request_id``, or None for anything that is
        not one (unsigned, another author, another request): ignored."""
        if not verify_event(ev):
            self.ignored_events += 1
            return None
        if (ev["pubkey"] != self.conn.wallet_pubkey or ev["kind"] != KIND_RESPONSE
                or request_id not in tag_values(ev, "e")):
            self.ignored_events += 1
            return None
        created = ev["created_at"]
        try:
            data = json.loads(self._unseal(ev["content"]))
        except (NostrError, ValueError):
            return _Reply("garbled", detail=_UNREADABLE, created_at=created)
        if not isinstance(data, dict) or data.get("result_type") != method:
            # Still garbled for every purpose but one: a wallet that can't
            # decrypt a request can't name its method, so its refusal of the
            # encryption is kept in ``code`` for choosing the encryption.
            err = data.get("error") if isinstance(data, dict) else None
            code = ("UNSUPPORTED_ENCRYPTION" if isinstance(err, dict)
                    and _plain(err.get("code") or "", 40).upper() == "UNSUPPORTED_ENCRYPTION"
                    else "")
            return _Reply("garbled", detail="the wallet's answer isn't about this request",
                          code=code, created_at=created)
        error, result = data.get("error"), data.get("result")
        if error is not None and result is not None:
            return _Reply("garbled", detail="the wallet's answer is contradictory",
                          created_at=created)
        if isinstance(error, dict) and error.get("code"):
            return _Reply("error", code=_plain(error.get("code"), 40).upper(),
                          message=_plain(error.get("message") or "", 160), created_at=created)
        if isinstance(result, dict):
            return _Reply("result", result=result, created_at=created)
        return _Reply("garbled", detail="the wallet's answer is empty", created_at=created)

    def _exchange(self, event: dict, method: str, timeout: float, *,
                  grace: float = 0.0, fresh_retry: bool = True) -> _Reply:
        """Subscribe for the reply, publish ``event`` ONCE, wait for the reply.

        Anything that fails before the publish is "not_sent". After it, a drop
        is met by reconnecting and listening again (never by publishing again),
        and any other error ends the wait as "no_reply" (never "not_sent").

        ``grace``: a refusal is not taken as the answer at once. A relay may
        have handed the wallet this request twice; a wallet that doesn't skip
        repeats refuses one copy (its budget already spent by the other) while
        the other copy is still paying. So Kesa keeps listening for ``grace``
        seconds: a payment answer wins, a different answer makes it unclear,
        a repeat of the same refusal changes nothing.

        ``fresh_retry``: whether a failing fresh connection gets one more try
        before the publish (see ``_open_subscribed``)."""
        try:
            return self._exchange_inner(event, method, timeout, grace, fresh_retry)
        except Exception as exc:              # after the publish: it may have gone
            log.error("Relay exchange failed: %s", type(exc).__name__)
            self._drop()
            return _Reply("no_reply", detail="the relay connection failed")

    def _exchange_inner(self, event: dict, method: str, timeout: float,
                        grace: float, fresh_retry: bool = True) -> _Reply:
        rid = event["id"]
        sub = "kesa-" + rid[:16]
        filt = {"kinds": [KIND_RESPONSE], "authors": [self.conn.wallet_pubkey], "#e": [rid]}
        try:
            relay, early = self._open_subscribed(sub, filt, publish_by=self._publish_by(event),
                                                 fresh_retry=fresh_retry)
        except RelayError as exc:
            self._drop()
            return _Reply("not_sent", detail=str(exc).rstrip("."))
        except Exception as exc:
            self._drop()
            return _Reply("not_sent", detail=f"the relay connection failed ({type(exc).__name__})")
        # The wait for the answer starts once the relay is listening for it:
        # the steps before have their own time limits.
        deadline = self._monotonic() + timeout
        try:
            relay.send(["EVENT", event])
        except Exception:
            # It may have gone out: from here on, never "not_sent".
            self._drop()
            relay, early = None, []
        reconnects = 0
        first: Optional[_Reply] = None        # a refusal, waiting out the grace window
        settle_by = 0.0

        def consider(reply: _Reply) -> Optional[_Reply]:
            """The answer to return, or None to keep listening."""
            nonlocal first, settle_by
            if first is None:
                if grace > 0 and reply.kind == "error" and reply.code in REFUSED_BEFORE_SEND:
                    first = reply
                    settle_by = min(deadline, self._monotonic() + grace)
                    return None
                return reply
            if reply.kind == "result":
                return reply                  # the other copy paid: its proof decides
            if reply.kind == "error" and reply.code == first.code:
                return None                   # the same refusal again
            return _Reply("garbled", detail="the wallet answered this request twice, "
                          "differently", created_at=reply.created_at)

        def out_of_time() -> _Reply:
            if first is not None:
                return first
            return _Reply("no_reply", detail=NO_ANSWER_IN_TIME)

        try:
            while True:
                while early:
                    reply = self._read_reply(early.pop(0), rid, method)
                    if reply is not None:
                        answer = consider(reply)
                        if answer is not None:
                            return answer
                left = (settle_by if first is not None else deadline) - self._monotonic()
                if left <= 0:
                    return out_of_time()
                if relay is None:
                    if reconnects >= 2:
                        return first or _Reply("no_reply", detail="the relay connection dropped")
                    reconnects += 1
                    try:
                        relay = self._open()
                        early = self._subscribe(relay, sub, filt)
                    except Exception:
                        self._drop()
                        relay = None
                        if reconnects >= 2:
                            return first or _Reply("no_reply",
                                                   detail="the relay connection dropped")
                    continue
                try:
                    msg = relay.recv(left)
                except RelayError:
                    self._drop()
                    relay = None
                    continue
                if msg is None:
                    continue
                typ = msg[0]
                if typ == "OK" and len(msg) >= 3 and msg[1] == rid and msg[2] is False:
                    why = _plain(msg[3], 80) if len(msg) > 3 else ""
                    return _Reply("no_reply", detail="the relay refused the request"
                                  + (f" ({why})" if why else ""))
                if typ == "CLOSED" and len(msg) >= 2 and msg[1] == sub:
                    self._drop()           # listen again on a fresh connection
                    relay = None
                    continue
                if typ == "EVENT" and len(msg) >= 3 and msg[1] == sub:
                    reply = self._read_reply(msg[2], rid, method)
                    if reply is not None:
                        answer = consider(reply)
                        if answer is not None:
                            return answer
                # NOTICE, AUTH, EOSE, OK true, anything else: not the reply.
        finally:
            self._unsubscribe(sub)

    def _call(self, method: str, params: dict, timeout: Optional[float] = None, *,
              again_if_silent: bool = True) -> _Reply:
        """A read-only request (nothing it does can spend), tried twice.
        ``again_if_silent=False``: not asked again when the wallet got it but
        simply didn't answer in time (only when it never got through). The
        second try is itself a retry, so it gets no extra fresh connection:
        a relay that is down costs three connection tries, not four."""
        reply = _Reply("not_sent", detail="not tried")
        for attempt in (1, 2):
            try:
                event = self._request_event(method, params)
            except NostrError as exc:
                return _Reply("not_sent", detail=str(exc))
            reply = self._exchange(event, method, timeout or self.request_timeout,
                                   fresh_retry=attempt == 1)
            self._note_clock(reply)
            if reply.kind not in ("not_sent", "no_reply"):
                return reply
            if not again_if_silent and reply.detail == NO_ANSWER_IN_TIME:
                return reply
        return reply

    def _note_clock(self, reply: _Reply) -> None:
        if reply.created_at is not None and reply.kind in ("result", "error"):
            self.clock_skew = float(reply.created_at) - self._time()

    def _clock_problem(self) -> str:
        skew = self.clock_skew
        if skew is None or abs(skew) <= self.max_clock_skew:
            return ""
        mins = max(1, round(abs(skew) / 60))
        return (f"This computer's clock is about {mins} minute{'s' if mins != 1 else ''} "
                f"{'behind' if skew > 0 else 'ahead of'} the wallet's. Set it right, then try "
                "again.")

    # -- connecting --------------------------------------------------------
    def _fetch_info(self) -> Optional[dict]:
        """The wallet's info event (kind 13194), or None when the relay has none."""
        sub = "kesa-info"
        try:
            _relay, events = self._open_subscribed(sub, {"kinds": [KIND_INFO],
                                                         "authors": [self.conn.wallet_pubkey],
                                                         "limit": 1})
        finally:
            self._unsubscribe(sub)
        good = [e for e in events if verify_event(e) and e["pubkey"] == self.conn.wallet_pubkey
                and e["kind"] == KIND_INFO]
        return max(good, key=lambda e: e["created_at"]) if good else None

    def _ensure_ready(self) -> None:
        """Learn what the wallet offers (once): its encryption and methods."""
        if self._ready:
            return
        if self.conn is None:
            raise NwcError("No NWC connection is saved. Connect one in Settings.")
        host = self.relay_host
        try:
            info = self._fetch_info()
        except RelayError as exc:
            self._drop()
            raise NwcError(f"Couldn't reach the wallet's relay ({host}): {exc}") from exc
        offered = None
        info_methods = None
        if info is not None:
            # Every value of every encryption tag ("nip44_v2 nip04" is the
            # spec's form; a wallet may also list them as separate values).
            enc_tags = [str(v) for t in info.get("tags") or []
                        if len(t) >= 2 and t[0] == "encryption" for v in t[1:]]
            offered = set(" ".join(enc_tags).split()) if enc_tags else {"nip04"}
            info_methods = set(info["content"].split()[:64])
        # Which encryption to ask in first, and which one may follow.
        #
        # The wallet's signed info event offers NIP-04 and not NIP-44 (no
        # encryption tag means NIP-04, per NIP-47): NIP-04 straight away. Such
        # a wallet (Minibits) can't read a NIP-44 request and so never answers
        # one. A relay can't invent an info event (it is signed by the wallet);
        # at most it can hand over an older one from the same wallet, which for
        # a NIP-04-only wallet changes nothing, and for a wallet that has since
        # added NIP-44 means this connection uses NIP-04. On NIP-04 answers
        # still can't be forged (signed, bound to the request by its id, a
        # payment proven by its preimage); the relay learns message lengths.
        #
        # Otherwise NIP-44 v2 first. NIP-04 follows only when the wallet ITSELF
        # answers that it can't read NIP-44 (UNSUPPORTED_ENCRYPTION, or a
        # signed answer to this request NIP-44 can't decrypt) and its info
        # event, if any, offers NIP-04. An answer that decrypts but is odd is
        # not a reason. Silence never is: a relay that drops messages must not
        # push the connection to NIP-04.
        #
        # Moving up from NIP-04 to NIP-44 takes the same signs from the wallet
        # (never silence: that would only double the wait for a phone wallet
        # that is closed).
        if offered is None or "nip44_v2" in offered:
            first = "nip44_v2"
            then = "nip04" if offered is None or "nip04" in offered else ""
        elif "nip04" in offered:
            first, then = "nip04", "nip44_v2"
        else:
            raise NwcError("This wallet uses an encryption Kesa doesn't support.")
        self.encryption = first
        self._ck = None

        methods = None
        # Asked first, read-only: get_info, or get_balance when the wallet
        # doesn't offer get_info (it is needed anyway).
        probe = ("get_info" if info_methods is None or "get_info" in info_methods
                 else "get_balance")
        reply = self._call(probe, {})

        def cant_read() -> bool:
            """The wallet's own signed sign that the encryption is wrong: an
            answer this one can't decrypt, or UNSUPPORTED_ENCRYPTION (also
            when it can't say which method the request was)."""
            return (reply.kind == "garbled" and reply.detail == _UNREADABLE) or (
                reply.kind in ("error", "garbled") and reply.code == "UNSUPPORTED_ENCRYPTION")

        if then and cant_read():
            self.encryption = then
            self._ck = None
            reply = self._call(probe, {})
        if cant_read():
            raise NwcError("This wallet uses an encryption Kesa doesn't support.")
        if reply.kind == "error" and reply.code == "UNAUTHORIZED":
            raise NwcError(REFUSED_BEFORE_SEND["UNAUTHORIZED"])
        # Said here, plainly, rather than after asking again for the balance.
        if reply.kind == "not_sent":
            raise NwcError(f"Couldn't reach the wallet over {host} ({reply.detail}).")
        if reply.kind == "no_reply":
            why = "" if reply.detail == NO_ANSWER_IN_TIME else f" ({reply.detail})"
            raise NwcError(f"The wallet didn't answer over {host}{why}. Check that it's "
                           "online and the connection is still active.")
        if probe == "get_info":
            if reply.kind == "result":
                found = reply.result.get("methods")
                if isinstance(found, list):
                    methods = {str(m) for m in found[:64] if isinstance(m, str)}
                net = reply.result.get("network")
                self.network = _plain(net, 20) if isinstance(net, str) else ""
        if methods is None:
            methods = info_methods
        if methods is None:
            raise NwcError("The wallet didn't say what it can do. Check that it's online.")
        missing = [m for m in NEEDED_METHODS if m not in methods]
        if missing:
            raise NwcError("This connection can't "
                           + " or ".join(_METHOD_WORDS[m] for m in missing)
                           + ". Make a new one in your wallet that can.")
        self.methods = frozenset(methods)
        self.warnings = [] if "lookup_invoice" in methods else [NO_LOOKUP_WARNING]
        problem = self._clock_problem()
        if problem:
            raise NwcError(problem)
        self._ready = True

    def check_connection(self) -> dict:
        """For Settings: what the wallet offers and its balance. Nothing is sent.
        Raises NwcError with a plain reason when it can't be used."""
        bal = self.balance()
        if bal is None:
            raise NwcError(self.last_error or "Couldn't read the wallet's balance.")
        return {"balance": bal, "budget": self.budget_sats, "warnings": list(self.warnings),
                "network": self.network, "relay": self.relay_host,
                "encryption": self.encryption}

    # -- balance -----------------------------------------------------------
    def balance(self) -> Optional[int]:
        """What can be spent now in sats: the wallet's balance, or the
        connection's remaining budget when that is lower. None on any problem
        (the caller fails closed); ``last_error`` says why."""
        self.last_error = ""
        with self._lock:
            try:
                self._ensure_ready()
                reply = self._call("get_balance", {})
                msat = _msat(reply.result.get("balance")) if reply.kind == "result" else None
                if msat is None:
                    self.last_error = self._why(reply, "Couldn't read the wallet's balance.")
                    return None
                sats = msat // 1000
                self.budget_sats = None
                if "get_budget" in self.methods:
                    b = self._call("get_budget", {})
                    if b.kind != "result":
                        self.last_error = self._why(b, "Couldn't read this connection's budget.")
                        return None
                    total, used = b.result.get("total_budget"), b.result.get("used_budget", 0)
                    if total is not None:
                        total, used = _msat(total), _msat(used)
                        if total is None or used is None:
                            self.last_error = "Couldn't read this connection's budget."
                            return None
                        self.budget_sats = max(0, total - used) // 1000
                        sats = min(sats, self.budget_sats)
                problem = self._clock_problem()
                if problem:
                    self.last_error = problem
                    return None
                return sats
            except NwcError as exc:
                self.last_error = str(exc)
                return None
            except Exception as exc:
                log.error("Balance check failed: %s", type(exc).__name__)
                self.last_error = "Couldn't read the wallet's balance."
                return None

    @staticmethod
    def _why(reply: _Reply, default: str) -> str:
        if reply.kind == "error":
            if reply.code in ("UNAUTHORIZED", "RESTRICTED"):
                return REFUSED_BEFORE_SEND[reply.code]
            return f"{default} The wallet said {reply.code}" + (
                f": {reply.message}" if reply.message else ".")
        if reply.kind in ("not_sent", "no_reply"):
            return f"{default} No answer from the wallet ({reply.detail})."
        return default

    # -- status (read-only) --------------------------------------------------
    def status(self, payment_hash: str, amount_sats: Optional[int] = None) -> WalletStatus:
        """What the wallet says about the payment with ``payment_hash``, via
        ``lookup_invoice``. Read-only; never raises.

          settled + a preimage that hashes to it   -> SUCCESS
          failed                                   -> FAILURE
          pending, not found, can't be asked, odd  -> UNKNOWN (stays held)"""
        def unknown(detail: str, **kw) -> WalletStatus:
            return WalletStatus(outcome=Outcome.UNKNOWN, detail=detail, **kw)

        h = _hex64(payment_hash)
        if not h:
            return unknown("No payment hash to check.")
        if self.conn is None:
            return unknown("No NWC connection is saved.")
        with self._lock:
            try:
                self._ensure_ready()
            except NwcError as exc:
                return unknown(str(exc))
            except Exception:
                return unknown("Could not ask the wallet.")
            if "lookup_invoice" not in self.methods:
                return unknown("This wallet can't look payments up. Check it by hand.",
                               cannot_check=True)
            try:
                reply = self._call("lookup_invoice", {"payment_hash": h},
                                   again_if_silent=False)
            except Exception:
                return unknown("Could not ask the wallet.")
            if reply.kind == "no_reply" and reply.detail == NO_ANSWER_IN_TIME:
                return unknown(NO_LOOKUP_ANSWER, no_answer=True)
        if reply.kind == "error":
            if reply.code == "NOT_FOUND":
                return unknown(NOT_FOUND_WORDS, not_found=True)
            return unknown(f"The wallet couldn't look it up ({reply.code}).")
        if reply.kind != "result":
            return unknown("No answer from the wallet.")
        r = reply.result
        shown_hash = r.get("payment_hash")
        if shown_hash is not None and _hex64(shown_hash) != h:
            return unknown("The wallet answered about a different payment.")
        kind = r.get("type")
        if kind is not None and kind != "outgoing":
            return unknown("The wallet shows this hash as an incoming invoice, not a payment.", knows_payment=True)
        state = r.get("state")
        settled = state == "settled" or (state is None and bool(r.get("settled_at")))
        if settled:
            if not preimage_matches(r.get("preimage"), h):
                return unknown("The wallet says it was paid but gave no proof. Check your wallet.", knows_payment=True)
            amount = _msat(r.get("amount"))
            if amount_sats is not None and amount is not None and amount != int(amount_sats) * 1000:
                shown = f"{amount // 1000:,}" if amount % 1000 == 0 else f"{amount / 1000:,.3f}"
                return unknown(f"The wallet shows {shown} sats for this hash, "
                               f"not {int(amount_sats):,}.", knows_payment=True)
            fee = _msat(r.get("fees_paid"))
            created = r.get("created_at")
            created = float(created) if _msat(created) is not None else None
            return WalletStatus(outcome=Outcome.SUCCESS, detail="Paid.", tx_id=h,
                                fee_sats=(fee + 999) // 1000 if fee is not None else None,
                                created_at=created)
        if state == "failed":
            return WalletStatus(outcome=Outcome.FAILURE, detail="Failed in the wallet.")
        if state in ("pending", "accepted", None):
            return unknown(PENDING, knows_payment=True)
        return unknown("The wallet's answer is unclear. Check your wallet.", knows_payment=True)

    # -- pay ---------------------------------------------------------------
    def pay_prepared(self, prepared, address: str, amount_sats: int,
                     known_tx_ids: frozenset = frozenset()) -> PayResult:
        """Publish ONE pay_invoice request for the prepared invoice and classify
        the answer into exactly one Outcome (see the module docstring)."""
        h = _hex64(getattr(prepared, "payment_hash", ""))
        if not h:
            return PayResult(outcome=Outcome.FAILURE,
                             error="Kesa couldn't read this invoice's payment hash, so it "
                                   "wasn't sent.")
        with self._lock:
            if self.stopped_reason:
                return PayResult(outcome=Outcome.FAILURE,
                                 error="Not sent: the wallet refused an earlier payment in "
                                       f"this run. {self.stopped_reason}")
            try:
                self._ensure_ready()
                problem = self._clock_problem()
                if problem:
                    raise NwcError(problem)
                if self._rate_pause:
                    self._sleep(self._rate_pause)        # the wallet asked to slow down
                event = self._request_event("pay_invoice", {"invoice": prepared.bolt11},
                                            expires=True)
            except (NwcError, NostrError) as exc:
                return PayResult(outcome=Outcome.FAILURE, error=f"{exc} Nothing was sent.")
            except Exception as exc:
                log.error("Could not prepare the request: %s", type(exc).__name__)
                return PayResult(outcome=Outcome.FAILURE,
                                 error="Couldn't prepare the request. Nothing was sent.")
            first_sent_at = self._time()
            try:
                reply = self._exchange(event, "pay_invoice", self.pay_timeout,
                                       grace=self.refusal_grace)
                self._note_clock(reply)
                return self._classify(reply, h, address, amount_sats, first_sent_at,
                                      known_tx_ids, getattr(prepared, "expires_at", None))
            except Exception as exc:          # it may have gone out: never FAILURE
                log.error("Error while paying: %s", type(exc).__name__)
                return self._unknown("an error in Kesa while waiting for the wallet",
                                     "the payment may have gone out", first_sent_at)

    def _classify(self, reply: _Reply, h: str, address: str, amount_sats: int,
                  first_sent_at: float, known: frozenset,
                  expires_at: Optional[int] = None) -> PayResult:
        if reply.kind == "not_sent":
            return PayResult(outcome=Outcome.FAILURE,
                             error=f"Couldn't reach the wallet's relay ({reply.detail}). "
                                   "Nothing was sent.")
        if reply.kind == "result":
            if preimage_matches(reply.result.get("preimage"), h):
                if h in known:
                    return self._unknown("the wallet answered with a payment already "
                                         "recorded on another row", "check your wallet",
                                         first_sent_at)
                self._rate_pause = 0.0
                if len(self._paid_here) < 8:
                    self._paid_here.append((h, amount_sats))   # what a lookup can be tried on
                fee = _msat(reply.result.get("fees_paid"))
                return PayResult(outcome=Outcome.SUCCESS, tx_id=h,
                                 fee_sats=(fee + 999) // 1000 if fee is not None else None,
                                 settled_at=_now_iso(), first_sent_at=first_sent_at)
            return self._unclear("the wallet said paid, but its proof doesn't match this "
                                 "invoice", h, address, amount_sats, first_sent_at, known,
                                 expires_at)
        if reply.kind == "error":
            if reply.code in REFUSED_BEFORE_SEND:
                return self._refused(reply, h, address, amount_sats, first_sent_at, known,
                                     expires_at)
            if reply.code == "PAYMENT_FAILED":
                return self._unclear(f"the wallet said the payment failed: "
                                     f"{reply.message or 'no reason given'}", h, address,
                                     amount_sats, first_sent_at, known, expires_at,
                                     failed_said=True)
            return self._unclear(f"the wallet answered {reply.code}"
                                 + (f": {reply.message}" if reply.message else ""),
                                 h, address, amount_sats, first_sent_at, known, expires_at)
        return self._unclear(reply.detail or "no answer from the wallet", h, address,
                             amount_sats, first_sent_at, known, expires_at)

    def _refused(self, reply: _Reply, h: str, address: str, amount_sats: int,
                 first_sent_at: float, known: frozenset,
                 expires_at: Optional[int]) -> PayResult:
        """A refusal code (the wallet says it didn't try), after the grace
        window brought no other answer. Not final on its own: the wallet is
        asked about this payment first.
          paid (with proof)       -> SUCCESS
          no record of it         -> FAILURE (not sent)
          failed in its records   -> FAILURE once final (held.failed_final_after)
          pending, unclear, or no way to ask -> UNKNOWN (held)"""
        plain = REFUSED_BEFORE_SEND[reply.code] + (f" ({reply.message})" if reply.message else "")
        if reply.code == "RATE_LIMITED":
            self._rate_pause = min(self.rate_pause_cap,
                                   max(self.rate_pause_start, self._rate_pause * 2))
        result = self._refusal_outcome(reply.code, plain, h, address, amount_sats,
                                       first_sent_at, known, expires_at)
        if reply.code != "RATE_LIMITED" and result.outcome is not Outcome.SUCCESS:
            self.stopped_reason = plain       # the rest of this run would be refused too
        return result

    def _refusal_outcome(self, code: str, plain: str, h: str, address: str,
                         amount_sats: int, first_sent_at: float, known: frozenset,
                         expires_at: Optional[int]) -> PayResult:
        reason = f"the wallet refused it: {plain}"
        if "lookup_invoice" not in self.methods:
            return self._unknown(reason, "this wallet can't look payments up, so Kesa can't "
                                 "confirm nothing went out", first_sent_at)
        ws = self._look(h, amount_sats)
        settled = self._settled(ws, reason, address, first_sent_at, known)
        if settled is not None:
            return settled
        if ws.not_found:
            # "No record" proves nothing from a wallet whose lookup can't see
            # payments it made. Find out (one lookup of a payment it made).
            if code not in _RACE_CODES:
                return PayResult(outcome=Outcome.FAILURE, error=plain,
                                 first_sent_at=first_sent_at)
            covers = self._lookup_covers
            if covers is None:
                covers = self.lookup_covers_payments(self._evidence())
            if covers is True:
                return PayResult(outcome=Outcome.FAILURE, error=plain,
                                 first_sent_at=first_sent_at)
            # A refusal a repeated copy of this request could have drawn (the
            # other copy used the budget or balance) and no way to rule out
            # that it paid: held.
            return self._unknown(reason, "your wallet has no record of it, but can't show "
                                 "it would have one", first_sent_at)
        if ws.outcome is Outcome.FAILURE:
            return self._failed(plain, expires_at, first_sent_at)
        return self._unknown(reason, ws.detail or "not settled", first_sent_at)

    def _unclear(self, reason: str, h: str, address: str, amount_sats: int,
                 first_sent_at: float, known: frozenset, expires_at: Optional[int] = None,
                 failed_said: bool = False) -> PayResult:
        """Ask the wallet (read-only) about this payment before saying UNKNOWN.
        NEVER resends. Settled with proof -> SUCCESS. Failed -> FAILURE only
        when the wallet's own reply already said PAYMENT_FAILED, and only once
        it is final (held.failed_final_after; a wallet may say "failed" while the payment
        is still in flight)."""
        log.warning("Unclear outcome paying %s (%s) - asking the wallet; will NOT resend",
                    address, reason)
        if "lookup_invoice" not in self.methods:
            return self._unknown(reason, "this wallet can't look payments up", first_sent_at)
        ws = self._look(h, amount_sats)
        settled = self._settled(ws, reason, address, first_sent_at, known)
        if settled is not None:
            return settled
        if ws.outcome is Outcome.FAILURE and failed_said:
            return self._failed(f"The payment failed: {reason.split(': ', 1)[-1]}",
                                expires_at, first_sent_at)
        return self._unknown(reason, ws.detail or "not settled", first_sent_at)

    def _look(self, h: str, amount_sats: int) -> WalletStatus:
        """lookup_invoice, looked again (a few seconds apart) only while the
        wallet says the payment is still pending."""
        ws = self.status(h, amount_sats)
        for _look in range(max(1, self.lookup_tries) - 1):
            if ws.outcome is not Outcome.UNKNOWN or ws.not_found or ws.detail != PENDING:
                break
            self._sleep(self.lookup_delay)
            ws = self.status(h, amount_sats)
        return ws

    def _settled(self, ws: WalletStatus, reason: str, address: str, first_sent_at: float,
                 known: frozenset) -> Optional[PayResult]:
        """SUCCESS for a settled lookup that is this send's, UNKNOWN for one
        that isn't (paid before this send, or recorded on another row), None
        when the lookup didn't say settled."""
        if ws.outcome is not Outcome.SUCCESS:
            return None
        if ws.tx_id in known or (ws.created_at is not None and
                                 ws.created_at < first_sent_at - _SEND_TIME_SLACK_SECONDS):
            return self._unknown(reason, "that invoice was paid before this send",
                                 first_sent_at)
        log.info("Confirmed by the wallet: %s", address)
        self._lookup_covers = True            # its lookup sees payments it made
        return PayResult(outcome=Outcome.SUCCESS, tx_id=ws.tx_id, fee_sats=ws.fee_sats,
                         settled_at=_now_iso(), reconciled=True, first_sent_at=first_sent_at)

    def _failed(self, message: str, expires_at: Optional[int],
                first_sent_at: float) -> PayResult:
        """The wallet's "failed": final (FAILURE, resent on a later run) only
        once ``held.failed_final_after`` has passed (the invoice has expired
        and a day has passed since the send), as for every wallet; until then
        the row is held, and a later run's wallet check turns it into
        "failed"."""
        final = failed_final_after(expires_at, first_sent_at)
        if final is not None and self._time() >= final:
            return PayResult(outcome=Outcome.FAILURE, error=message, first_sent_at=first_sent_at)
        if final is None:
            after = "Check your wallet"
        else:
            after = f"It can be retried after {when_words(final)}"
        return PayResult(outcome=Outcome.UNKNOWN,
                         error=f"{message.rstrip('.')}. The wallet says it failed, but it "
                               f"could still go through for a while. {after}.",
                         first_sent_at=first_sent_at)

    def lookup_covers_payments(self, records) -> Optional[bool]:
        """Whether this wallet's lookup sees payments it made (some NWC wallets
        only look up invoices they issued, so their "not found" proves
        nothing). True or False once a lookup of a payment this wallet made
        (a paid row in ``records``) has shown it; None when it can't be told.
        Read-only: at most one lookup, and the answer is kept."""
        if self._lookup_covers is not None:
            return self._lookup_covers
        try:
            with self._lock:
                self._ensure_ready()
                if "lookup_invoice" not in self.methods:
                    self._lookup_covers = False
                    return False
            from . import wallet_ref
            mine = wallet_ref(self)
            for h, sats in self._paid_here[:1]:   # one this backend paid with proof
                ws = self.status(h, sats)
                if ws.outcome is Outcome.SUCCESS:
                    self._lookup_covers = True
                elif ws.not_found:
                    self._lookup_covers = False
                return self._lookup_covers
            for r in records or []:
                h = _hex64(getattr(r, "payment_hash", ""))
                if (getattr(r, "status", "") == "paid" and h and _hex64(r.tx_id) == h
                        and mine and getattr(r, "wallet", "") == mine):
                    ws = self.status(h, r.row.amount_sats)
                    if ws.outcome is Outcome.SUCCESS:
                        self._lookup_covers = True
                    elif ws.not_found:
                        self._lookup_covers = False
                    return self._lookup_covers
        except Exception:
            return None
        return None

    @staticmethod
    def _unknown(reason: str, detail: str, first_sent_at: float) -> PayResult:
        return PayResult(outcome=Outcome.UNKNOWN,
                         error=f"Outcome unknown after '{reason}' ({detail.rstrip('.')}). "
                               "Check the wallet before retrying.",
                         first_sent_at=first_sent_at or None)
