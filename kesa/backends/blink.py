"""Blink (GraphQL) backend — v1's only rail.

Pays over the open-standard path every rail shares: the core resolves the
Lightning address to a bolt11 (``resolve_to_bolt11`` on the base class, LUD-16),
and this backend pays that invoice with ``lnInvoicePaymentSend`` from the user's
own Blink wallet. There is deliberately no Blink-specific "pay an address" call —
``lnAddressPaymentSend`` was dropped so Blink is treated like any other rail.

The outcome classification and the wallet-history reconcile follow the
three-outcome rule:

  * SUCCESS      — status SUCCESS with a tx id.
  * FAILURE      — status FAILURE *with an error message* (bad address, no route,
                   insufficient balance). Nothing moved; safe to resend.
  * UNKNOWN (❓) — everything else: a read timeout, a dropped connection, a 5xx,
                   a Redlock/"unexpected error", PENDING / ALREADY_PAID, or a
                   non-success with no error. The money MAY have moved.

On UNKNOWN the wallet transaction list is checked for an unrecorded send of this
amount to this address since the first send. Exactly one such match → recovered
to SUCCESS with that tx id. Anything else → UNKNOWN, left for a human. A clean
wallet is treated the same as an unclear one: the check can prove a payment
landed, never that it did not.

Nothing here logs an API key or a wallet id.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from ..models import Outcome, PayResult, WalletStatus
from .base import PaymentBackend

log = logging.getLogger("kesa.blink")

_INVOICE_MUTATION = """
mutation lnInvoicePaymentSend($input: LnInvoicePaymentInput!) {
  lnInvoicePaymentSend(input: $input) {
    errors { message code }
    status
    transaction { id status settlementAmount settlementFee }
  }
}
"""

_BALANCE_QUERY = """
query me {
  me { defaultAccount { wallets { id walletCurrency balance } } }
}
"""

_HISTORY_QUERY = """
query recentSends($after: String) {
  me {
    defaultAccount {
      wallets {
        id
        walletCurrency
        transactions(first: 50, after: $after) {
          pageInfo { hasNextPage endCursor }
          edges {
            node {
              id
              direction
              status
              settlementAmount
              settlementFee
              createdAt
              initiationVia {
                __typename
                ... on InitiationViaIntraLedger { counterPartyUsername }
                ... on InitiationViaLn { paymentHash }
              }
              settlementVia {
                __typename
                ... on SettlementViaIntraLedger { counterPartyUsername }
              }
            }
          }
        }
      }
    }
  }
}
"""


_STATUS_QUERY = """
query txByHash($hash: PaymentHash!) {
  me {
    defaultAccount {
      wallets {
        id
        walletCurrency
        transactionsByPaymentHash(paymentHash: $hash) {
          id
          direction
          status
          settlementAmount
          settlementFee
          createdAt
        }
      }
    }
  }
}
"""

# A payment made this long before our send started can't be our send (clock
# skew between this machine and Blink is allowed for).
_SEND_TIME_SLACK_SECONDS = 300

# Blink refusals that mean NOTHING was sent, in plain words. Sources (Blink's
# open-source core, blinkbitcoin/blink-legacy): an API key over its spending
# limit -> code TRANSACTION_RESTRICTED, "<daily|weekly|monthly|annual> spending
# limit exceeded", checked BEFORE the payment is attempted; the account's own
# 24 h limit -> TRANSACTION_RESTRICTED, "Cannot transfer more than $X in 24
# hours"; a key without the Write scope -> "not authorized to execute
# mutations" (refused by the scope middleware before any resolver runs). An
# expired, revoked or wrong key is refused at the gateway with HTTP 401 - Blink
# gives the three the same answer, so the message covers all of them.
KEY_REFUSED = "The API key was refused (expired or revoked) – connect a new one in Settings."
WALLET_NOT_FOUND = "The wallet ID is not one of this Blink account's wallets."
WALLET_NOT_BTC = "The wallet ID is your Blink USD wallet; Kesa pays from the BTC wallet."
_LIMIT_WINDOWS = ("daily", "weekly", "monthly", "annual")


def friendly_error(message: str, code: str = "") -> Optional[str]:
    """A one-line message for a Blink refusal known to send nothing, else None.

    Not enough balance (``InsufficientBalanceError``, "Payment amount 'N' sats
    exceeds balance 'M'"): Blink's ``checkBalanceForSend`` runs inside the
    wallet lock, before any ledger entry and before any Lightning or
    Blink-to-Blink payment call (send-lightning.ts), so nothing moved."""
    m = (message or "").lower()
    if ((code or "").upper() == "INSUFFICIENT_BALANCE"
            or ("payment amount" in m and "exceeds balance" in m)):
        return "Not enough balance – top up and resume."
    if "spending limit exceeded" in m:
        window = next((w for w in _LIMIT_WINDOWS if w in m), "")
        return f"The API key's {window + ' ' if window else ''}spending limit was reached."
    if "cannot transfer more than" in m and "24 hours" in m:
        return "The wallet's 24-hour limit was reached."
    if "not authorized to execute mutations" in m:
        return "The API key can't send payments – it needs the Write scope."
    return None


def is_unknown_outcome_error(error: str) -> bool:
    """Did this error leave the outcome UNKNOWN rather than definitely-not-sent?

    Redlock / "unexpected error" mean another operation held the wallet lock —
    most likely our own abandoned request, still settling. Timeouts likewise.
    """
    e = (error or "").lower()
    return any(p in e for p in ("redlock", "unexpected error occurred", "timed out", "timeout"))


def is_retryable_error(error: str) -> bool:
    """Transient network/5xx error on a DEFINITE failure — safe to retry (nothing moved)."""
    e = (error or "").lower()
    return any(p in e for p in (
        "connection reset", "connection closed", "connection error", "connection refused",
        "timed out", "timeout", "temporarily unavailable", "service unavailable",
        "500", "502", "503", "504", "status code 5", "network", "fetch failed",
    ))


# HTTP answers refused before Blink's API runs anything (a gateway or the
# GraphQL layer turning the request away): nothing can have been sent. Any
# other non-200 below 500 is not known to be that, so it is reconciled.
_HTTP_REFUSED_BEFORE_SEND = frozenset({400, 403, 404, 405, 411, 413, 414, 415, 429, 431})
# Top-level GraphQL error codes raised before any resolver runs.
_GQL_REFUSED_BEFORE_SEND = frozenset({"GRAPHQL_PARSE_FAILED", "GRAPHQL_VALIDATION_FAILED",
                                      "UNAUTHENTICATED", "FORBIDDEN"})


def _refused_before_send(errors) -> bool:
    """True when every top-level GraphQL error carries a code that is only
    raised before any resolver runs (a parse / validation / auth refusal)."""
    codes = [str(((e or {}).get("extensions") or {}).get("code") or "").upper()
             for e in (errors or [])]
    return bool(codes) and all(c in _GQL_REFUSED_BEFORE_SEND for c in codes)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dig(obj: Any, *keys: str) -> Any:
    """``obj[k1][k2]...``, or None as soon as a level isn't a dict."""
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _pick_wallet(data: Any, wallet_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """The configured wallet in a ``me { defaultAccount { wallets } }`` answer,
    or None. Any odd shape is simply no wallet.

    With a wallet ID set, only that wallet counts: an ID that isn't in the
    answer (a key from another Blink account, a mistyped ID) is no wallet, never
    the account's other BTC wallet. Reading another wallet would show the wrong
    balance and, worse, let that wallet's "no record of this payment" release a
    held row for resending (docs/security.md: only the wallet that sent a
    payment can say it didn't go out). The configured wallet must also be the
    BTC one: a USD wallet's balance is in cents, which Kesa would read as sats,
    and Blink would pay from it by converting dollars. With no ID, none:
    every send, check and balance names its wallet (until 17 Dec 2026 the
    account's BTC wallet was read instead, so a send the app built without an
    ID still passed its balance check)."""
    wallets = _dig(data, "data", "me", "defaultAccount", "wallets")
    wallets = [w for w in wallets if isinstance(w, dict)] if isinstance(wallets, list) else []
    if wallet_id:
        found = next((w for w in wallets if w.get("id") == wallet_id), None)
        return found if found is not None and found.get("walletCurrency") == "BTC" else None
    return None


class BlinkBackend(PaymentBackend):
    name = "blink"
    label = "Blink"
    not_found_is_final = True       # Blink's ledger lists every send of the wallet

    def __init__(self, config, client: Optional[httpx.Client] = None):
        super().__init__(config, client)
        # Tunables (env-overridable; tests set them directly).
        self.send_timeout = _env_float("KESA_SEND_TIMEOUT", 120.0)
        self.max_retries = _env_int("KESA_MAX_RETRIES", 3)
        self.retry_backoff = _env_float("KESA_RETRY_BACKOFF", 1.0)
        self.reconcile = os.getenv("KESA_RECONCILE", "1") != "0"
        self.reconcile_delay = _env_float("KESA_RECONCILE_DELAY", 60.0)
        self.reconcile_pages = _env_int("KESA_RECONCILE_PAGES", 3)
        self._sleep = time.sleep  # injectable for tests
        # A plain reason for the last failed balance read (e.g. a refused key),
        # so the fail-closed precheck can say why. Never holds a secret.
        self.last_error = ""
        # Set when Blink definitely refuses a payment for a reason that would
        # refuse every later one in this run too (not enough balance, the API
        # key's spending limit, the wallet's 24-hour limit, a key without the
        # Write scope, a refused key). The runner reads it before each row and
        # marks the rest "Not sent" without asking any payee's server for an
        # invoice; a resume (a fresh backend) sends them. Never set for a
        # per-payment failure (no route, the payee's invoice) or an unknown
        # outcome. Never holds a secret.
        self.stopped_reason = ""

    # -- helpers -----------------------------------------------------------
    @property
    def wallet_identity(self) -> str:
        """The wallet this sends from (hashed before it is recorded)."""
        return str(self.config.wallet_id or "")

    @property
    def _headers(self) -> Dict[str, str]:
        return {"X-API-KEY": self.config.api_key or "", "Content-Type": "application/json"}

    def _gql(self, query: str, variables: Optional[dict] = None, timeout: Optional[float] = None):
        return self.client.post(
            self.config.api_url,
            json={"query": query, "variables": variables or {}},
            headers=self._headers,
            timeout=timeout if timeout is not None else 20.0,
        )

    # -- balance -----------------------------------------------------------
    def balance(self) -> Optional[int]:
        """BTC wallet balance in sats, or None on any failure (caller fails closed)."""
        try:
            resp = self._gql(_BALANCE_QUERY, timeout=10.0)
        except httpx.HTTPError as exc:
            log.error("Balance check failed: %s", type(exc).__name__)
            return None
        if resp.status_code != 200:
            log.error("Balance check HTTP %s", resp.status_code)
            if resp.status_code == 401:
                self.last_error = KEY_REFUSED
            return None
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            log.error("Balance check: unreadable answer")
            return None
        if "errors" in data:
            log.error("Balance check GraphQL error")
            return None
        wallet = _pick_wallet(data, self.config.wallet_id)
        if wallet is None:
            log.warning("Configured BTC wallet not in balance response")
            # Blink listed the account's wallets (a real list, not a malformed
            # answer) and the configured ID isn't one of them, or is its USD one.
            listed = _dig(data, "data", "me", "defaultAccount", "wallets")
            if (self.config.wallet_id and isinstance(listed, list)
                    and any(isinstance(w, dict) and w.get("id") for w in listed)):
                ours = any(isinstance(w, dict) and w.get("id") == self.config.wallet_id for w in listed)
                self.last_error = WALLET_NOT_BTC if ours else WALLET_NOT_FOUND
            return None
        try:
            return int(wallet.get("balance", 0))
        except (TypeError, ValueError):
            return None

    # -- status (read-only) --------------------------------------------------
    def status(self, payment_hash: str, amount_sats: Optional[int] = None) -> WalletStatus:
        """What Blink's ledger says about the payment with ``payment_hash``.

        Uses ``transactionsByPaymentHash`` on the configured wallet (Blink's
        public schema; a list). Status per entry is SUCCESS / PENDING / FAILURE;
        a failed send is voided, and Blink marks the send AND its reversal
        FAILURE. So:
          * any entry PENDING                         -> UNKNOWN (pending)
          * exactly one SEND that is SUCCESS, its amount
            (sent minus fee) == ``amount_sats``        -> SUCCESS (tx id, fee)
          * all FAILURE and at least one SEND          -> FAILURE
          * nothing found, mixed, an amount mismatch,
            or any error                               -> UNKNOWN
        Read-only: never sends. Never raises.
        """
        def unknown(detail: str, knows_payment: bool = False) -> WalletStatus:
            # knows_payment: Blink has this very payment (pending, another
            # amount, an unclear mix): never overridden by a person's mark.
            return WalletStatus(outcome=Outcome.UNKNOWN, detail=detail,
                                knows_payment=knows_payment)

        h = (payment_hash or "").strip().lower()
        if len(h) != 64 or any(c not in "0123456789abcdef" for c in h):
            return unknown("No payment hash to check.")
        try:
            resp = self._gql(_STATUS_QUERY, {"hash": h}, timeout=20.0)
        except httpx.HTTPError as exc:
            log.error("Status check failed: %s", type(exc).__name__)
            return unknown("Could not reach Blink.")
        if resp.status_code == 401:
            return unknown(KEY_REFUSED)
        if resp.status_code != 200:
            return unknown(f"Blink answered HTTP {resp.status_code}.")
        try:
            data = resp.json()
        except ValueError:
            return unknown("Blink's answer could not be read.")
        if not isinstance(data, dict):
            return unknown("Blink's answer could not be read.")
        if "errors" in data:
            return unknown("Blink could not look the payment up.")
        wallet = _pick_wallet(data, self.config.wallet_id)
        if wallet is None:
            return unknown("The wallet was not in Blink's answer.")
        txs = wallet.get("transactionsByPaymentHash")
        if not isinstance(txs, list):
            return unknown("Blink's answer could not be read.")
        if not txs:
            return WalletStatus(outcome=Outcome.UNKNOWN, detail="Blink has no payment with this hash.",
                                not_found=True)
        statuses = {str((t or {}).get("status") or "") for t in txs}
        sends = [t for t in txs if (t or {}).get("direction") == "SEND"]
        settled = [t for t in sends if t.get("status") == "SUCCESS"]
        if "PENDING" in statuses:
            return unknown("Still pending in Blink.", knows_payment=True)
        # Exactly one settled send: paid - alone, or beside earlier failed
        # attempts on the same invoice (a retry after a transient failure: each
        # leaves a FAILURE send and its FAILURE reversal). Anything else beside
        # it (a stray receive, a refund) stays unclear.
        others = [t for t in txs if t is not (settled[0] if settled else None)]
        failed_sends = sum(1 for t in sends if t.get("status") == "FAILURE")
        receives = [t for t in txs if (t or {}).get("direction") == "RECEIVE"]
        if (len(settled) == 1
                and all((t or {}).get("status") == "FAILURE" for t in others)
                and len(receives) <= failed_sends):
            node = settled[0]
            try:
                fee = abs(int(node.get("settlementFee") or 0))
                sent = abs(int(node.get("settlementAmount") or 0)) - fee
            except (TypeError, ValueError):
                # A settled send it can't read: still this very payment.
                return unknown("Blink shows this payment, but its amount could not be "
                               "read.", knows_payment=True)
            if amount_sats is not None and sent != int(amount_sats):
                return unknown(f"Blink shows {sent:,} sats for this hash, not {int(amount_sats):,}.", knows_payment=True)
            try:
                created = float(node.get("createdAt"))
            except (TypeError, ValueError):
                created = None
            return WalletStatus(outcome=Outcome.SUCCESS, detail="Paid.",
                                tx_id=str(node.get("id") or ""), fee_sats=fee,
                                created_at=created)
        if statuses == {"FAILURE"} and sends:
            return WalletStatus(outcome=Outcome.FAILURE, detail="Failed in Blink.")
        return unknown("Blink's answer is unclear. Check your wallet.", knows_payment=True)

    # -- pay ---------------------------------------------------------------
    # ``pay`` (base class) = ``prepare`` (resolve the address to a bolt11, shared
    # core; a failure there is a definite FAILURE, nothing sent) + this.
    def pay_prepared(self, prepared, address: str, amount_sats: int,
                     known_tx_ids: frozenset = frozenset()) -> PayResult:
        """Pay the prepared invoice, classified into one Outcome by the
        three-outcome send loop (SUCCESS / FAILURE / UNKNOWN + reconcile)."""
        if self.stopped_reason:
            # Blink already refused an earlier payment for a run-wide reason:
            # nothing is sent (the runner normally stops before asking).
            return PayResult(outcome=Outcome.FAILURE,
                             error="Not sent: the wallet refused an earlier payment in "
                                   f"this run. {self.stopped_reason}")
        return self._pay_bolt11(prepared.bolt11, address, amount_sats, known_tx_ids,
                                payment_hash=getattr(prepared, "payment_hash", "") or "")

    def _pay_bolt11(self, pr: str, address: str, amount_sats: int,
                    known_tx_ids: frozenset, payment_hash: str = "") -> PayResult:
        """Pay a bolt11 via lnInvoicePaymentSend, with the three-outcome rule.

        `address`/`amount_sats` are carried only so the reconcile wallet-lookup can
        match an unrecorded send on an UNKNOWN outcome.
        """
        variables = {"input": {"paymentRequest": pr, "walletId": self.config.wallet_id}}
        mutation, result_key = _INVOICE_MUTATION, "lnInvoicePaymentSend"
        retries = 0
        first_sent_at = 0.0

        def failure(error: str) -> PayResult:
            return PayResult(outcome=Outcome.FAILURE, error=error, first_sent_at=first_sent_at or None)

        def refused(plain: str) -> PayResult:
            # A refusal known to send nothing AND to refuse every later payment
            # in this run (balance, key or wallet limit, scope, refused key).
            self.stopped_reason = plain
            return failure(plain)

        for attempt in range(self.max_retries + 1):
            if not first_sent_at:
                first_sent_at = time.time()
            try:
                resp = self.client.post(
                    self.config.api_url,
                    json={"query": mutation, "variables": variables},
                    headers=self._headers,
                    timeout=self.send_timeout,
                )
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # The request never reached Blink, so nothing can have been paid.
                last_error = f"{type(exc).__name__}: {exc}".rstrip(": ")
                log.error("Could not reach Blink (connection): %s", type(exc).__name__)
                if attempt < self.max_retries:
                    self._backoff(attempt)
                    retries += 1
                    continue
                return failure(last_error)
            except httpx.HTTPError as exc:
                # Read timeout / dropped mid-flight: the send MAY have reached Blink.
                reason = f"{type(exc).__name__}: {exc}".rstrip(": ")
                log.error("No answer from Blink: %s", type(exc).__name__)
                return self._reconcile(address, amount_sats, first_sent_at, known_tx_ids, reason,
                                       retries, payment_hash=payment_hash)

            if resp.status_code != 200:
                msg = f"HTTP {resp.status_code}"
                if resp.status_code >= 500:
                    # A gateway can fail AFTER passing the request on.
                    return self._reconcile(address, amount_sats, first_sent_at, known_tx_ids, msg,
                                       retries, payment_hash=payment_hash)
                if resp.status_code == 401:
                    # Refused at the gateway, before Blink's API: nothing sent.
                    return refused(KEY_REFUSED)
                if resp.status_code in _HTTP_REFUSED_BEFORE_SEND or 300 <= resp.status_code < 400:
                    return failure(msg)
                # Not known to be a refusal before the send: it MAY have gone.
                return self._reconcile(address, amount_sats, first_sent_at, known_tx_ids, msg,
                                       retries, payment_hash=payment_hash)

            try:
                data = resp.json()
            except ValueError:
                data = None
            if not isinstance(data, dict):
                return self._reconcile(address, amount_sats, first_sent_at, known_tx_ids,
                                       "unreadable answer", retries, payment_hash=payment_hash)
            result = _dig(data, "data", result_key)
            result = result if isinstance(result, dict) else {}
            if "errors" in data and result.get("status") != "SUCCESS":
                top = data.get("errors")
                top = [e if isinstance(e, dict) else {"message": str(e)}
                       for e in (top if isinstance(top, list) else [top])] or [{}]
                msg = top[0].get("message") or "Unknown GraphQL error"
                if not result:
                    # No payload at all: the mutation may never have run.
                    plain = friendly_error(msg)
                    if plain:
                        return refused(plain)      # refused before any send
                    if _refused_before_send(top):
                        return failure(msg)        # parse / validation / auth: nothing ran
                # Anything else (raised while the mutation ran) may have come
                # after the payment started: never a definite failure.
                return self._reconcile(address, amount_sats, first_sent_at, known_tx_ids, msg,
                                       retries, payment_hash=payment_hash)

            status = result.get("status") or ""
            status = status if isinstance(status, str) else ""
            errors = result.get("errors") or []
            errors = [e if isinstance(e, dict) else {"message": str(e)}
                      for e in (errors if isinstance(errors, list) else [errors])]
            transaction = result.get("transaction")
            transaction = transaction if isinstance(transaction, dict) else {}

            if status == "SUCCESS":
                # Blink says the money moved: paid, whatever else it says.
                try:
                    fee = int(transaction.get("settlementFee") or 0)
                except (TypeError, ValueError):
                    fee = None
                return PayResult(
                    outcome=Outcome.SUCCESS,
                    tx_id=transaction.get("id") or "unknown",
                    fee_sats=fee,
                    settled_at=_now_iso(),
                )

            error_msg = (errors[0].get("message", "Unknown error") if errors
                         else f"Blink returned status {status} with no error")

            # A known refusal (API key or wallet limit, missing scope): Blink
            # checks these BEFORE attempting the payment, so nothing moved.
            plain = (friendly_error(error_msg, str(errors[0].get("code") or ""))
                     if (status == "FAILURE" and errors) else None)
            if plain:
                return refused(plain)

            # Only FAILURE *with a reason* is definite. PENDING/ALREADY_PAID, a
            # status this code doesn't know, a non-success with no error, or an
            # unknown-outcome message → reconcile.
            if status != "FAILURE" or not errors or is_unknown_outcome_error(error_msg):
                return self._reconcile(address, amount_sats, first_sent_at, known_tx_ids, error_msg,
                                       retries, payment_hash=payment_hash,
                                       already_paid=status == "ALREADY_PAID")

            # FAILURE with a transient reason: Blink's own verdict nothing moved, retry.
            if is_retryable_error(error_msg) and attempt < self.max_retries:
                self._backoff(attempt)
                retries += 1
                continue

            return failure(error_msg)

        return failure("exhausted retries")  # pragma: no cover

    def _backoff(self, attempt: int) -> None:
        self._sleep(self.retry_backoff * (2 ** attempt))

    # -- reconcile ---------------------------------------------------------
    def _reconcile(self, address: str, amount_sats: int, first_sent_at: float,
                   known_tx_ids: frozenset, reason: str, retries: int,
                   payment_hash: str = "", already_paid: bool = False) -> PayResult:
        """Unknown outcome. NEVER resends. With the invoice's payment hash, asks
        the wallet about exactly that payment (``status``); without one, looks
        for an unrecorded send of this amount (exactly one match → SUCCESS)."""
        log.warning("❓ Unknown outcome paying %s (%s) – checking wallet; will NOT resend",
                    address, reason)

        if not self.reconcile:
            return self._unknown(reason, first_sent_at, retries,
                                  "reconcile disabled; wallet not checked")

        if payment_hash and already_paid:
            # This invoice was paid BEFORE this send (a retry only ever follows
            # a definite failure, and each resend fetches a fresh invoice): a
            # payee re-sent an invoice this wallet already paid. That payment
            # is not this row's - held for the user, never credited.
            return self._unknown(reason, first_sent_at, retries,
                                 "that invoice was paid before this send")

        if payment_hash:
            # By hash, never by amount + time: another payout (or app) paying
            # the same amount from this wallet must not be taken for this row.
            ws = None
            for _look in (1, 2):
                if self.reconcile_delay:
                    self._sleep(self.reconcile_delay)
                ws = self.status(payment_hash, amount_sats)
                if ws.outcome is Outcome.SUCCESS and ws.created_at is None:
                    # The same rule as a held row's wallet check: no date, no
                    # time test (Blink always dates a transaction; say so).
                    log.warning("Blink gave no payment date for a settled send")
                if ws.outcome is Outcome.SUCCESS and (
                        ws.tx_id in known_tx_ids
                        or (ws.created_at is not None
                            and ws.created_at < first_sent_at - _SEND_TIME_SLACK_SECONDS)):
                    # A payee re-sent an invoice this wallet paid before
                    # (ALREADY_PAID): that old payment is not this row's.
                    ws = WalletStatus(outcome=Outcome.UNKNOWN,
                                      detail="that invoice was paid before this send")
                    break
                if ws.outcome is Outcome.SUCCESS:
                    log.info("Recovered from the wallet by payment hash: %s", address)
                    return PayResult(outcome=Outcome.SUCCESS, tx_id=ws.tx_id or "",
                                     fee_sats=ws.fee_sats or 0, settled_at=_now_iso(),
                                     reconciled=True)
            return self._unknown(reason, first_sent_at, retries,
                                 (ws.detail if ws is not None else "") or "not settled")

        found: Dict[str, Any] = {"status": "none"}
        for look in (1, 2):
            if self.reconcile_delay:
                self._sleep(self.reconcile_delay)
            found = self._find_unrecorded_payment(address, amount_sats, first_sent_at, known_tx_ids)
            if found["status"] == "found":
                log.info("✅ Recovered from wallet history (look %s): %s", look, address)
                return PayResult(
                    outcome=Outcome.SUCCESS,
                    tx_id=found["transaction_id"],
                    fee_sats=found.get("fee_sats", 0),
                    settled_at=_now_iso(),
                    reconciled=True,
                )
            if found["status"] in ("ambiguous", "error"):
                break  # a second look will not make this clearer

        if found["status"] == "pending":
            detail = f"payment {found.get('transaction_id')} still pending in Blink"
        elif found["status"] == "none":
            detail = "the wallet shows no matching payment, but that does not prove none was sent"
        else:
            detail = found.get("error") or f"{found.get('count')} unrecorded matching payments"
        return self._unknown(reason, first_sent_at, retries, detail)

    @staticmethod
    def _unknown(reason: str, first_sent_at: float, retries: int, detail: str) -> PayResult:
        return PayResult(
            outcome=Outcome.UNKNOWN,
            error=f"Outcome unknown after '{reason}' ({detail}). Check the wallet before retrying.",
            first_sent_at=first_sent_at or None,
        )

    def _find_unrecorded_payment(self, address: str, amount_sats: int,
                                 sent_at: float, known_tx_ids: frozenset) -> Dict[str, Any]:
        """Search the wallet's recent transactions for a send of `amount_sats` to
        `address`, made at/after `sent_at`, whose tx id is not already recorded."""
        addr_user, _, addr_domain = address.lower().partition("@")
        earliest = sent_at - 5  # a few seconds of clock slack

        nodes: List[Dict[str, Any]] = []
        after = None
        reached_back = False
        try:
            for _page in range(max(1, self.reconcile_pages)):
                resp = self._gql(_HISTORY_QUERY, {"after": after}, timeout=20.0)
                if resp.status_code != 200:
                    return {"status": "error", "error": f"wallet history HTTP {resp.status_code}"}
                try:
                    data = resp.json()
                except ValueError:
                    return {"status": "error", "error": "wallet history unreadable"}
                if not isinstance(data, dict):
                    return {"status": "error", "error": "wallet history unreadable"}
                if "errors" in data:
                    return {"status": "error", "error": "wallet history GraphQL error"}
                wallet = _pick_wallet(data, self.config.wallet_id)
                if wallet is None:
                    return {"status": "error", "error": "wallet not in history response"}
                txs = wallet.get("transactions")
                txs = txs if isinstance(txs, dict) else {}
                edges = txs.get("edges")
                edges = edges if isinstance(edges, list) else []
                batch = [e["node"] for e in edges
                         if isinstance(e, dict) and isinstance(e.get("node"), dict)]
                nodes += batch
                page_info = txs.get("pageInfo")
                page_info = page_info if isinstance(page_info, dict) else {}
                try:
                    oldest = min(int(n.get("createdAt", 0)) for n in batch) if batch else None
                except (TypeError, ValueError):
                    oldest = None
                if not page_info.get("hasNextPage") or (oldest is not None and oldest < earliest):
                    reached_back = True
                    break
                after = page_info.get("endCursor")
                if not after:
                    reached_back = True
                    break
        except httpx.HTTPError as exc:
            return {"status": "error", "error": f"wallet history unreachable: {type(exc).__name__}"}

        if not reached_back:
            return {"status": "error",
                    "error": f"wallet history not read back far enough ({self.reconcile_pages} page(s))"}

        # A FAILED Lightning attempt is booked as a debit then a credit for the same
        # payment hash. A refunded hash never counts as the send landing.
        refunded_hashes = {
            (n.get("initiationVia") or {}).get("paymentHash")
            for n in nodes
            if n.get("direction") == "RECEIVE" and (n.get("initiationVia") or {}).get("paymentHash")
        }

        matches: List[Dict[str, Any]] = []
        unmatched_pending: List[Dict[str, Any]] = []
        for node in nodes:
            if node.get("direction") != "SEND":
                continue
            if node.get("status") not in ("SUCCESS", "PENDING"):
                continue
            payment_hash = (node.get("initiationVia") or {}).get("paymentHash")
            if payment_hash and payment_hash in refunded_hashes:
                continue
            try:
                if int(node.get("createdAt", 0)) < earliest:
                    continue
                # settlementAmount is everything that left the wallet: amount PLUS fee.
                sent_out = abs(int(node.get("settlementAmount", 0)))
                fee = abs(int(node.get("settlementFee") or 0))
                amount_matches = sent_out - fee == int(amount_sats)
            except (TypeError, ValueError):
                continue
            tx_id = str(node.get("id") or "")
            if not amount_matches:
                if node.get("status") == "PENDING" and tx_id not in known_tx_ids:
                    unmatched_pending.append(node)
                continue
            counterparty = self._counterparty(node)
            if counterparty is not None:
                # Intraledger: Blink names the recipient, so hold it to the address.
                if addr_domain != "blink.sv" or counterparty.lower() != addr_user:
                    continue
            if tx_id in known_tx_ids:
                continue  # an earlier recorded payout, not this one
            matches.append(node)

        if not matches:
            if unmatched_pending:
                return {"status": "pending", "transaction_id": str(unmatched_pending[0].get("id"))}
            return {"status": "none"}
        if len(matches) > 1:
            return {"status": "ambiguous", "count": len(matches)}

        node = matches[0]
        if node.get("status") == "PENDING":
            return {"status": "pending", "transaction_id": str(node.get("id"))}
        return {"status": "found",
                "transaction_id": str(node.get("id")),
                "fee_sats": int(node.get("settlementFee") or 0)}

    @staticmethod
    def _counterparty(node: Dict[str, Any]) -> Optional[str]:
        for key in ("settlementVia", "initiationVia"):
            via = node.get(key) or {}
            username = via.get("counterPartyUsername")
            if username:
                return str(username)
        return None
