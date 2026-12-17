"""Core data types shared across Kesa.

Kept deliberately small and backend-agnostic: a payout row (an input line), the
result of resolving an address, the outcome of a single pay attempt, and the
three-way outcome enum that the whole safety model turns on.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class Outcome(str, Enum):
    """The three outcomes a single send can have. The middle one is the trap.

    SUCCESS  — the backend confirmed the money moved and gave a tx id.
    FAILURE  — the backend answered and definitely did NOT pay (bad address, no
               route, insufficient balance). Nothing moved; safe to resend.
    UNKNOWN  — we never got a definite answer (timeout, dropped connection, 5xx,
               a lock error, a non-success with no reason). The money MAY have
               moved. NEVER resent automatically — a human must check the wallet.
    """

    SUCCESS = "SUCCESS"
    FAILURE = "FAILURE"
    UNKNOWN = "UNKNOWN"


# How each outcome (and the pre-send marker) is written into the results CSV
# `status` column. These strings are the resume state, so they are stable.
STATUS_PAID = "paid"        # Outcome.SUCCESS — never paid again
STATUS_FAILED = "failed"    # Outcome.FAILURE — the ONLY status that is resent
STATUS_UNKNOWN = "unknown"  # Outcome.UNKNOWN — never resent automatically
STATUS_SENDING = "sending"  # written before the send; if seen on resume, treat as unknown
STATUS_SKIPPED = "skipped"  # validation failed (bad address / amount out of range); not sent
# A failed / skipped row the user moved to a NEW payout to fix it ("Fix failed
# rows"). Nothing was ever sent for it here, and this run never pays it again:
# the new payout owns it now. Its ``error`` names that payout.
STATUS_MOVED = "moved"
# A held row the user GAVE UP on (password-confirmed): Kesa couldn't tell
# whether its payment went out and never will send it from this payout. Its
# record stays (hash, try time), so the history stays honest. If that payment
# still completes and the person is paid again elsewhere, they're paid twice:
# the user accepted that when giving up. A later payout to the same person is
# warned about, never refused.
STATUS_GIVEN_UP = "given-up"

# Statuses that mean "do not pay this row again" on a resume.
TERMINAL_PAID_STATUSES = frozenset({STATUS_PAID})
# A row left mid-flight: never auto-resent, left for a human.
HELD_STATUSES = frozenset({STATUS_UNKNOWN, STATUS_SENDING})
# The only status eligible for an automatic resend.
RESENDABLE_STATUSES = frozenset({STATUS_FAILED})
# Definitely not sent here, so a row may be moved to a new payout to fix it.
# "" is a row the run never reached (you pressed Stop, an unexpected send error
# halted it, or the process was killed; running out of balance leaves failed
# rows instead): the runner writes ``sending`` before any send, so it was never attempted. Without
# it, a stopped run's people could only be paid by resuming it at its old
# amounts, once a new payout with them is refused (audit, 17 Dec 2026).
MOVABLE_STATUSES = frozenset({STATUS_FAILED, STATUS_SKIPPED, ""})
# The only prior statuses a run may send: never attempted (no record, or an
# empty status), a definite failure, or skipped as invalid. Anything else -
# including a status this version doesn't know (a hand edit, a newer file) -
# is never sent: unknown means it might have been paid.
PAYABLE_PRIOR_STATUSES = frozenset({None, "", STATUS_FAILED, STATUS_SKIPPED})

# A ``failed`` row the run never asked its recipient's provider about, because
# that provider (the domain of the address) kept refusing invoices: nothing was
# sent, so a resume retries it. The note starts with this.
NOT_TRIED_PREFIX = "Not tried: "


def address_domain(address: str) -> str:
    """The provider part of a Lightning address (after the last @), lowercased;
    "" when there is no @."""
    head, at, domain = (address or "").rpartition("@")
    return domain.strip().lower() if at else ""


def not_tried_note(domain: str, refusals: int) -> str:
    return (f"{NOT_TRIED_PREFIX}{domain} refused {refusals} invoices in a row. "
            "Nothing sent – resume later.")


def is_not_tried(status: str, error: str) -> bool:
    return status == STATUS_FAILED and (error or "").startswith(NOT_TRIED_PREFIX)


@dataclass
class PayoutRow:
    """One line of the input CSV."""

    address: str
    amount_sats: int
    memo: str = ""
    row_id: str = ""        # the optional `id` column; "" when absent
    line_no: int = 0        # 1-based position in the input (the resume fallback key)
    name: str = ""          # the optional `name` column: shown and carried, never a key

    def key(self) -> str:
        """Stable identity for idempotent resume.

        Prefer an explicit `id`; otherwise fall back to the 1-based line number.
        (Reordering an id-less input between runs breaks resume — documented.)
        """
        return self.row_id.strip() if self.row_id.strip() else f"#{self.line_no}"


@dataclass
class ResolveResult:
    """Outcome of resolving a Lightning address over LUD-16. No sats sent."""

    ok: bool
    detail: str = ""
    min_sats: Optional[int] = None
    max_sats: Optional[int] = None
    callback: Optional[str] = None       # LNURL-pay callback URL (to fetch an invoice)
    comment_allowed: int = 0             # LUD-12: max comment length, 0 if unsupported


@dataclass
class PayResult:
    """Outcome of a single pay attempt, as returned by a backend."""

    outcome: Outcome
    tx_id: Optional[str] = None
    fee_sats: Optional[int] = None
    settled_at: Optional[str] = None     # ISO-8601 UTC
    error: Optional[str] = None
    reconciled: bool = False             # tx id recovered from wallet history, not the send
    first_sent_at: Optional[float] = None  # epoch seconds of the first send (for a later wallet check)

    @property
    def success(self) -> bool:
        return self.outcome is Outcome.SUCCESS


@dataclass
class PreparedPayment:
    """An invoice fetched for one row, before any money moves.

    The runner records ``payment_hash`` (and when the invoice expires) in the
    results row together with the ``sending`` mark, so a row left held can later
    be looked up in the wallet by its hash. ``prepare`` refuses an invoice whose
    hash can't be read, so an empty hash comes only from a backend that pays
    in one call (its rows behave as before hashes were recorded).
    """

    bolt11: str
    payment_hash: str = ""
    expires_at: Optional[int] = None     # epoch seconds, from the invoice


@dataclass
class WalletStatus:
    """What the wallet says about one past payment, looked up by payment hash.

    SUCCESS  — it settled (tx id / fee when known).
    FAILURE  — the wallet recorded it as failed: nothing left the wallet. Only
               final once its invoice has expired and a day has passed since the
               send (see held.failed_final_after).
    UNKNOWN  — pending, not found, or the wallet could not be asked.
    """

    outcome: Outcome
    detail: str = ""
    tx_id: str = ""
    fee_sats: Optional[int] = None
    created_at: Optional[float] = None   # epoch secs the settled send was made, when known
    not_found: bool = False              # the wallet answered and has no payment with this hash
    cannot_check: bool = False           # this wallet can't be asked about payments at all
    knows_payment: bool = False          # the answer is about this very payment (pending, paid without proof, another amount)
    no_answer: bool = False              # the wallet got the lookup and never answered it


# In every text Kesa writes about a lookup the wallet never answered, so a
# page can tell such a row apart (some wallets never answer lookups).
NO_ANSWER_MARK = "didn't answer the lookup"

# Sends in a row with an unknown outcome that stop a run (Glenn, 17 Dec 2026, after
# the Fable audit). One never does - a slow route to one person - but a wallet that
# stopped answering turned every remaining row into a held row, and the ones its
# check can't find later need Give up or a 30-day wait. Two in a row cost two held
# rows when a wallet dies; two slow people next to each other just mean Resume.
UNKNOWNS_IN_A_ROW = 2
# Added to the second of them when a row is left unsent; the report shows it.
WALLET_SILENT_NOTE = (f"Kesa stopped the run here: {UNKNOWNS_IN_A_ROW} payments in a row "
                      "got no answer from the wallet. The payments after it were not "
                      "sent; resume to send them.")


@dataclass
class PlanItem:
    """A validated input row ready (or not) to pay, with its resolution."""

    row: PayoutRow
    valid: bool
    reason: str = ""                 # why invalid, when not valid
    resolve: Optional[ResolveResult] = None
    prior_status: Optional[str] = None  # status carried from an existing results CSV

    @property
    def will_pay(self) -> bool:
        """True only for rows this run would actually send."""
        if not self.valid:
            return False
        return self.prior_status in PAYABLE_PRIOR_STATUSES
