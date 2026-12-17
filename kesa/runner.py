"""Live run orchestration.

Walks the plan in input order and, for each row that should be paid:

  1. writes a ``sending`` marker to the results CSV BEFORE the money moves, so a
     crash mid-send leaves a held row that resume will never auto-resend;
  2. calls the backend once, with every tx id already recorded so a reconcile can
     tell a new send from an old one;
  3. records the classified outcome, then writes the whole results CSV atomically.

Rows already ``paid`` are skipped; ``unknown``/``sending`` rows are held (never
auto-resent); only ``failed`` (and ``skipped``) rows are retried. A balance
precheck refuses to start if the wallet cannot cover the total plus the fee
buffer (fails closed). Each address is looked up (LUD-16) just before its row's
invoice, never all at once up front; a failed lookup skips that row.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Set

from .config import parse_wait_seconds
from .csv_io import (ResultRecord, collect_tx_ids, load_results, results_bytes,
                     write_results)
from .fees import FeeBuffer, resolve_fee_buffer
from pathlib import Path

from . import held as held_mod
from . import runlock
from .backends import capitalised, wallet_label, wallet_ref
from .backends.base import Lookup, lookup_is_fresh
from .models import (UNKNOWNS_IN_A_ROW, WALLET_SILENT_NOTE, NO_ANSWER_MARK, HELD_STATUSES, PAYABLE_PRIOR_STATUSES, STATUS_FAILED, STATUS_GIVEN_UP,
                     STATUS_MOVED, address_domain, not_tried_note,
                     STATUS_PAID, STATUS_SENDING, STATUS_SKIPPED, STATUS_UNKNOWN, Outcome,
                     PayResult, PayoutRow)
from .planner import (Plan, PlanStopped, build_plan, format_plan, lookup_address,
                      lookup_problem, review_fingerprint, reused_lookup)
from .report import FEE_NOTE, WaitText, report_path_for, write_report

log = logging.getLogger("kesa.runner")

_STOP_POLL_SECONDS = 0.25


def _sleep(seconds: int, stop: threading.Event) -> None:
    """The wait between payments; it ends within a slice once ``stop`` is set.
    Plain ``time.sleep`` slices and ``is_set`` (which takes no lock), never
    ``stop.wait``: the CLI's Ctrl-C handler sets ``stop`` on this same thread,
    and could otherwise interrupt a wait holding the event's lock and freeze.
    (Tests replace it.)"""
    end = time.monotonic() + seconds
    while not stop.is_set():
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, _STOP_POLL_SECONDS))


STOPPED_BEFORE_START = "Stopped. Nothing was sent."


class PreflightError(Exception):
    """Raised when the run must not start (bad balance, unreadable wallet).
    Nothing has been sent or written when it is raised.

    ``kind`` says which check refused (one of the ``PREFLIGHT_*`` names), so an
    app can word it its own way; ``need`` / ``have`` (sats) are set for a low
    balance and ``why`` for an unreadable one (the backend's own reason).
    ``short`` says what was short for a low balance: "wallet" (its balance),
    "budget" (the connection's budget, lower than the balance), or "" when the
    wallet only reports one figure that may already have its own limit taken off
    (Minibits: no get_budget, its balance is what the limit allows)."""

    def __init__(self, message: str, *, kind: str = "", need: Optional[int] = None,
                 have: Optional[int] = None, why: str = "", short: str = "wallet"):
        super().__init__(message)
        self.kind = kind
        self.need = need
        self.have = have
        self.why = why
        self.short = short


PREFLIGHT_STALE = "stale"            # the payout changed since it was reviewed
PREFLIGHT_FEE = "fee"                # the fee buffer setting is not valid
PREFLIGHT_WAIT = "wait"              # the wait between payments setting is not valid
PREFLIGHT_STOPPED = "stopped"        # stopped (Stop / Ctrl-C) before the first row
PREFLIGHT_NO_BALANCE = "no-balance"  # the wallet balance could not be read
PREFLIGHT_LOW_BALANCE = "low"        # the wallet cannot cover the payout + buffer
PREFLIGHT_LOCKED = "locked"          # another run / settle holds this file's lock
PREFLIGHT_UNMERGED = "unmerged"      # an earlier run left unrecorded outcomes aside
PREFLIGHT_MISMATCH = "mismatch"      # the input no longer matches its results file


STALE_REVIEW_MESSAGE = "This payout changed since you reviewed it. Review it again."


class ResultsChangedError(Exception):
    """Another (lock-less) writer changed the results file during this run. The
    run stops before its next send. ``side_file`` is set when this run's last
    outcome could not be merged and was written there instead."""

    def __init__(self, message: str, *, side_file: Optional[Path] = None):
        super().__init__(message)
        self.side_file = side_file


def _file_bytes(path) -> Optional[bytes]:
    try:
        return Path(path).read_bytes()
    except FileNotFoundError:
        return None


@dataclass
class RunSummary:
    paid: int = 0
    failed: int = 0
    unknown: int = 0
    skipped: int = 0
    already_paid: int = 0
    held: int = 0
    wallet_paid: int = 0      # held rows the wallet check found settled
    wallet_failed: int = 0    # held rows it found failed (retried next run)
    reconciled: int = 0
    total_paid_sats: int = 0
    total_fees_sats: int = 0
    # Recipient provider -> rows not tried because it kept refusing (in ``failed``).
    not_tried: Dict[str, int] = field(default_factory=dict)
    # Stopped on request (between rows): rows this run would have sent but
    # didn't reach, left unsent for a resume. None when it was not stopped.
    stopped_unsent: Optional[int] = None
    send_error: bool = False  # stopped because a send went wrong, not on request
    wallet_silent: bool = False  # stopped: UNKNOWNS_IN_A_ROW sends got no answer
    fees_unreported: int = 0  # paid rows whose wallet reported no fee
    fee_note: bool = False    # an NWC wallet paid a row: say its fees are its own word

    def as_lines(self) -> List[str]:
        if self.fees_unreported and self.fees_unreported >= self.paid:
            fees = "fees not reported"
        else:
            fees = f"{self.total_fees_sats:,} sats fees reported" + (
                f", {self.fees_unreported} not reported" if self.fees_unreported else "")
        lines = [
            "",
            "  Run summary",
            "  " + "─" * 40,
            f"  paid          : {self.paid}  ({self.total_paid_sats:,} sats, {fees})",
        ]
        if self.fee_note:
            lines.append(f"  ({FEE_NOTE})")
        if self.reconciled:
            lines.append(f"  (recovered via wallet history: {self.reconciled})")
        lines += [
            f"  failed        : {self.failed}  (resend-eligible)",
            f"  unknown ❓     : {self.unknown}  (NOT resent – check wallet)",
            f"  skipped       : {self.skipped}  (invalid)",
            f"  already paid  : {self.already_paid}  (skipped)",
            f"  held (❓/sending): {self.held}  (carried over; NOT resent)",
        ]
        for domain, n in sorted(self.not_tried.items()):
            lines.append(f"  not tried     : {n} to {domain}  (failed above; the recipients' "
                         "provider kept refusing – resume later; a longer --wait can help)")
        if self.stopped_unsent:
            why = ("a send went wrong – check the held row, then resume" if self.send_error
                   else f"{UNKNOWNS_IN_A_ROW} payments in a row got no answer from the "
                        "wallet – check them, then resume" if self.wallet_silent
                   else "you stopped the run – resume to send them")
            lines.append(f"  stopped       : {self.stopped_unsent} not sent  ({why})")
        if self.wallet_paid or self.wallet_failed:
            lines.append(f"  held, wallet checked: {self.wallet_paid} paid, "
                         f"{self.wallet_failed} failed (retried next run)")
        lines.append("")
        return lines


def _result_for_prior(item) -> ResultRecord:
    """Carry an existing results record forward unchanged."""
    rec = ResultRecord(row=item.row)
    rec.status = item.prior_status or ""
    # Preserve prior tx/fee/settled/error from the loaded record if present.
    prior = getattr(item, "_prior_rec", None)
    if prior is not None:
        rec.tx_id = prior.tx_id
        rec.fee_sats = prior.fee_sats
        rec.settled_at = prior.settled_at
        rec.error = prior.error
        rec.payment_hash = prior.payment_hash
        rec.invoice_expires_at = prior.invoice_expires_at
        rec.attempted_at = prior.attempted_at
        rec.wallet = prior.wallet
    return rec


def _iso_utc(epoch: Optional[int]) -> str:
    if epoch is None:
        return ""
    try:
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return ""


def _settle_held_with_wallet(plan: Plan, records: List[ResultRecord], backend,
                             summary: "RunSummary", emit, show=None) -> Set[int]:
    """Ask the wallet about each held row that has a recorded payment hash.

    Read-only towards the wallet: nothing is sent. Settled -> ``paid`` (never
    paid again). Failed, and final (``held.failed_final_after``) -> ``failed``, which the NEXT run
    retries (never this one: the user reviewed it as held, not as to pay).
    Pending, not found, an error, or no hash -> the row stays held, untouched.
    Returns the plan indices whose held status was settled here.
    """
    settled: Set[int] = set()
    status_fn = getattr(backend, "status", None)
    if status_fn is None:
        return settled
    wallet_name = wallet_label(backend)
    for idx, item in enumerate(plan.items):
        rec = records[idx]
        if not item.valid or item.prior_status not in HELD_STATUSES or not rec.payment_hash:
            continue
        others = [r for j, r in enumerate(records) if j != idx]
        if show is not None:
            show(idx, "Checking wallet…")
        try:
            ws = status_fn(rec.payment_hash, item.row.amount_sats)
            outcome, message = held_mod.wallet_verdict(ws, rec.invoice_expires_at,
                                                       attempted_at=rec.attempted_at)
            why = held_mod.not_this_rows(rec.payment_hash, ws, others)
            if outcome == held_mod.OUTCOME_NOT_SENT and not why:
                # A wallet that never saw this send can't say it failed.
                why = _other_wallet(rec, backend)
            if why:
                outcome, message = None, why
        except Exception:
            emit(f"  [{idx+1}] held – could not ask the wallet; NOT resending")
            continue
        if outcome is None:
            emit(f"  [{idx+1}] held – {message} NOT resending: {item.row.address}")
            continue
        for col, value in held_mod.verdict_updates(
                outcome, rec.status, rec.error, datetime.now(timezone.utc),
                wallet=ws, wallet_name=wallet_name).items():
            setattr(rec, col, value)
        if outcome == held_mod.OUTCOME_SENT:
            summary.wallet_paid += 1
            emit(f"  [{idx+1}] held → paid (confirmed by {wallet_name}): {item.row.address}")
        else:
            summary.wallet_failed += 1
            emit(f"  [{idx+1}] held → failed ({wallet_name}); retried on the next run: "
                 f"{item.row.address}")
        settled.add(idx)
    return settled


# What a person can still do when Kesa won't resend a row: never a dead end.
_GIVE_UP_HOW = ("give up on it (in the app: Answer yourself \u2192 Give up on it; or "
                "kesa resolve <file> <row> given-up): it is never sent from this payout, "
                "and you can pay this person in a new one, knowing that if this payment "
                "did go through, they\u2019re paid twice")
_WENT_OUT_HOW = ("mark it \u201cIt went out\u201d (or kesa resolve <file> <row> sent)")
_WAY_OUT = (f"If it was paid, {_WENT_OUT_HOW}. If you can\u2019t tell, you can "
            f"{_GIVE_UP_HOW}.")
_FROM_ANOTHER = "This row was sent from another wallet or connection"


def _after_limit(rec: ResultRecord, why: str, now: Optional[float] = None) -> tuple:
    """When the wallet can't settle a row the PERSON marked "It didn't go out"
    (it can't be asked, another wallet or connection made the send, its "no
    record" proves nothing, or its "failed" has no usable invoice expiry or
    send time): the person's password-confirmed mark decides, but only once
    the payment can no longer go through at all - ``held.LONGEST_PAYMENT_SECONDS``
    (30 days) after its send started. An expired invoice is not enough: a
    payment already on its way can still complete after the invoice expires.

    Until then the row is held; the hold clears the mark, so the person marks
    it again after the time shown. With no usable send time recorded (older
    rows, or one dated in the future) the row is held and the message says
    what the person can do instead: the invoice's expiry never stands in for
    it, as the payee chose it."""
    release = held_mod.release_after_limit(rec.attempted_at)
    if release is None:
        return "hold", (f"{why.rstrip('.')}. Kesa has no usable record of when this payment was "
                        "sent, so it can't tell when it can no longer go through, and "
                        f"marking it again won't release it. {_WAY_OUT}")
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    if now >= release:
        return "send", None
    return "hold", (f"{why.rstrip('.')}. A Lightning payment can take up to 30 days to "
                    f"finish, so this one could still go through until "
                    f"{held_mod.when_words(release)}. Mark it \u201cIt didn\u2019t go "
                    "out\u201d again after that.")


def _confirm_not_sent(rec: ResultRecord, amount_sats: int, others: List[ResultRecord],
                      backend) -> tuple:
    """Before resending a row a PERSON marked "It didn't go out", ask the
    wallet about that row's last payment (its recorded hash): a wrong answer
    must not pay anyone twice. Returns ("send", None), ("paid", status), or
    ("hold", why). ``why`` is written into the results file: it always says
    what the person can do next.

      the wallet shows this very payment (pending, paid without proof,
        another amount, an unclear record)       -> hold, whichever wallet
      paid with proof                            -> paid
      another wallet or connection made the send:
        no record / failed / can't be asked      -> after the 30-day limit
        an error or no answer                    -> hold, try again later
      can't be asked                             -> after the 30-day limit
      no record: final for a backend whose record is complete
        (``not_found_is_final``, Blink)          -> send
        any other (NWC)                          -> after the 30-day limit
      failed: once final (its invoice has expired
        and a day has passed since the send)     -> send
        no usable expiry or send time            -> after the 30-day limit
      anything else                              -> hold, try again later
    A marked row with no recorded hash (an older results file) can't be
    looked up at all: the 30-day limit decides it, as for a wallet that can't
    be asked. A row not marked by a person is sent as before."""
    if not held_mod.user_marked_not_sent(rec.error):
        return "send", None
    if not rec.payment_hash:
        return _after_limit(rec, "Kesa has no payment hash for this row to look it up by")
    status_fn = getattr(backend, "status", None)
    if status_fn is None:
        return _after_limit(rec, "Your wallet can't look payments up")
    try:
        ws = status_fn(rec.payment_hash, amount_sats)
    except Exception:
        return "hold", f"The wallet could not be asked. Try again later. {_WAY_OUT}"
    detail = (ws.detail or "").strip().rstrip(".")
    if ws.outcome is not Outcome.SUCCESS and ws.knows_payment:
        # The wallet shows this very payment: never overridden by a mark.
        return "hold", (f"{detail}. Kesa won\u2019t resend it while your wallet shows this "
                        f"payment. Check it there: if it was paid, {_WENT_OUT_HOW}; once "
                        "it has failed or been cancelled, check again (Check with your "
                        "wallet, or resume this payout). If "
                        "it never changes, settle it with your wallet first if you can; "
                        f"otherwise you can {_GIVE_UP_HOW}.")
    if ws.outcome is not Outcome.SUCCESS:
        if _other_wallet(rec, backend):
            if ws.not_found or ws.cannot_check or ws.outcome is Outcome.FAILURE:
                # That wallet never saw this send: only time can settle it.
                return _after_limit(rec, _FROM_ANOTHER)
            # The wallet connected now couldn't be asked properly: it might be
            # the same wallet through a new connection, hiding a record.
            return "hold", (f"{_FROM_ANOTHER}, and the wallet connected now couldn\u2019t "
                            f"say ({detail or 'no answer'}). Try again later. {_WAY_OUT}")
        if ws.cannot_check:
            return _after_limit(rec, "Your wallet can't look payments up")
        if ws.no_answer:
            # Some wallets never answer lookups: "try again later" would be a
            # dead end. Still held - silence is never proof it didn't go out.
            return "hold", (f"it {NO_ANSWER_MARK}, and some wallets never do. If its "
                            f"history shows the payment failed, {_GIVE_UP_HOW}. If it was "
                            f"paid, {_WENT_OUT_HOW}.")
    if ws.not_found:
        if getattr(backend, "not_found_is_final", False):
            return "send", None                # its record is complete (Blink)
        # Some wallets can't look up payments they made, and some record one
        # only once it completes: "no record" is never proof on its own.
        return _after_limit(rec, "Your wallet has no record of it, but that isn't proof "
                                 "it didn't go out")
    if ws.outcome is Outcome.FAILURE:
        outcome, message = held_mod.wallet_verdict(ws, rec.invoice_expires_at,
                                                   attempted_at=rec.attempted_at)
        if outcome == held_mod.OUTCOME_NOT_SENT:
            return "send", None
        final = held_mod.row_failed_final_after(rec.invoice_expires_at, rec.attempted_at)
        late = _after_limit(rec, "Your wallet says it failed")
        limit = held_mod.release_after_limit(rec.attempted_at)
        if final is None or limit is None or late[0] == "send":
            # No usable expiry (too far off to record) or send time (none, or
            # dated in the future): the 30-day limit, or the way out, ends it.
            return late
        # Whichever comes first is when it can be released: say that one.
        return late if limit < final else ("hold", message)
    if ws.outcome is Outcome.SUCCESS:
        outcome, message = held_mod.wallet_verdict(ws, rec.invoice_expires_at,
                                                   attempted_at=rec.attempted_at)
        why = held_mod.not_this_rows(rec.payment_hash, ws, others)
        if outcome == held_mod.OUTCOME_SENT and not why:
            return "paid", ws
        return "hold", f"{(why or message).rstrip('.')}. {_WAY_OUT}"
    return "hold", f"{detail or 'No answer from the wallet'}. Try again later. {_WAY_OUT}"


def _other_wallet(rec: ResultRecord, backend) -> str:
    return held_mod.other_wallet(rec.wallet, wallet_ref(backend),
                                 str(getattr(backend, "name", "") or ""))


# How far back the reused-invoice check reads (newest results files first).
_REUSE_SCAN_FILES = 500
_REUSE_SCAN_BYTES = 5 * 1024 * 1024


_EVIDENCE_ROWS = 20


def _other_runs(results_path, wallet: str = ""):
    """What the OTHER results files beside this one (runs/) say, read once
    when a live run starts. Read-only; unreadable files are skipped (both
    uses are extras, never the only guard). Returns:

      hashes    payment hashes of invoices sent there (not failed, skipped or
                moved). A payee's server that hands out an invoice the wallet
                already paid for another payout would otherwise have that row
                look paid with no new money moving.
      evidence  a few rows there that ``wallet`` paid: what a wallet's lookup
                can be checked against (can it see payments it made?)."""
    hashes: Set[str] = set()
    evidence: List[ResultRecord] = []
    try:
        here = Path(results_path).resolve()
        entries = [e for e in os.scandir(here.parent)
                   if e.name.endswith(".results.csv") and not e.name.startswith(".")
                   and Path(e.path).resolve() != here]
    except OSError:
        return hashes, evidence
    try:
        entries.sort(key=lambda e: e.stat().st_mtime, reverse=True)
    except OSError:
        pass
    for e in entries[:_REUSE_SCAN_FILES]:
        try:
            if e.stat().st_size > _REUSE_SCAN_BYTES:
                log.warning("Not checked for reused invoices (over %s MB): %s",
                            _REUSE_SCAN_BYTES // (1024 * 1024), e.name)
                continue
            for rec in load_results(e.path).values():
                h = (rec.payment_hash or "").strip().lower()
                if h and rec.status not in (STATUS_FAILED, STATUS_SKIPPED, STATUS_MOVED):
                    hashes.add(h)
                if (wallet and rec.status == STATUS_PAID and h and rec.wallet == wallet
                        and len(evidence) < _EVIDENCE_ROWS):
                    evidence.append(rec)
        except Exception:
            continue
    return hashes, evidence


def _check_matches(rows: List[PayoutRow], prior: Dict[str, ResultRecord],
                   results_path) -> None:
    """A live run continues a results file only for exactly the payout it was
    written for: every record there must still be a row of the input, by key,
    with the same address and amount, and no two records may share a key.
    Otherwise a changed row (or one removed, shifting the line-number keys
    of the rows after it) could be paid again - so nothing is sent."""
    try:
        whole = len(held_mod.all_rows(results_path)) == len(prior)
    except held_mod.HeldError as exc:
        raise PreflightError(f"{str(exc).replace(' Nothing changed.', '')} Nothing was sent.",
                             kind=PREFLIGHT_MISMATCH) from exc
    by_key = {r.key(): r for r in rows}
    for key, rec in prior.items():
        row = by_key.get(key)
        if row is None or (row.address.strip().lower() != rec.row.address.strip().lower()
                           or row.amount_sats != rec.row.amount_sats):
            what = "is no longer in it" if row is None else "has changed"
            raise PreflightError(
                f"This payout doesn't match its results file: row {key} {what}. "
                "Nothing was sent. Build a new payout instead of editing a sent one.",
                kind=PREFLIGHT_MISMATCH)
    if not whole:
        raise PreflightError(
            "This payout's results file has rows that can't be told apart. "
            "Nothing was sent.", kind=PREFLIGHT_MISMATCH)
    # Every run records every row of its payout up front, so a row with no
    # record is not a row this file was written for (added to the input, or
    # its record lost): it could pay someone already paid.
    missing = [r.key() for r in rows if r.key() not in prior]
    if missing:
        raise PreflightError(
            f"This payout doesn't match its results file: row {missing[0]} is new. "
            "Nothing was sent. Put only the new rows in a new payout.",
            kind=PREFLIGHT_MISMATCH)


# A recipient's provider (the domain of their Lightning address) that refuses
# invoices for this many different recipients in a row is not asked again for
# the rest of the run: its remaining rows are recorded ``failed`` (nothing was
# sent, so a resume retries them). Only refusals before any send count; an
# invoice it does hand out resets the count. Low on purpose: a provider that
# refuses three people in a row is refusing the run, and every row asked after
# that only adds to its count (a resume later, or the wait between payments,
# is the way through).
PROVIDER_REFUSALS_IN_A_ROW = 3

# Counted only when the provider answered: a host that couldn't be reached (the
# user's own connection may be down) or an error on Kesa's side neither counts
# nor resets, so the report never blames a provider that wasn't asked.
_UNREACHABLE = "not allowed / unreachable"
# A lookup the provider itself refused (a rate limit, a server error), not one
# about the address: counted like a refused invoice.
_PROVIDER_REFUSED_LOOKUP = re.compile(r"http (429|5\d\d)")


def _provider_refused(res) -> bool:
    return (not res.ok
            and _PROVIDER_REFUSED_LOOKUP.fullmatch((res.detail or "").strip()) is not None)


def _map_outcome(res: PayResult) -> str:
    return {
        Outcome.SUCCESS: STATUS_PAID,
        Outcome.FAILURE: STATUS_FAILED,
        Outcome.UNKNOWN: STATUS_UNKNOWN,
    }[res.outcome]


def run(
    rows: List[PayoutRow],
    backend,
    results_path,
    *,
    fee_buffer: int | FeeBuffer,
    confirm: bool,
    resolve: bool = True,
    progress: Optional[Callable[[str], None]] = None,
    report: bool = True,
    input_name: Optional[str] = None,
    expect_state: Optional[str] = None,
    exclude: Optional[Dict[str, str]] = None,
    working: Optional[Callable[[Optional[int], str], None]] = None,
    wait_seconds: int = 0,
    stop: Optional[threading.Event] = None,
    lookups: Optional[Dict[str, Lookup]] = None,
) -> tuple[Plan, Optional[RunSummary]]:
    """Execute a run (see ``_run``). A live run holds the results file's
    cross-process lock (``runlock``) from before it reads the file until it
    ends, so no other run, settle or move can touch the file meanwhile; if
    another holder has it, or an earlier run left unrecorded outcomes in a
    side file, it refuses (PreflightError) before reading or sending anything."""
    kw = dict(fee_buffer=fee_buffer, confirm=confirm, resolve=resolve, progress=progress,
              report=report, input_name=input_name, expect_state=expect_state,
              exclude=exclude, working=working, wait_seconds=wait_seconds, stop=stop,
              lookups=lookups)
    if not confirm:
        return _run(rows, backend, results_path, **kw)
    try:
        with runlock.results_lock(results_path):
            if runlock.unmerged_path(results_path).exists():
                raise PreflightError(runlock.unmerged_message(results_path) +
                                     " Nothing was sent.", kind=PREFLIGHT_UNMERGED)
            return _run(rows, backend, results_path, **kw)
    except runlock.RunLocked as exc:
        raise PreflightError(f"{exc} Nothing was sent.", kind=PREFLIGHT_LOCKED) from exc


def _run(
    rows: List[PayoutRow],
    backend,
    results_path,
    *,
    fee_buffer: int | FeeBuffer,
    confirm: bool,
    resolve: bool = True,
    progress: Optional[Callable[[str], None]] = None,
    report: bool = True,
    input_name: Optional[str] = None,
    expect_state: Optional[str] = None,
    exclude: Optional[Dict[str, str]] = None,
    working: Optional[Callable[[Optional[int], str], None]] = None,
    wait_seconds: int = 0,
    stop: Optional[threading.Event] = None,
    lookups: Optional[Dict[str, Lookup]] = None,
) -> tuple[Plan, Optional[RunSummary]]:
    """Execute a run. With confirm=False this only builds (and returns) the plan.

    Returns (plan, summary). summary is None for a dry run. When `report` is set,
    a live HTML report is (re)written beside the results CSV after every row.

    ``fee_buffer`` is a flat int, or a FeeBuffer worked out here from THIS plan
    (the rows this run will actually send), so the precheck always uses the
    buffer for exactly what is about to go out.
    ``expect_state`` (the GUI's Review fingerprint, see
    ``planner.review_fingerprint``): a live run refuses to start (PreflightError,
    nothing sent) unless the payout and its results file are still exactly what
    the user reviewed.
    ``exclude`` (row key -> reason): rows the review showed as NOT to be sent
    (the GUI's address check). They are recorded ``skipped`` and never sent,
    even if they would resolve now; part of the ``expect_state`` fingerprint.
    ``working`` (row index or None, text) is told what a live run is doing
    before each slow step (the balance, a wallet check, a row's lookup,
    fetching an invoice), for
    display only: the app shows it on that row. It never decides anything.
    A dry run's preview report doesn't read the wallet's balance; a live run
    reads it once, for the precheck.
    ``wait_seconds`` (the setting): how long a live run waits before each
    payment after the first, before asking for its invoice. 0: no wait.
    ``stop`` (set by the app's Stop button or a first Ctrl-C): the run stops
    BETWEEN rows - before it looks the next row's address up, asks for its
    invoice or marks it (or straight after that lookup) - and
    ends a wait at once. A row already marked ``sending`` always gets its
    outcome recorded first, so a stop never leaves a held row. Rows not reached
    keep their record as it was (pending ones stay pending); a resume sends them.
    ``resolve`` (default True): a dry run looks every address up (LUD-16) for
    its plan; a live run looks each one up just before that row's invoice,
    and skips the row (``skipped``, nothing sent) when the lookup fails or the
    amount is outside the address's limits. False (``--no-resolve``): no
    lookup step; the invoice request still looks the address up itself.
    ``lookups`` (the app's send only; the CLI never passes it): successful
    address lookups the app's Check addresses made moments ago, from the app's
    memory (never a form), each with the time it was made. They are seeded
    into ``backend`` and a row's lookup uses them instead of asking again,
    only while each is under ``RESOLVE_REUSE_SECONDS`` old (counted from the
    check); the invoice request then reuses them too. Every invoice check
    still runs.
    """
    emit = progress or (lambda _m: None)
    tell = working or (lambda _i, _t: None)
    stop = stop if stop is not None else threading.Event()
    try:
        wait_seconds = parse_wait_seconds(wait_seconds)
    except ValueError as exc:
        raise PreflightError(f"{exc}. Nothing was sent.", kind=PREFLIGHT_WAIT) from exc
    report_path = report_path_for(results_path) if report else None
    iname = input_name or Path(results_path).name

    loaded = _file_bytes(results_path)       # the file exactly as this run read it
    prior = load_results(results_path)
    if confirm and loaded is not None:
        _check_matches(rows, prior, results_path)
    if (confirm and expect_state is not None
            and review_fingerprint(rows, prior, exclude) != expect_state):
        raise PreflightError(STALE_REVIEW_MESSAGE, kind=PREFLIGHT_STALE)
    seed = getattr(backend, "seed_lookups", None)
    seeded = bool(lookups and resolve and seed is not None)
    if seeded:
        seed(lookups)
    # A live run looks each address up just before its own payment (in the
    # loop below), never all at once here: a long run (a wait between
    # payments, overnight) would outlive its lookups and ask every payee's
    # server twice, and a burst of lookups is hard on those servers. So its
    # plan only carries the amounts, the statuses and the review's exclusions.
    # The dry run still looks every address up, so bad ones show before a send.
    look_up = confirm and resolve
    try:
        plan = build_plan(rows, backend, prior=prior, resolve=resolve and not confirm,
                          exclude=exclude, should_stop=stop.is_set if confirm else None,
                          reuse=backend.reusable_lookup if seeded and not confirm else None)
    except PlanStopped:
        raise PreflightError(STOPPED_BEFORE_START, kind=PREFLIGHT_STOPPED) from None
    # Stash the full prior record on each item so carried-forward rows keep their tx/fee.
    for item in plan.items:
        item.__dict__["_prior_rec"] = prior.get(item.row.key())

    try:
        fee_basis = fee_buffer.basis() if isinstance(fee_buffer, FeeBuffer) else ""
        fee_buffer = resolve_fee_buffer(fee_buffer, plan)
    except ValueError as exc:
        raise PreflightError(f"The fee buffer setting is not valid: {exc}. Nothing was sent.",
                             kind=PREFLIGHT_FEE) from exc

    if not confirm:
        # Dry run: write a plan-preview report. It auto-refreshes so a page opened
        # on the preview transitions into the live run by itself (no manual reload).
        # A payout that already has a run keeps that run's report.
        if report_path is not None and loaded is None:
            preview = [_result_for_prior(it) for it in plan.items]
            try:
                write_report(report_path, preview, input_name=iname, live=False,
                             running=False, fee_buffer=fee_buffer,
                             auto_refresh=True)
            except Exception:
                pass        # display only: the dry run's plan is still shown
        return plan, None  # caller prints the plan

    # -- balance precheck (fail closed) -----------------------------------
    # Every row this run may send counts: it looks each address up only just
    # before that row's payment, so it can't yet know which will be skipped.
    required = plan.total_to_pay_sats + fee_buffer
    if stop.is_set():
        raise PreflightError(STOPPED_BEFORE_START, kind=PREFLIGHT_STOPPED)
    tell(None, "Reading your wallet balance…")
    balance = backend.balance()
    if stop.is_set():
        # Stopped while starting (the balance read is all a live run does
        # before its first row): back to Review, nothing written or sent.
        raise PreflightError(STOPPED_BEFORE_START, kind=PREFLIGHT_STOPPED)
    if balance is None:
        why = str(getattr(backend, "last_error", "") or "")
        raise PreflightError(
            "Could not read your wallet balance. Nothing was sent. "
            + (why or "Check the backend credentials and connectivity."),
            kind=PREFLIGHT_NO_BALANCE, why=why)
    if balance < required:
        # An NWC balance is the lower of the wallet's balance and what is left of
        # the connection's budget: say which one is short. A wallet that reports
        # no budget may cap its balance answer itself, so then say neither.
        if not hasattr(backend, "budget_sats"):
            short = "wallet"                                  # Blink: no budgets
        elif backend.budget_sats is None:
            short = ""
        else:
            short = "budget" if backend.budget_sats == balance else "wallet"
        need = (f"need {required:,} sats "
                f"({plan.total_to_pay_sats:,} + {fee_buffer:,} fee buffer)")
        raise PreflightError(
            {"budget": f"Not enough left on this connection's budget: {need}, "
                       f"{balance:,} left. Nothing was sent. Raise the budget in your "
                       "wallet and run it again.",
             "wallet": f"Not enough in your wallet: {need}, you have {balance:,}. "
                       "Nothing was sent. Top up and run it again.",
             "": f"Not enough to send: {need}, your wallet allows {balance:,}. "
                 "Nothing was sent. Top up, or raise its limit for Kesa."}[short],
            kind=PREFLIGHT_LOW_BALANCE, need=required, have=balance, short=short)

    # Print the plan BEFORE any money moves, then execute.
    emit(format_plan(plan, live=True, fee_buffer=fee_buffer, balance=balance,
                     fee_basis=fee_basis))
    emit("  Executing…\n")

    # -- build the full record list in input order ------------------------
    records: List[ResultRecord] = [_result_for_prior(it) for it in plan.items]
    summary = RunSummary()

    # Only this run writes the results file from here on. Before its first write
    # and before every send, the file must still be exactly what it read or last
    # wrote: anything else means another writer (a second process resuming it,
    # a row moved or marked meanwhile) and this run's view is stale - sending
    # from it could pay a row twice. A cross-process lock is the full fix.
    last_written = [loaded]
    side_written: List[Optional[Path]] = [None]
    report_failed = [False, False]               # [a write failed, said so]
    snapshot: Dict[int, Dict[str, str]] = {}     # each row as this run last wrote it

    def _unchanged(where: str) -> None:
        if _file_bytes(results_path) != last_written[0]:
            raise ResultsChangedError(
                "The results file was changed by something else during this run "
                f"({where}). Stopped before sending. Check it, then resume.")

    def _merge_row(idx: int) -> bool:
        """Another writer changed the file: write ONLY row ``idx`` (this run's
        latest outcome for it) into the file as it is now, keeping everything
        the other writer recorded - and only if that writer left THIS row
        exactly as this run last wrote it. Otherwise (it recorded something for
        the row too, the row can't be matched, or two rows share a key) the
        file is left alone and the record goes to ``<results>.unmerged.csv``."""
        mine = records[idx]
        try:
            current = _file_bytes(results_path)
            on_disk = list(load_results(results_path).values())
            whole = len(held_mod.all_rows(results_path)) == len(on_disk)   # no key collisions
            hits = [j for j, r in enumerate(on_disk)
                    if r.row.key() == mine.row.key()
                    and r.row.address.strip().lower() == mine.row.address.strip().lower()
                    and r.row.amount_sats == mine.row.amount_sats]
            if (current is not None and whole and len(hits) == 1 and idx in snapshot
                    and on_disk[hits[0]].to_dict() == snapshot[idx]
                    and _file_bytes(results_path) == current):
                on_disk[hits[0]] = mine
                # Replaced only if the file is still exactly what was checked.
                held_mod._atomic_replace(Path(results_path), results_bytes(on_disk),
                                         expect=current)
                return True
        except Exception:
            # Anything odd about the other writer's file (unreadable, not
            # UTF-8, not a results file): never lose the outcome - side file.
            pass
        side = runlock.unmerged_path(results_path)
        write_results(side, list(load_results(side).values()) + [mine])
        side_written[0] = side
        return False

    def _persist(running: bool = True, row: Optional[int] = None) -> None:
        if _file_bytes(results_path) != last_written[0]:
            # Another writer changed the file since our last write. Never write
            # our whole (stale) list over it: record only the row we just
            # changed (money may have moved for it), then stop.
            if row is not None:
                merged = _merge_row(row)
                emit(f"  [{row+1}] results file changed by another writer – this row "
                     + ("merged into it" if merged else "kept in the .unmerged.csv file"))
            side = side_written[0]
            raise ResultsChangedError(
                "Something else changed this run's results file. Stopped before "
                "sending more. "
                + (runlock.unmerged_message(results_path) if side is not None
                   else "Check it, then resume."), side_file=side)
        # The bytes we wrote, not a re-read: a foreign write landing right
        # after ours must never be taken for ours.
        last_written[0] = write_results(results_path, records)
        snapshot.clear()
        snapshot.update({j: r.to_dict() for j, r in enumerate(records)})
        if report_path is not None:
            # The results file (written above) is the record; the report only
            # shows it. A report that can't be written (a sync client or
            # antivirus holding it) must never stop a run - above all right
            # after a row's ``sending`` mark, before its payment.
            why = _report(final=not running, running=running,
                          stopped_unsent=None if running else summary.stopped_unsent)
            if why and not running:
                emit(f"  Couldn't update the report file ({why}), so it may be out of "
                     "date. The results file is up to date.")
            elif why and not report_failed[1]:
                report_failed[1] = True
                emit(f"  Couldn't update the report file ({why}). The results file is "
                     "up to date, and the run goes on.")
        tell(None, "")

    def _report(*, final: bool = False, **kw) -> str:
        """Write the report; never raises. Returns "" or the error's type name
        (never its text). While writes are failing (a program holding the
        file open), they try once, so a run never keeps waiting on it -
        except the final one, which shows the outcome."""
        try:
            write_report(report_path, records, input_name=iname, live=True,
                         fee_buffer=fee_buffer,
                         tries=None if final or not report_failed[0] else 1, **kw)
            report_failed[0] = False             # free again: full tries
            return ""
        except Exception as exc:
            report_failed[0] = True
            return type(exc).__name__

    def _show(idx: int, text: str, until: Optional[float] = None) -> None:
        """Display only: say what this row is waiting on. Writes the report,
        never the results file. ``until`` (wall clock): when this step ends;
        the report counts the text's seconds down to it."""
        if until is not None:
            text = WaitText(text, until)
        if report_path is not None:
            _report(running=True, working=(idx, text))   # never stops a run
        tell(idx, text)

    # -- held rows with a recorded payment hash: ask the wallet (read-only) --
    prepare = getattr(backend, "prepare", None)
    pay_prepared = getattr(backend, "pay_prepared", None)
    settled = _settle_held_with_wallet(plan, records, backend, summary, emit, show=tell)
    tell(None, "")

    try:
        _unchanged("before the first write")
    except ResultsChangedError as exc:      # nothing written or sent yet
        raise PreflightError(STALE_REVIEW_MESSAGE if expect_state is not None else str(exc),
                             kind=PREFLIGHT_STALE) from exc
    _persist()  # initial state (all pending), so the page has something to show
    used_elsewhere, evidence = _other_runs(results_path, wallet_ref(backend))
    # What a wallet's lookup can be checked against: this run's own rows (as
    # they are paid) and a few from earlier payouts.
    give_evidence = getattr(backend, "set_evidence", None)
    if give_evidence is not None:
        give_evidence(records, evidence)

    # Per recipient provider: invoice requests refused in a row, and the ones
    # that refused too often (never asked again this run).
    refusals: Dict[str, Set[str]] = {}
    tripped: Set[str] = set()
    # Rows whose send raised unexpectedly: after one, nothing more is sent.
    halted: List[int] = []
    # Sends in a row whose outcome is unknown. One is a slow route and never
    # stops the run; UNKNOWNS_IN_A_ROW in a row is most likely the wallet
    # itself not answering, and every later row would be held too (each one
    # needing Give up or a 30-day wait). Then the run stops: rows not reached
    # stay unsent, and a resume sends them once the wallet answers again.
    unknown_streak = 0
    silent_row: List[int] = []    # the row that tripped it (its note waits for a row left)
    # Rows a person marked "It didn't go out" that this run's check
    # (``_confirm_not_sent``) released: the wallet confirmed it, or the 30-day
    # limit has passed. Their mark has done its job.
    released: Set[int] = set()
    asked_before = False       # an invoice (or a payment) was asked for this run
    # This run's failed lookups (exact address -> (monotonic time, result)):
    # the same address listed again is skipped without asking its server
    # again, for as long as a successful lookup would be reused.
    failed_lookups: Dict[str, Lookup] = {}

    def _known_failure(address: str):
        hit = failed_lookups.get(address)
        return hit[1] if hit is not None and lookup_is_fresh(hit[0]) else None

    def _refused(domain: str, address: str) -> None:
        """The provider ``domain`` refused ``address``. Distinct recipients
        only: one address listed many times never stops its other recipients."""
        streak = refusals.setdefault(domain, set())
        streak.add(address.strip().lower())
        if len(streak) >= PROVIDER_REFUSALS_IN_A_ROW and domain not in tripped:
            tripped.add(domain)
            emit(f"  {domain} refused {len(streak)} invoices in a row – "
                 "not asking it again this run. A longer wait between "
                 "payments can help.")

    def _not_sent_stopped(idx: int) -> None:
        """Stopped on request: row ``idx`` (one this run would send) keeps its
        record unchanged - nothing asked, marked or sent - and is counted, so
        the summary and the report say how many a resume will send."""
        if summary.stopped_unsent is None:
            summary.stopped_unsent = 0
            if summary.wallet_silent and silent_row:
                # Said only now that a row is actually left for a resume: a stop
                # on the last rows to send promises nothing.
                trip = records[silent_row[0]]
                trip.error = (f"{trip.error} " if trip.error else "") + WALLET_SILENT_NOTE
                _persist(row=silent_row[0])
                emit(f"  Stopped after row {silent_row[0]+1}: {UNKNOWNS_IN_A_ROW} payments "
                     "in a row got no answer from the wallet. Check them in your wallet, "
                     "then resume to send the rest.")
            else:
                emit(f"  Stopped before row {idx+1} – not sending any more. Resume to "
                     "send the rest.")
        summary.stopped_unsent += 1

    def _not_payable(idx: int, item, reason: str, *, refresh: bool = False) -> None:
        """Row ``idx`` is not sent (an exclusion, a changed input, or a failed
        lookup): recorded ``skipped`` with ``reason``, which a resume retries.
        Nothing is sent. ``refresh``: write the files even when the record is
        kept, so the row's "Looking up…" step is cleared."""
        prior_rec = item.__dict__.get("_prior_rec")
        marked = bool(prior_rec is not None and idx not in released
                      and held_mod.user_marked_not_sent(prior_rec.error))
        if prior_rec is not None and (item.prior_status not in PAYABLE_PRIOR_STATUSES
                                      or marked):
            # Never overwrite a paid, held, moved or given-up record with
            # ``skipped`` (a later run would pay it again): keep it exactly
            # as recorded. Nor a row a person marked "It didn't go out" that
            # this run hasn't checked (an exclusion, a changed input):
            # ``skipped`` would wipe that mark, and with it the wallet check
            # a resume makes (``_confirm_not_sent``) and the block on moving
            # it (``held.movable``) - its first payment may still be on its way.
            # Once the check released it (``released``), its lookup failing is
            # an ordinary skip: Fix failed rows can then move it.
            records[idx] = prior_rec
            summary.skipped += 1
            if refresh:
                _persist(row=idx)
            emit(f"  [{idx+1}] not sent (invalid), kept as {item.prior_status}: "
                 f"{item.row.address} – {reason}")
            return
        rec = records[idx]
        rec.status = STATUS_SKIPPED
        rec.error = reason
        summary.skipped += 1
        _persist(row=idx)
        emit(f"  [{idx+1}] skipped (invalid): {item.row.address} – {reason}")

    # The per-row lookup reuses a fresh one when the backend holds it (the
    # app's Check addresses, seeded above, or this run's own for the address).
    reusable = getattr(backend, "reusable_lookup", None) if look_up else None

    for idx, item in enumerate(plan.items):
        rec = records[idx]

        if not item.valid:
            _not_payable(idx, item, item.reason)
            continue

        if item.prior_status in (STATUS_PAID,):
            summary.already_paid += 1
            emit(f"  [{idx+1}] already paid: {item.row.address}")
            continue

        if item.prior_status == STATUS_MOVED:
            # Moved to a new payout to be fixed there: that payout owns it now.
            # Never sent here; its record is carried forward unchanged.
            emit(f"  [{idx+1}] moved to another payout – not sent here: {item.row.address}")
            continue

        if item.prior_status == STATUS_GIVEN_UP:
            # The user gave up on it: never sent from this payout, record kept.
            emit(f"  [{idx+1}] given up by you – not sent here: {item.row.address}")
            continue

        if item.prior_status in HELD_STATUSES:
            # Held rows are NEVER sent in this run - not even one the wallet
            # check just found failed (it is now ``failed``, retried on the
            # NEXT run, after the user has reviewed it as to pay).
            if idx in settled:
                continue
            summary.held += 1
            emit(f"  [{idx+1}] held ({item.prior_status}) – NOT resending: {item.row.address}")
            continue

        if item.prior_status not in PAYABLE_PRIOR_STATUSES:
            # A status this version does not know: it might have been paid, so
            # it is held like one, and its record carried forward unchanged.
            summary.held += 1
            emit(f"  [{idx+1}] status {item.prior_status!r} not recognised – NOT sending: "
                 f"{item.row.address}")
            continue

        # -- stopped (Stop / Ctrl-C): between rows only, before anything is ---
        # asked of anyone for this row. The rows above (paid, held, invalid...)
        # are still counted as usual; every row from here on is left unsent.
        # The same after a send broke unexpectedly (``halted``).
        if stop.is_set() or halted or summary.wallet_silent:
            _not_sent_stopped(idx)
            continue

        # -- a row a person marked "It didn't go out": the wallet decides -----
        if rec.payment_hash and held_mod.user_marked_not_sent(rec.error):
            _show(idx, "Checking wallet…")
        try:
            verdict, about = _confirm_not_sent(rec, item.row.amount_sats,
                                               [r for j, r in enumerate(records) if j != idx],
                                               backend)
        except Exception as exc:              # never resend on an error here
            log.error("Wallet check failed: %s", type(exc).__name__)
            verdict, about = "hold", ("Kesa couldn't finish checking it. Try again "
                                      f"later. {_WAY_OUT}")
        if verdict == "send" and held_mod.user_marked_not_sent(rec.error):
            released.add(idx)
        if verdict != "send":
            wallet_name = wallet_label(backend)
            if verdict == "paid":
                for col, value in held_mod.verdict_updates(
                        held_mod.OUTCOME_SENT, rec.status, rec.error,
                        datetime.now(timezone.utc), wallet=about,
                        wallet_name=wallet_name).items():
                    setattr(rec, col, value)
                summary.wallet_paid += 1
                emit(f"  [{idx+1}] not resent – {wallet_name} shows it paid: {item.row.address}")
            else:
                # Pending or unclear: held for the user again, never resent.
                rec.status = STATUS_UNKNOWN
                rec.error = f"{capitalised(wallet_name)} could not confirm it didn't go out: {about}"
                summary.unknown += 1
                emit(f"  [{idx+1}] held – {rec.error}: {item.row.address}")
            _persist(row=idx)
            continue

        # -- fetch the invoice first: no money moves here --------------------
        # Its payment hash is written WITH the ``sending`` mark, so a row left
        # held can be looked up in the wallet later. A backend without the two
        # halves is paid in one call, as before (its rows carry no hash).
        two_step = prepare is not None and pay_prepared is not None
        prepared = None
        stopped = str(getattr(backend, "stopped_reason", "") or "")
        if stopped:
            # The wallet definitely refused an earlier payment in this run (its
            # budget, balance or permissions): nothing more is asked of anyone,
            # not even the payee's server for an invoice.
            rec.status = STATUS_FAILED
            rec.error = f"Not sent: the wallet refused an earlier payment in this run. {stopped}"
            rec.payment_hash = rec.invoice_expires_at = ""
            summary.failed += 1
            _persist(row=idx)
            emit(f"  [{idx+1}] ❌ not sent: {stopped}")
            continue
        domain = address_domain(item.row.address)
        if domain and domain in tripped:
            # The recipient's provider kept refusing: it is not asked again,
            # and nothing is sent. A definite failure: a resume retries it.
            rec.status = STATUS_FAILED
            rec.error = not_tried_note(domain, PROVIDER_REFUSALS_IN_A_ROW)
            rec.payment_hash = rec.invoice_expires_at = ""
            summary.failed += 1
            summary.not_tried[domain] = summary.not_tried.get(domain, 0) + 1
            _persist(row=idx)
            emit(f"  [{idx+1}] ❌ not tried ({domain} kept refusing): {item.row.address}")
            continue
        # -- the wait between payments (the setting), before this row's ask --
        # Only between rows that ask: a row skipped, held or not tried above
        # never waits. Nothing is marked or sent before or during the wait.
        # A row already known not to be payable - its address failed this
        # run's own lookup moments ago, or a fresh lookup puts the amount
        # outside its limits - is skipped here, asking no one and never waiting.
        if look_up:
            known = (_known_failure(item.row.address)
                     or reused_lookup(reusable, item.row.address))
            problem = lookup_problem(item.row, known) if known is not None else ""
            if problem:
                _not_payable(idx, item, problem, refresh=True)
                continue
        if asked_before and wait_seconds:
            # The report counts this down by itself from when it ends.
            _show(idx, f"Waiting {wait_seconds} s…", until=time.time() + wait_seconds)
            _sleep(wait_seconds, stop)
        if stop.is_set():
            _not_sent_stopped(idx)
            continue
        asked_before = True
        # -- look the address up (LUD-16), just before its invoice ------------
        # Only here, after the checks above: a run the wallet stopped, a Stop,
        # or a provider that kept refusing asks no payee's server anything,
        # lookups included. The wait comes first, so lookups are spaced out
        # too. A lookup still fresh (under RESOLVE_REUSE_SECONDS old) is used
        # as it is, and the invoice request reuses this one.
        # A failed lookup, or an amount outside the address's limits, skips
        # the row (nothing sent; a resume retries it) and the run carries on.
        # A failure about the address (no such user, a 404, its limits) never
        # counts toward the provider's refusals: three typos must never stop a
        # provider's other payees. Only the provider refusing outright (http
        # 429 or 5xx) counts, as a refused invoice does, so a provider that
        # starts rate-limiting mid-run is still not asked for every row.
        if look_up:
            found = reused_lookup(reusable, item.row.address)
            if found is None:
                _show(idx, "Looking up…")
                found = lookup_address(backend, item.row.address)
                if not found.ok:
                    failed_lookups[item.row.address] = (time.monotonic(), found)
            if stop.is_set():                 # pressed during the lookup
                tell(None, "")
                _not_sent_stopped(idx)
                continue
            problem = lookup_problem(item.row, found)
            if problem:
                _not_payable(idx, item, problem, refresh=True)
                if domain and _provider_refused(found):
                    _refused(domain, item.row.address)
                continue
        if two_step:
            _show(idx, "Getting invoice…")
            try:
                prepared, reason = prepare(item.row.address, item.row.amount_sats,
                                           item.row.memo)
            except Exception as exc:          # nothing was sent: a definite failure
                prepared, reason = None, f"could not fetch the invoice ({type(exc).__name__})"
                answered = False              # Kesa's side: never the provider's fault
            else:
                answered = prepared is not None or _UNREACHABLE not in (reason or "")
            if prepared is not None and prepared.payment_hash and any(
                    j != idx and r.payment_hash == prepared.payment_hash
                    for j, r in enumerate(records)):
                # Some LNURL servers hand out the same invoice twice. Paying it
                # again could not pay this row, and a later wallet check would
                # credit this row with the other row's payment. Nothing sent.
                prepared, reason = None, held_mod.SHARED_INVOICE
            if (prepared is not None and prepared.payment_hash
                    and prepared.payment_hash.lower() in used_elsewhere):
                # The same, across payouts: an invoice already sent for another
                # payout. A wallet may answer it with the old payment's proof,
                # and this row would look paid with nothing new sent.
                prepared, reason = None, held_mod.INVOICE_USED_BEFORE
            if prepared is None:
                rec.status = STATUS_FAILED
                rec.error = reason or "could not fetch the invoice"
                rec.payment_hash = rec.invoice_expires_at = ""   # no invoice this time
                summary.failed += 1
                _persist(row=idx)
                emit(f"  [{idx+1}] ❌ failed: {rec.error}")
                if domain and answered:
                    _refused(domain, item.row.address)
                continue
            if domain:
                refusals.pop(domain, None)    # it answered: the count starts again

        _unchanged(f"before row {idx+1}")

        # -- mark before send (with the hash of the invoice about to be paid) --
        # The hash is always overwritten, never carried from an earlier attempt:
        # a stale hash would point a later wallet check at the wrong payment.
        rec.status = STATUS_SENDING
        rec.error = ""
        rec.payment_hash = prepared.payment_hash if prepared is not None else ""
        rec.invoice_expires_at = (_iso_utc(prepared.expires_at)
                                  if prepared is not None and prepared.payment_hash else "")
        rec.attempted_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rec.wallet = wallet_ref(backend)     # only this wallet can later say "not sent"
        _persist(row=idx)
        emit(f"  [{idx+1}] sending {item.row.amount_sats:,} sats → {item.row.address} …")

        known = frozenset(collect_tx_ids(records))
        try:
            if two_step:
                res = pay_prepared(prepared, item.row.address, item.row.amount_sats,
                                   known_tx_ids=known)
            else:
                res = backend.pay(item.row.address, item.row.amount_sats, item.row.memo,
                                  known_tx_ids=known)
        except Exception as exc:
            # The row is already marked ``sending``, so Kesa can't know whether
            # anything went out: UNKNOWN, held, never resent. Whatever broke
            # may break every later row too, so the run stops after this one
            # (rows not reached keep their record; a resume sends them).
            log.error("Sending failed unexpectedly: %s", type(exc).__name__)
            res = PayResult(outcome=Outcome.UNKNOWN,
                            error=f"Something went wrong while sending "
                                  f"({type(exc).__name__}), so Kesa can't tell whether "
                                  f"it went out. Check your wallet. {_WAY_OUT}")
            halted.append(idx)
            summary.send_error = True

        rec.status = _map_outcome(res)
        rec.tx_id = res.tx_id or ""
        rec.fee_sats = str(res.fee_sats) if res.fee_sats is not None else ""
        rec.settled_at = res.settled_at or ""
        rec.error = res.error or ""
        _persist(row=idx)

        unknown_streak = unknown_streak + 1 if res.outcome is Outcome.UNKNOWN else 0
        if unknown_streak >= UNKNOWNS_IN_A_ROW and not halted and not summary.wallet_silent:
            summary.wallet_silent = True
            silent_row.append(idx)

        if res.outcome is Outcome.SUCCESS:
            summary.paid += 1
            summary.total_paid_sats += item.row.amount_sats
            summary.total_fees_sats += int(res.fee_sats or 0)
            summary.fees_unreported += res.fee_sats is None
            summary.fee_note = summary.fee_note or rec.wallet.startswith("nwc:")
            if res.reconciled:
                summary.reconciled += 1
            emit(f"  [{idx+1}] ✅ paid (tx {res.tx_id})"
                 + ("  [recovered from wallet]" if res.reconciled else ""))
        elif res.outcome is Outcome.FAILURE:
            summary.failed += 1
            emit(f"  [{idx+1}] ❌ failed: {res.error}")
        else:  # UNKNOWN
            summary.unknown += 1
            emit(f"  [{idx+1}] ❓ UNKNOWN – left for manual resolution: {res.error}")
        if halted:
            emit(f"  Stopped after row {idx+1}: sending it went wrong unexpectedly.")

    _persist(running=False)  # final state: stops the auto-refresh, shows "complete"
    return plan, summary
