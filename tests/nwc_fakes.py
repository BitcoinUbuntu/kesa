"""An offline NWC world for the tests: a fake relay and a fake wallet service.

Everything that crosses the "relay" is real Nostr: events are signed (BIP-340)
and encrypted (NIP-44 v2 or NIP-04) with real keys, so the tests exercise the
same crypto a real wallet would. Time is a FakeClock: a test that waits 90
seconds for a reply takes no time at all.

Nothing here touches the network.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Dict, List, Optional

from kesa.backends import nostr
from kesa.backends.nwc import KIND_INFO, KIND_REQUEST, KIND_RESPONSE, NwcBackend
from kesa.backends.relay import CONNECT_TIMEOUT, RelayError, RelayRefused
from kesa.config import Config
from kesa.models import PreparedPayment

RELAY_URL = "wss://relay.test/v1"
ALL_METHODS = ("pay_invoice", "get_balance", "lookup_invoice", "get_info", "make_invoice")


class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.t = start
        self.m = 5_000.0

    def time(self) -> float:
        return self.t

    def monotonic(self) -> float:
        return self.m

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        self.t += max(0.0, seconds)
        self.m += max(0.0, seconds)


def new_invoice(amount_sats: int):
    """(bolt11, payment_hash, preimage) for a fake invoice the wallet knows."""
    preimage = os.urandom(32)
    h = hashlib.sha256(preimage).hexdigest()
    return f"lnbc{amount_sats}0n1fake{h[:12]}", h, preimage.hex()


class FakeWallet:
    """A NIP-47 wallet service. Its behaviour per test is set by attributes:

    pay_action: "pay" (default), "error:<CODE>", "silent" (no reply at all),
                "wrong_preimage", "no_preimage", "garbled", "bad_sig",
                "other_author", "both", "wrong_type", "dup" (the reply twice),
                "stale_first" (a stale reply to another request first)
    record_as:  for a non-"pay" action, what lookup_invoice later shows:
                None (not found), "settled", "pending", "failed"
    reply_delay: seconds before a reply goes out
    """

    def __init__(self, clock: FakeClock, *, balance_msat: int = 1_000_000_000,
                 encryption: Optional[str] = "nip44_v2 nip04",
                 methods=ALL_METHODS, info_event: bool = True,
                 budget_total_msat: Optional[int] = None):
        self.clock = clock
        self.secret = os.urandom(32)
        self.pubkey = nostr.xonly_public_key(self.secret).hex()
        self.client_secret = os.urandom(32)
        self.client_pubkey = nostr.xonly_public_key(self.client_secret).hex()
        self.balance_msat = balance_msat
        self.encryption = encryption
        self.methods = list(methods)
        self.has_info_event = info_event
        self.budget_total = budget_total_msat
        self.budget_used = 0
        self.invoices: Dict[str, tuple] = {}
        self.payments: Dict[str, dict] = {}
        self.seen_requests: Dict[str, dict] = {}
        self.requests: List[dict] = []                # every request event received
        self.paid_count = 0
        self.pay_action = "pay"
        self.record_as: Optional[str] = None
        self.reply_delay = 0.0
        self.lookup_action = "answer"                 # or "error:<CODE>" / "silent"
        self.get_info_action = "answer"
        self.balance_action = "answer"
        self.fees_msat = 1_500
        self.clock_offset = 0.0                       # the wallet's clock vs ours
        self.supports_only = None                     # e.g. {"nip04"} -> UNSUPPORTED_ENCRYPTION
        # What it does with a request it can't decrypt: "refuse" answers
        # UNSUPPORTED_ENCRYPTION (sealed with NIP-04); "silent" ignores it, as
        # Minibits does with NIP-44.
        self.unreadable_action = "refuse"
        # NIP-47 doesn't require a wallet to skip a request it has seen. With
        # skip_repeats False, a repeated copy is answered with repeat_code.
        self.skip_repeats = True
        self.repeat_code = "QUOTA_EXCEEDED"
        self.pay_record_state = "settled"             # what a paid invoice shows on lookup
        self.pay_reply_delay: Optional[float] = None  # pay_invoice replies only
        self.last_delay = 0.0

    # -- what a user would paste --------------------------------------------
    def uri(self, relay: str = RELAY_URL) -> str:
        return (f"nostr+walletconnect://{self.pubkey}?relay={relay}"
                f"&secret={self.client_secret.hex()}&lud16=me@wallet.test")

    def invoice(self, amount_sats: int) -> PreparedPayment:
        bolt11, h, preimage = new_invoice(amount_sats)
        self.invoices[bolt11] = (h, preimage, amount_sats * 1000)
        return PreparedPayment(bolt11=bolt11, payment_hash=h, expires_at=int(self.clock.t) + 3600)

    def info(self) -> Optional[dict]:
        if not self.has_info_event:
            return None
        tags = [["encryption", self.encryption]] if self.encryption else []
        return nostr.sign_event(self.secret, KIND_INFO, tags, " ".join(self.methods),
                                int(self.clock.t) - 86400)

    # -- answering ------------------------------------------------------------
    def _decrypt(self, ev: dict):
        enc = (nostr.tag_values(ev, "encryption") or ["nip04"])[0]
        if self.supports_only is not None and enc not in self.supports_only:
            return enc, None
        cpk = bytes.fromhex(ev["pubkey"])
        if enc == "nip44_v2":
            ck = nostr.nip44_conversation_key(self.secret, cpk)
            return enc, json.loads(nostr.nip44_decrypt(ev["content"], ck))
        return enc, json.loads(nostr.nip04_decrypt(ev["content"], self.secret, cpk))

    def reply(self, ev: dict, enc: str, payload, *, author: Optional[bytes] = None,
              e_tag: Optional[str] = None, raw_content: Optional[str] = None) -> dict:
        cpk = bytes.fromhex(ev["pubkey"])
        text = json.dumps(payload) if not isinstance(payload, str) else payload
        if raw_content is not None:
            content = raw_content
        elif enc == "nip44_v2":
            content = nostr.nip44_encrypt(text, nostr.nip44_conversation_key(self.secret, cpk))
        else:
            content = nostr.nip04_encrypt(text, self.secret, cpk)
        return nostr.sign_event(author or self.secret, KIND_RESPONSE,
                                [["p", ev["pubkey"]], ["e", e_tag or ev["id"]]], content,
                                int(self.clock.t + self.clock_offset))

    def handle(self, ev: dict) -> List[dict]:
        """The response events for one request event (none, one, or more)."""
        self.requests.append(ev)
        repeat = ev["id"] in self.seen_requests
        if repeat and self.skip_repeats:              # a careful wallet: once per request
            return []
        self.seen_requests[ev["id"]] = ev
        exp = nostr.tag_values(ev, "expiration")
        if exp and int(exp[0]) < self.clock.t + self.clock_offset:
            return []                                 # expired: ignored, as the spec says
        enc, req = self._decrypt(ev)
        method = (req or {}).get("method")
        self.last_delay = (self.pay_reply_delay if method == "pay_invoice"
                           and self.pay_reply_delay is not None else self.reply_delay)
        if repeat and method == "pay_invoice":        # a careless wallet: the copy is refused
            return self._err(ev, enc, method, self.repeat_code, "already spent")
        if req is None:
            if self.unreadable_action == "silent":
                return []
            return [self.reply(ev, "nip04", {"result_type": "unknown", "error": {
                "code": "UNSUPPORTED_ENCRYPTION", "message": "no"}, "result": None})]
        method, params = req["method"], req.get("params") or {}
        if method not in self.methods:
            return [self.reply(ev, enc, {"result_type": method, "error": {
                "code": "NOT_IMPLEMENTED", "message": "no"}, "result": None})]
        answer = getattr(self, "_" + method)(ev, enc, params)
        return answer

    def _err(self, ev, enc, method, code, message="it went wrong"):
        return [self.reply(ev, enc, {"result_type": method,
                                     "error": {"code": code, "message": message},
                                     "result": None})]

    def _ok(self, ev, enc, method, result):
        return [self.reply(ev, enc, {"result_type": method, "error": None, "result": result})]

    def _get_info(self, ev, enc, params):
        if self.get_info_action != "answer":
            return [] if self.get_info_action == "silent" else self._err(
                ev, enc, "get_info", self.get_info_action.split(":", 1)[1])
        return self._ok(ev, enc, "get_info", {"alias": "fake", "network": "mainnet",
                                              "methods": self.methods, "pubkey": self.pubkey})

    def _get_balance(self, ev, enc, params):
        if self.balance_action != "answer":
            return [] if self.balance_action == "silent" else self._err(
                ev, enc, "get_balance", self.balance_action.split(":", 1)[1])
        return self._ok(ev, enc, "get_balance", {"balance": self.balance_msat})

    def _get_budget(self, ev, enc, params):
        if self.budget_total is None:
            return self._ok(ev, enc, "get_budget", {})
        return self._ok(ev, enc, "get_budget", {"total_budget": self.budget_total,
                                                "used_budget": self.budget_used,
                                                "renewal_period": "monthly"})

    def _lookup_invoice(self, ev, enc, params):
        if self.lookup_action == "silent":
            return []
        if self.lookup_action.startswith("error:"):
            return self._err(ev, enc, "lookup_invoice", self.lookup_action.split(":", 1)[1])
        h = params.get("payment_hash")
        p = self.payments.get(h)
        if p is None:
            return self._err(ev, enc, "lookup_invoice", "NOT_FOUND", "not found")
        result = {"type": "outgoing", "state": p["state"], "payment_hash": h,
                  "amount": p["amount"], "fees_paid": p["fees"], "created_at": p["created_at"],
                  "invoice": p["invoice"]}
        if p["state"] == "settled":
            result["preimage"] = p.get("lookup_preimage", p["preimage"])
            result["settled_at"] = p["created_at"] + 2
        result.update(p.get("extra") or {})
        return self._ok(ev, enc, "lookup_invoice", result)

    def _record(self, invoice: str, state: str):
        h, preimage, amount = self.invoices[invoice]
        self.payments[h] = {"state": state, "preimage": preimage, "amount": amount,
                            "fees": self.fees_msat, "created_at": int(self.clock.t),
                            "invoice": invoice}

    def _pay_invoice(self, ev, enc, params):
        invoice = params["invoice"]
        if invoice not in self.invoices:
            return self._err(ev, enc, "pay_invoice", "PAYMENT_FAILED", "unknown invoice")
        h, preimage, amount = self.invoices[invoice]
        action = self.pay_action
        if action.startswith("error:"):
            if self.record_as:
                self._record(invoice, self.record_as)
            return self._err(ev, enc, "pay_invoice", action.split(":", 1)[1], "refused here")
        if self.budget_total is not None and self.budget_used + amount + self.fees_msat > self.budget_total:
            return self._err(ev, enc, "pay_invoice", "QUOTA_EXCEEDED", "budget used up")
        if amount + self.fees_msat > self.balance_msat:
            return self._err(ev, enc, "pay_invoice", "INSUFFICIENT_BALANCE", "too poor")
        if action != "pay":
            if self.record_as:
                self._record(invoice, self.record_as)
                if self.record_as == "settled":
                    self._spend(amount)
        else:
            self._record(invoice, self.pay_record_state)
            self._spend(amount)
        good = {"result_type": "pay_invoice", "error": None,
                "result": {"preimage": preimage, "fees_paid": self.fees_msat}}
        if action in ("pay", "dup"):
            out = self._ok(ev, enc, "pay_invoice", good["result"])
            return out * (2 if action == "dup" else 1)
        if action == "silent":
            return []
        if action == "wrong_preimage":
            return self._ok(ev, enc, "pay_invoice", {"preimage": os.urandom(32).hex()})
        if action == "no_preimage":
            return self._ok(ev, enc, "pay_invoice", {"fees_paid": 1})
        if action == "garbled":
            return [self.reply(ev, enc, good, raw_content="bm90IG5pcDQ0")]
        if action == "bad_sig":
            r = self.reply(ev, enc, good)
            r["sig"] = ("00" if r["sig"][:2] != "00" else "11") + r["sig"][2:]
            return [r]
        if action == "other_author":
            return [self.reply(ev, enc, good, author=os.urandom(32))]
        if action == "both":
            return [self.reply(ev, enc, {"result_type": "pay_invoice",
                                         "error": {"code": "OTHER", "message": "x"},
                                         "result": good["result"]})]
        if action == "wrong_type":
            return [self.reply(ev, enc, {**good, "result_type": "get_balance"})]
        if action == "stale_first":
            stale = self.reply(ev, enc, good, e_tag="ab" * 32)
            return [stale] + self._ok(ev, enc, "pay_invoice", good["result"])
        raise AssertionError(action)

    def _spend(self, amount: int):
        self.paid_count += 1
        self.balance_msat -= amount + self.fees_msat
        self.budget_used += amount + self.fees_msat


class FakeRelay:
    """One relay shared by every connection a test opens.

    down:              opening a connection fails
    no_eose:           subscriptions are never confirmed
    refuse_subs:       subscriptions are CLOSED ("auth-required")
    ok_false:          a published event gets ["OK", id, false, ...]
    drop_after_publish: the connection drops right after a publish
    drop_after_publish_once: the same, once
    deliver_late:      extra seconds before a reply reaches subscribers
    redeliver_request: the relay hands the wallet each request twice
    fail_publish_write: the EVENT write raises (it may have gone out)
    idle_close:        seconds after which the relay closes a connection that
                       sat idle. The client only finds out on its next use: its
                       write still "succeeds" (and is lost), its next read
                       raises "The relay closed the connection."
    idle_silent:       with idle_close, the connection goes half-open instead:
                       writes are lost and reads hear nothing (no close, no
                       error) until their timeout passes.
    stall_opens:       how many of the next connections stall in the
                       websocket handshake: each takes CONNECT_TIMEOUT
                       seconds, then fails ("The relay took too long to
                       answer.")
    unconfirmed_subs:  how many of the next subscriptions are never
                       confirmed (no EOSE)
    slow_opens:        seconds each of the next connections takes to open
                       (and then opens fine), in order
    eose_delays:       seconds before each of the next subscriptions is
                       confirmed, in order
    refuse_opens:      the relay answers every new connection with a refusal
    open_errors:       exceptions the next connections' opens raise, in
                       order (any type: an OSError or a ValueError from the
                       socket layer, not only a RelayError)
    sub_errors:        exceptions for the next subscriptions, in order: the
                       subscription is never confirmed and the connection's
                       next read raises the exception instead
    """

    def __init__(self, clock: FakeClock, wallet: FakeWallet):
        self.clock = clock
        self.wallet = wallet
        self.connections: List["FakeConnection"] = []
        self.published: List[dict] = []
        self.down = False
        self.no_eose = False
        self.refuse_subs = False
        self.ok_false = False
        self.drop_after_publish = False
        self.drop_after_publish_once = False
        self.deliver_late = 0.0
        self.redeliver_request = False
        self.repeat_delay: Optional[float] = None
        self.fail_publish_write = False
        self.idle_close: Optional[float] = None
        self.idle_closed = 0                          # connections it closed for idling
        self.idle_silent = False
        self.stall_opens = 0
        self.unconfirmed_subs = 0
        self.slow_opens: List[float] = []
        self.eose_delays: List[float] = []
        self.refuse_opens = False
        self.open_errors: List[BaseException] = []
        self.sub_errors: List[BaseException] = []
        self.extra_events: List[dict] = []            # sent to every new subscription
        # Hostile relay: functions(request_event) -> items pushed to every
        # subscription before the wallet's reply (forged events, junk ...).
        self.inject: List = []
        self._scheduled: List[tuple] = []             # (time, event)

    def factory(self, url: str) -> "FakeConnection":
        assert url == RELAY_URL, url
        conn = FakeConnection(self)
        self.connections.append(conn)
        return conn

    def publishes_of(self, method: str) -> int:
        n = 0
        for ev in self.published:
            try:
                _enc, req = self.wallet._decrypt(ev)
            except Exception:
                continue
            if req and req.get("method") == method:
                n += 1
        return n

    def publish(self, ev: dict) -> None:
        self.published.append(ev)
        for make in self.inject:
            for item in make(ev):
                for c in self.connections:
                    c.offer(item, force=True)
        self.wallet.last_delay = self.wallet.reply_delay
        replies = self.wallet.handle(ev)
        delay = self.wallet.last_delay
        when = self.clock.t + delay + self.deliver_late
        for r in replies:
            self._scheduled.append((when, r))
        if self.redeliver_request:
            # The copy's answer goes out after repeat_delay (default: the same).
            again = self.clock.t + (self.repeat_delay if self.repeat_delay is not None
                                    else delay) + self.deliver_late
            for r in self.wallet.handle(ev):
                self._scheduled.append((again, r))

    def due(self, until: float) -> Optional[float]:
        times = [t for t, _ in self._scheduled if t <= until]
        return min(times) if times else None

    def release(self, now: float) -> None:
        keep = []
        for t, ev in self._scheduled:
            if t <= now:
                for c in self.connections:
                    c.offer(ev)                       # ephemeral: live subscribers only
            else:
                keep.append((t, ev))
        self._scheduled = keep


def _matches(filt: dict, ev: dict) -> bool:
    if "kinds" in filt and ev["kind"] not in filt["kinds"]:
        return False
    if "authors" in filt and ev["pubkey"] not in filt["authors"]:
        return False
    if "#e" in filt and not set(nostr.tag_values(ev, "e")) & set(filt["#e"]):
        return False
    return True


class FakeConnection:
    def __init__(self, relay: FakeRelay):
        self.relay = relay
        self.closed = True
        self.queue: List[list] = []
        self.subs: Dict[str, dict] = {}
        self.sent: List[list] = []                    # every message the client wrote
        self.gone = False                             # the relay closed it (idle)
        self.closed_by_client = False
        self.last_used = relay.clock.m
        self.held: Optional[tuple] = None             # (when, message): a late EOSE
        self.raise_next: Optional[BaseException] = None   # the next read raises this

    def open(self) -> None:
        r = self.relay
        if r.down:
            raise RelayError("Couldn't connect to the relay (fake).")
        if r.refuse_opens:
            raise RelayRefused("The relay refused the connection.")
        if r.open_errors:
            raise r.open_errors.pop(0)
        if r.stall_opens > 0:
            r.stall_opens -= 1
            r.clock.advance(CONNECT_TIMEOUT)
            raise RelayError("The relay took too long to answer.")
        if r.slow_opens:
            r.clock.advance(r.slow_opens.pop(0))
        self.closed = False
        self.last_used = self.relay.clock.m

    def close(self) -> None:
        self.closed = True
        self.closed_by_client = True
        self.subs = {}

    def _idled_out(self) -> bool:
        """True once the relay has closed this connection for sitting idle."""
        r = self.relay
        if (not self.gone and not self.closed and r.idle_close is not None
                and r.clock.m - self.last_used > r.idle_close):
            self.gone = True
            self.subs, self.queue = {}, []
            r.idle_closed += 1
        return self.gone

    def offer(self, ev, force: bool = False) -> None:
        if self.closed:
            return
        for sub, filt in self.subs.items():
            if force or _matches(filt, ev):
                self.queue.append(["EVENT", sub, ev])

    def send(self, msg: list) -> None:
        if self.closed:
            raise RelayError("closed")
        self.sent.append(msg)
        if self._idled_out():
            return                                    # written into a dead socket: lost
        self.last_used = self.relay.clock.m
        r = self.relay
        if msg[0] == "REQ":
            sub, filt = msg[1], msg[2]
            if r.refuse_subs:
                self.queue.append(["CLOSED", sub, "auth-required: sign in first"])
                return
            self.subs[sub] = filt
            stored = [e for e in [r.wallet.info()] + r.extra_events if e is not None]
            for ev in stored:
                if _matches(filt, ev):
                    self.queue.append(["EVENT", sub, ev])
            if r.sub_errors:
                self.raise_next = r.sub_errors.pop(0)
            elif r.unconfirmed_subs > 0:
                r.unconfirmed_subs -= 1
            elif r.no_eose:
                pass
            elif r.eose_delays:
                self.held = (r.clock.m + r.eose_delays.pop(0), ["EOSE", sub])
            else:
                self.queue.append(["EOSE", sub])
        elif msg[0] == "CLOSE":
            self.subs.pop(msg[1], None)
        elif msg[0] == "EVENT":
            ev = msg[1]
            if r.fail_publish_write:
                r.publish(ev)                         # it did go out...
                self.closed = True
                raise RelayError("write failed")      # ...but the client can't know
            if r.ok_false:
                self.queue.append(["OK", ev["id"], False, "blocked: nope"])
                r.published.append(ev)
                return
            self.queue.append(["OK", ev["id"], True, ""])
            r.publish(ev)
            if r.drop_after_publish or r.drop_after_publish_once:
                r.drop_after_publish_once = False
                self.closed = True
                self.queue = []

    def recv(self, timeout: float):
        r = self.relay
        if self.raise_next is not None:
            exc, self.raise_next = self.raise_next, None
            raise exc
        if self._idled_out():
            if r.idle_silent:                         # half-open: silence, then a timeout
                r.clock.advance(timeout)
                return None
            self.closed = True
            raise RelayError("The relay closed the connection.")
        try:
            return self._recv(timeout)
        finally:
            self.last_used = r.clock.m

    def _recv(self, timeout: float):
        r = self.relay
        while True:
            if self.queue:
                return self.queue.pop(0)
            if self.closed:
                raise RelayError("closed")
            if self.held is not None:
                at, msg = self.held
                if r.clock.m + timeout <= at:         # on the deadline: too late
                    r.clock.advance(timeout)
                    return None
                r.clock.advance(max(0.0, at - r.clock.m))
                self.held = None
                self.queue.append(msg)
                continue
            when = r.due(r.clock.t + timeout)
            if when is None:
                r.clock.advance(timeout)
                return None
            r.clock.advance(max(0.0, when - r.clock.t))
            r.release(r.clock.t)
            if not self.queue:
                return None


def make_backend(wallet: FakeWallet, relay: FakeRelay, clock: FakeClock, **kw) -> NwcBackend:
    be = NwcBackend(Config(backend="nwc", nwc_uri=wallet.uri()), relay_factory=relay.factory,
                    clock=clock)
    be.lookup_delay = 5.0
    for k, v in kw.items():
        setattr(be, k, v)
    return be


def world(**wallet_kw):
    clock = FakeClock()
    wallet = FakeWallet(clock, **wallet_kw)
    relay = FakeRelay(clock, wallet)
    return clock, wallet, relay
