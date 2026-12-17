"""Resolve a HELD row by hand, after the user has checked their wallet.

A row left ``sending`` (the run stopped mid-send) or ``unknown`` (no definite
answer) is HELD: the runner never resends it, because the money may have moved.
Only a human looking at their own wallet can settle it. This module records
that human answer in the results CSV, and nothing else:

  * "sent"     -> ``paid``   (never paid again; no tx id, a dated note)
  * "not-sent" -> ``failed`` (the NEXT resume retries it through the normal,
                              confirm + password gated send)

It never sends, never builds a backend and never calls the runner. It changes
ONE row (its status and note; fee and settled time cleared; any tx id kept, so a
reconcile still knows it), only if that row is still held, only after the row's
identity (id, or position + address + amount) matches, and writes the file
atomically. Every other row and column is carried through unchanged.
"""

from __future__ import annotations

import csv
import io
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import runlock, timefmt
from .csv_io import (_ADDRESS_KEYS, _AMOUNT_KEYS, _ID_KEYS, _MEMO_KEYS, _norm,
                     _pick, load_results, replace_durably)
from .models import (HELD_STATUSES, MOVABLE_STATUSES, STATUS_FAILED, STATUS_GIVEN_UP,
                     STATUS_MOVED, STATUS_PAID, Outcome, WalletStatus)

OUTCOME_SENT = "sent"
OUTCOME_NOT_SENT = "not-sent"
# The person's own call for a held row Kesa can't settle: never sent from this
# payout again, whatever happened to it (status ``given-up``). Only a person
# makes it (never a wallet answer), always with the password.
OUTCOME_GIVEN_UP = "given-up"
OUTCOMES = (OUTCOME_SENT, OUTCOME_NOT_SENT, OUTCOME_GIVEN_UP)

GIVEN_UP_RISK = ("If that payment still went through, paying this person again in "
                 "another payout pays them twice.")

# A results CSV is small; refuse anything absurd rather than read it whole.
MAX_BYTES = 5 * 1024 * 1024

# Columns the runner writes and this module may change.
_RESULT_COLS = ("status", "tx_id", "fee_sats", "settled_at", "error")


class HeldError(Exception):
    """The row was NOT changed. The message is safe to show the user."""


@dataclass
class HeldRow:
    index: int            # 1-based position, numbered exactly as load_results does
    row_id: str
    address: str
    amount_sats: int
    memo: str
    status: str
    error: str
    tx_id: str = ""
    payment_hash: str = ""
    invoice_expires_at: str = ""
    attempted_at: str = ""
    wallet: str = ""


def _amount(raw: str) -> Optional[int]:
    try:
        return int((raw or "").strip().replace(",", "").replace("_", ""))
    except ValueError:
        return None


def _parse(data: bytes) -> Tuple[List[str], List[dict], Dict[str, Optional[str]]]:
    """Parse results-CSV bytes. Returns (fieldnames, raw rows, column map).

    Raw rows keep every original column; nothing is normalised, so a rewrite
    carries each untouched value through as it was.
    """
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HeldError("This results file is not valid UTF-8. Nothing changed.")
    reader = csv.DictReader(io.StringIO(text, newline=""))
    fields = list(reader.fieldnames or [])
    if not fields:
        raise HeldError("This results file is empty. Nothing changed.")
    if any(c not in fields for c in _RESULT_COLS):
        raise HeldError("This is not a Kesa results file. Nothing changed.")
    header_map = {_norm(h): h for h in fields}
    cols = {"address": _pick(header_map, _ADDRESS_KEYS),
            "amount": _pick(header_map, _AMOUNT_KEYS),
            "memo": _pick(header_map, _MEMO_KEYS),
            "id": _pick(header_map, _ID_KEYS)}
    if not cols["address"] or not cols["amount"]:
        raise HeldError("This is not a Kesa results file. Nothing changed.")
    rows = []
    for raw in reader:
        # More cells than header columns, or fewer (a missing status would
        # read as "never sent"): malformed.
        if None in raw or any(v is None for v in raw.values()):
            raise HeldError("This results file has a malformed row. Nothing changed.")
        rows.append(raw)
    return fields, rows, cols


def _numbered(rows: List[dict], cols) -> List[Tuple[int, dict]]:
    """(index, raw) for each data row, numbered exactly as ``load_results`` does
    (by position: rows with no address and no amount are skipped, not counted)."""
    out = []
    for raw in rows:
        address = (raw.get(cols["address"]) or "").strip()
        amount_raw = (raw.get(cols["amount"]) or "").strip()
        if not address and not amount_raw:
            continue
        out.append((len(out) + 1, raw))
    return out


def _row_of(i: int, raw: dict, cols) -> HeldRow:
    return HeldRow(
        index=i,
        row_id=(raw.get(cols["id"]) or "").strip() if cols["id"] else "",
        address=(raw.get(cols["address"]) or "").strip(),
        amount_sats=_amount(raw.get(cols["amount"]) or "") or 0,
        memo=(raw.get(cols["memo"]) or "").strip() if cols["memo"] else "",
        status=(raw.get("status") or "").strip(),
        error=(raw.get("error") or "").strip(),
        tx_id=(raw.get("tx_id") or "").strip(),
        payment_hash=(raw.get("payment_hash") or "").strip(),
        invoice_expires_at=(raw.get("invoice_expires_at") or "").strip(),
        attempted_at=(raw.get("attempted_at") or "").strip(),
        wallet=(raw.get("wallet") or "").strip())


def _read_bytes(path: Path) -> bytes:
    try:
        if path.stat().st_size > MAX_BYTES:
            raise HeldError("This results file is too large. Nothing changed.")
        return path.read_bytes()
    except FileNotFoundError:
        raise HeldError("No such results file. Nothing changed.")
    except OSError:
        raise HeldError("Could not read the results file. Nothing changed.")


def read_row(path: str | Path, index: int) -> Optional[HeldRow]:
    """The row at ``index`` (1-based, as numbered by load_results), or None."""
    _fields, rows, cols = _parse(_read_bytes(Path(path)))
    for i, raw in _numbered(rows, cols):
        if i == index:
            return _row_of(i, raw, cols)
    return None


def all_rows(path: str | Path) -> List[HeldRow]:
    """Every data row, numbered as load_results does. Read-only."""
    _fields, rows, cols = _parse(_read_bytes(Path(path)))
    return [_row_of(i, raw, cols) for i, raw in _numbered(rows, cols)]


def held_rows(path: str | Path) -> List[HeldRow]:
    """Every row currently held (``sending`` / ``unknown``). Read-only."""
    return [r for r in all_rows(path) if r.status in HELD_STATUSES]


def _utc(epoch: float) -> datetime:
    """``epoch`` as a UTC datetime, on every platform (Windows can't convert
    dates after the year 3000 the usual way); clamped to the year 9999."""
    try:
        return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=float(epoch))
    except (OverflowError, ValueError):
        return datetime.max.replace(tzinfo=timezone.utc)


def _hhmm(epoch: float) -> str:
    """'Check again after 14:35 (UTC+2)': local time with its zone - this text
    is also written into the results file, which must never hold a bare local
    time."""
    when = _utc(epoch)
    try:
        return f"{timefmt.hhmm(when)} ({timefmt.zone(when)})"
    except (OverflowError, OSError, ValueError):
        return when.strftime("%Y-%m-%d %H:%M UTC")


_USER_NOT_SENT = "marked not sent after wallet check"


def _note(kind: str, prior_status: str, prior_error: str, when: datetime,
          source: str = "") -> str:
    stamp = when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    was = f"was {prior_status}" + (f": {prior_error}" if prior_error else "")
    if source:
        return f"{kind} per {source} {stamp} ({was})"
    return f"marked {kind} after wallet check {stamp} ({was})"


def user_marked_not_sent(error: str) -> bool:
    """True for a row a PERSON marked "It didn't go out" (``verdict_updates``
    without a wallet answer) - the one ``failed`` the wallet never confirmed."""
    return (error or "").startswith(_USER_NOT_SENT)


def can_give_up(status: str, error: str = "") -> bool:
    """Give up is offered for a held row, and for a row a PERSON marked "It
    didn't go out" (17 Dec 2026). Without the second, such a row had no way
    out when the resume that would pay it is refused (another run, made with
    an older Kesa, paid that person since): it can't be moved, only resumed.
    Giving up never sends anything, so it can't pay anyone twice."""
    return status in HELD_STATUSES or (status == STATUS_FAILED
                                       and user_marked_not_sent(error))


MARKED_NOT_MOVABLE = ("Rows you marked \"It didn't go out\" can't be moved: "
                      "resume this payout instead, so the wallet is checked first.")


def movable(status: str, error: str = "") -> bool:
    """Can a row be moved to a new payout ("Fix failed rows")? Only one that
    definitely didn't go out. A row a PERSON marked "It didn't go out" is not
    one yet, with a payment hash or without: its last payment may still be on
    its way, and only resuming its own payout checks it with the wallet (and
    waits out the 30-day limit when the wallet can't tell) before anything is
    sent again."""
    if status not in MOVABLE_STATUSES:
        return False
    return not user_marked_not_sent(error)


# --------------------------------------------------------------------------- #
# The wallet's own answer, looked up by the payment hash the runner recorded  #
# with the ``sending`` mark.                                                  #
# --------------------------------------------------------------------------- #
# Why an invoice's expiry matters (and why this can never pay twice):
#   * Every send pays a FRESH invoice, fetched just before it and recorded (its
#     hash and expiry) with the ``sending`` mark, before any money moves. A row
#     is only ever paid again through a NEW invoice, and only once it is
#     ``failed``.
#   * "Settled" is safe at any time: it can only stop a payment.
#   * "Failed" enables a resend, so it must be final. While the invoice is still
#     valid it may not be: another process still running that send (a CLI run
#     on the same file) retries the SAME invoice on a transient failure, and it
#     could still succeed. Once the invoice has expired nobody can pay it any
#     more (the wallet refuses an expired invoice and the recipient rejects it).
#     But the payee sets the expiry (and the invoice's timestamp): an invoice
#     can say it expired in 1970, or 30 seconds after it was made, while the
#     payee holds the payment. So a recorded failure is final only once the
#     invoice has expired AND FAILED_FINAL_FLOOR_SECONDS have passed since the
#     send started (``failed_final_after``). Only then does the row become
#     ``failed``.
#   * "Pending" is never final, even after expiry: an in-flight payment can
#     still settle. Not found, an unreadable answer, or no hash: the row stays
#     held. Absence of a record never proves that nothing went out.
#   * A row with no recorded hash (written before hashes were recorded; an
#     invoice whose hash can't be read is no longer paid) is never looked up;
#     it is settled by hand. Marked "It didn't go out", it is resent only once
#     the 30-day limit has passed, like any row the wallet can't settle.
EXPIRY_SLACK_SECONDS = 120      # clock skew between us, the wallet and the payee
# The longest a Lightning payment can stay on its way: senders usually cap a
# route's timeout at 2016 blocks - 14 days at ten minutes a block, about 19 when
# blocks are slow (as in 2021) - and some raise the cap. 30 days, counted from
# when the send started, leaves room for all of that. An expired invoice is not
# the end: a payment already on its way can still complete after it.
LONGEST_PAYMENT_SECONDS = 30 * 24 * 3600
# The least time, from when a send started, before the wallet's "failed" for it
# is final, however soon the payee's invoice says it expires. A day: a payee can
# hold a payment on its way (a hold invoice) until the last hop's timeout, which
# it also chooses (the invoice's ``c``); a day covers 144 blocks, above what
# receiving nodes set by default (BOLT 11: 18 blocks, about 3 hours; LND: 80,
# about 13), so an ordinary payee's node can't outlast it, and an invoice that
# says it expires in 1970 or after 30 seconds changes nothing. A payee that
# sets a large ``c`` on purpose (up to the sender's cap of about 2016 blocks)
# can hold longer: that, with a wallet that says "failed" while its payment
# is still out, is the accepted limit "a wallet's own 'failed' is trusted"
# (docs/security.md). Longer would delay every genuinely failed payment.
FAILED_FINAL_FLOOR_SECONDS = 24 * 3600


def release_after_limit(attempted_at: str, *,
                        now: Optional[float] = None) -> Optional[float]:
    """When a held payment can no longer go through at all, as epoch seconds:
    its send time plus LONGEST_PAYMENT_SECONDS. None when no send time is
    recorded, or it is dated in the future (this computer's clock was wrong
    when it sent): the invoice's expiry never stands in for it, as the payee
    chose it."""
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    tried = parse_utc(attempted_at)
    if tried is None or tried.timestamp() > now + EXPIRY_SLACK_SECONDS:
        return None                        # none, or dated in the future: not trusted
    return tried.timestamp() + LONGEST_PAYMENT_SECONDS


def failed_final_after(expires_at: Optional[float],
                       sent_at: Optional[float]) -> Optional[float]:
    """When the wallet's "failed" for a send becomes final (a resend can't pay
    twice), as epoch seconds: once the invoice has expired, and never sooner
    than FAILED_FINAL_FLOOR_SECONDS after the send started (the payee chose
    the expiry), plus the clock slack. None without both times."""
    if expires_at is None or sent_at is None:
        return None
    return max(expires_at, sent_at + FAILED_FINAL_FLOOR_SECONDS) + EXPIRY_SLACK_SECONDS


def parse_utc(value: str) -> Optional[datetime]:
    try:
        when = datetime.strptime((value or "").strip(), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return when.replace(tzinfo=timezone.utc)


SHARED_INVOICE = "The payee sent an invoice already used for another row."
INVOICE_USED_BEFORE = ("The payee sent an invoice already used in another payout. "
                       "Nothing was sent.")


def verdict_updates(outcome: str, prior_status: str, prior_error: str, when: datetime, *,
                    wallet: Optional[WalletStatus] = None,
                    wallet_name: str = "") -> Dict[str, str]:
    """The result columns to write when a held row is settled - by the user
    (``wallet`` None) or by the wallet's answer. One place for both the GUI
    (``mark_held_row``) and the runner's resume check, so they cannot drift.
    A tx id already on the row is kept unless the wallet names the payment."""
    if outcome == OUTCOME_GIVEN_UP:
        stamp = when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        was = f"was {prior_status}" + (f": {prior_error}" if prior_error else "")
        return {"status": STATUS_GIVEN_UP, "fee_sats": "", "settled_at": "",
                "error": f"given up by you {stamp} ({was})"}
    sent = outcome == OUTCOME_SENT
    source = (wallet_name or "the wallet") if wallet is not None else ""
    up = {"status": STATUS_PAID if sent else STATUS_FAILED,
          "error": _note("paid" if sent else "not sent", prior_status, prior_error,
                         when, source),
          "fee_sats": "", "settled_at": ""}
    if wallet is not None and sent:
        # The wallet's own record of the payment: keep its tx id and fee.
        if wallet.tx_id:
            up["tx_id"] = wallet.tx_id
        if wallet.fee_sats is not None:
            up["fee_sats"] = str(int(wallet.fee_sats))
        up["settled_at"] = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return up


def not_this_rows(payment_hash: str, status: WalletStatus, others) -> str:
    """Why the wallet's answer may NOT be about this row alone, else "".

    ``others`` are the file's other rows (anything with ``payment_hash`` and
    ``tx_id``). A hash another row also carries, or a settled payment whose tx
    id is already recorded on another row, would credit this row with someone
    else's payment: the row stays held for the user's own check."""
    h = (payment_hash or "").strip()
    if h and any((getattr(o, "payment_hash", "") or "").strip() == h for o in others):
        return "Another row has the same invoice. Check your wallet."
    tx = (status.tx_id or "").strip() if status.outcome is Outcome.SUCCESS else ""
    if tx and any((getattr(o, "tx_id", "") or "").strip() == tx for o in others):
        return "That payment is already recorded on another row. Check your wallet."
    return ""


OTHER_WALLET = ("This row was sent from another wallet. Check that wallet, then answer "
                "it yourself.")


def other_wallet(recorded: str, current_ref: str, current_backend: str) -> str:
    """Why a wallet's "failed" or "no such payment" says nothing about this row,
    else "": the row's last send was made from a different wallet (the one
    connected now never saw it). A row with no ``wallet`` recorded was sent
    before the column existed, always with Blink. Only ever used to HOLD a row;
    a settled answer with proof stands whichever wallet gives it."""
    from .keystore import KNOWN_BACKENDS
    recorded = (recorded or "").strip()
    if recorded:
        # No way to tell which wallet this is now: not the same one.
        return OTHER_WALLET if recorded != (current_ref or "").strip() else ""
    current = (current_backend or "blink").strip().lower()
    return OTHER_WALLET if current in KNOWN_BACKENDS and current != "blink" else ""


def row_failed_final_after(invoice_expires_at: str, attempted_at: str) -> Optional[float]:
    """``failed_final_after`` for a results row's recorded times; None when
    either is missing or unreadable."""
    expires, tried = parse_utc(invoice_expires_at), parse_utc(attempted_at)
    if expires is None or tried is None:
        return None
    return failed_final_after(expires.timestamp(), tried.timestamp())


def when_words(epoch: float) -> str:
    """'28 Nov 2026, 14:35 (UTC+2)': a full date and time with its zone (this
    text may be written into the results file and read days later)."""
    when = _utc(epoch)
    try:
        return timefmt.stamp(when)
    except (OverflowError, OSError, ValueError):
        return when.strftime("%Y-%m-%d %H:%M UTC")


# A settled send made this long before the row's send started is not it.
SEND_TIME_SLACK_SECONDS = 300


def wallet_verdict(status: WalletStatus, invoice_expires_at: str, *,
                   now: Optional[datetime] = None,
                   attempted_at: str = "") -> Tuple[Optional[str], str]:
    """(outcome, message) for one held row from the wallet's answer.

    outcome is OUTCOME_SENT (settled), OUTCOME_NOT_SENT (failed, and final:
    see ``failed_final_after``) or None: the row stays held, ``message`` says
    why.
    ``attempted_at`` (when the row's last send started): a settled payment the
    wallet dates well before it is an older payment of a reused invoice, not
    this row's - the row stays held.
    """
    now = now or datetime.now(timezone.utc)
    if status.outcome is Outcome.SUCCESS:
        tried = parse_utc(attempted_at)
        if (tried is not None and status.created_at is not None
                and status.created_at < tried.timestamp() - SEND_TIME_SLACK_SECONDS):
            return None, "That payment is older than this row's send. Check your wallet."
        return OUTCOME_SENT, "Paid."
    if status.outcome is Outcome.FAILURE:
        retry_at = row_failed_final_after(invoice_expires_at, attempted_at)
        if retry_at is None:
            return None, "The wallet says it failed. Check your wallet."
        if now.timestamp() >= retry_at:
            return OUTCOME_NOT_SENT, "Not sent."
        return None, f"The wallet says it failed. Check again after {when_words(retry_at)}."
    return None, status.detail or "No answer from the wallet."


@contextmanager
def _writer(path: Path):
    """The results file's cross-process lock (``runlock``) for one edit, and
    no edit while an earlier run's unrecorded outcomes sit in a side file."""
    try:
        with runlock.results_lock(path):
            if runlock.unmerged_path(path).exists():
                raise HeldError(runlock.unmerged_message(path) + " Nothing changed.")
            yield
    except runlock.RunLocked as exc:
        raise HeldError(f"{exc} Nothing changed.") from exc


def mark_held_row(path: str | Path, *, index: int, row_id: str, address: str,
                  amount_sats: int, outcome: str, now: Optional[datetime] = None,
                  wallet: Optional[WalletStatus] = None,
                  wallet_name: str = "", expect_hash: str = "") -> HeldRow:
    """See ``_mark_held_row``; runs under the results file's lock."""
    with _writer(Path(path)):
        return _mark_held_row(path, index=index, row_id=row_id, address=address,
                              amount_sats=amount_sats, outcome=outcome, now=now,
                              wallet=wallet,
                              wallet_name=wallet_name, expect_hash=expect_hash)


def _mark_held_row(path: str | Path, *, index: int, row_id: str, address: str,
                   amount_sats: int, outcome: str, now: Optional[datetime] = None,
                   wallet: Optional[WalletStatus] = None,
                   wallet_name: str = "", expect_hash: str = "") -> HeldRow:
    """Record the user's wallet check for ONE held row. Returns the row as written.

    Raises HeldError (and changes nothing) unless every check passes:
      * ``outcome`` is "sent" or "not-sent";
      * the row is found: by its id when it has one (unique in the file), else
        by position - and its id, address and amount all match what the user saw;
      * the row is still held (``sending`` / ``unknown``) - paid, failed,
        skipped and unsent rows are never changed - except that Give up also
        takes a row a person marked "It didn't go out" (``can_give_up``);
      * the file did not change between reading and writing.
    The write is atomic (temp file + fsync + os.replace).

    ``wallet`` (with ``expect_hash``) records the WALLET's answer instead of
    the user's: the row must still carry exactly that payment hash, the note
    names the wallet, and a settled payment keeps the wallet's tx id and fee.
    The caller decides the outcome with ``wallet_verdict``.
    """
    if outcome not in OUTCOMES:
        raise HeldError("Choose whether the payment went out. Nothing changed.")
    if outcome == OUTCOME_GIVEN_UP and wallet is not None:
        raise HeldError("Only you can give up on a row. Nothing changed.")
    path = Path(path)
    if wallet is not None and not (expect_hash or "").strip():
        raise HeldError("No payment hash to check. Nothing changed.")
    original = _read_bytes(path)
    fields, rows, cols = _parse(original)
    numbered = _numbered(rows, cols)

    want_id = (row_id or "").strip()
    keys: Dict[str, int] = {}
    for i, raw in numbered:
        rid = (raw.get(cols["id"]) or "").strip() if cols["id"] else ""
        k = rid or f"#{i}"
        keys[k] = keys.get(k, 0) + 1
    if want_id and keys.get(want_id, 0) > 1:
        raise HeldError("That row's id is not unique in this run. Nothing changed.")
    if want_id:
        hits = [(i, raw) for i, raw in numbered
                if cols["id"] and (raw.get(cols["id"]) or "").strip() == want_id]
    else:
        hits = [(i, raw) for i, raw in numbered if i == index]
    if len(hits) != 1:
        raise HeldError("That row is not in this run. Nothing changed.")
    i, raw = hits[0]
    row = _row_of(i, raw, cols)
    if keys.get(row.row_id or f"#{i}", 0) != 1:
        raise HeldError("That row's id is not unique in this run. Nothing changed.")
    if (row.row_id != want_id or row.address != (address or "").strip()
            or row.amount_sats != amount_sats or (not want_id and i != index)):
        raise HeldError("That row does not match this run. Nothing changed.")
    if outcome == OUTCOME_GIVEN_UP and wallet is None and can_give_up(row.status, row.error):
        pass                     # a held row, or one you marked "It didn't go out"
    elif row.status not in HELD_STATUSES:
        raise HeldError(f"Only held rows can be marked; this one is "
                        f"{row.status or 'not sent yet'}. Nothing changed.")
    if wallet is not None and row.payment_hash != expect_hash.strip():
        raise HeldError("That row was sent again since the check. Nothing changed.")

    when = now or datetime.now(timezone.utc)
    raw.update(verdict_updates(outcome, row.status, row.error, when, wallet=wallet,
                               wallet_name=wallet_name))

    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=fields, restval="")
    writer.writeheader()
    for r in rows:
        writer.writerow({k: ("" if v is None else v) for k, v in r.items()})
    _atomic_replace(path, buf.getvalue().encode("utf-8"), expect=original)
    return _row_of(i, raw, cols)


# --------------------------------------------------------------------------- #
# "Fix failed rows": move definitely-unsent rows out of a run, to a NEW payout #
# --------------------------------------------------------------------------- #
# Why this can never pay a row twice:
#   * Only ``failed`` / ``skipped`` rows move: nothing was sent for them (a
#     definite failure; never attempted because the address check failed; or
#     a marked row a resume's check cleared - the wallet confirmed it, or the
#     30-day limit passed - whose address then failed).
#     Paid and held rows never move.
#   * Nor does a ``failed`` row a person marked "It didn't go out", with a
#     payment hash or without (``movable``): the wallet never confirmed it, and
#     a new payout's fresh invoice would skip the wallet check (or the 30-day
#     wait) a resume makes.
#   * They become ``moved``, which no run ever pays (planner + runner), so a
#     resume of THIS run cannot pay them; only the new payout can.
#   * All or nothing, under the results file's lock, and only if the file is
#     byte-for-byte what was read:
#     a row a resume paid (or held) meanwhile is refused, and the file is
#     unchanged.
def move_rows(path: str | Path, rows, *, payout_id: str,
              now: Optional[datetime] = None) -> List[HeldRow]:
    """See ``_move_rows``; runs under the results file's lock."""
    with _writer(Path(path)):
        return _move_rows(path, rows, payout_id=payout_id, now=now)


def _move_rows(path: str | Path, rows, *, payout_id: str,
               now: Optional[datetime] = None) -> List[HeldRow]:
    """Mark ``rows`` (each ``(index, row_id, address, amount_sats)``, as shown to
    the user) ``moved`` to ``payout_id``. Returns them as they were before.

    Raises HeldError (and changes nothing) unless every row is found exactly as
    shown (by id when it has one, else by position - id, address and amount all
    matching) and is still ``failed``, ``skipped`` or never sent (``""``) - and ``movable`` (a row a
    person marked "It didn't go out" is refused: only a resume of its own
    payout resends it, after asking the wallet or the 30-day wait)."""
    path = Path(path)
    wanted = list(rows)
    if not wanted:
        raise HeldError("No rows to move. Nothing changed.")
    original = _read_bytes(path)
    fields, all_raw, cols = _parse(original)
    numbered = _numbered(all_raw, cols)
    keys: Dict[str, int] = {}
    for i, raw in numbered:
        rid = (raw.get(cols["id"]) or "").strip() if cols["id"] else ""
        k = rid or f"#{i}"
        keys[k] = keys.get(k, 0) + 1

    found: List[Tuple[int, dict]] = []
    for index, row_id, address, amount in wanted:
        want_id = (row_id or "").strip()
        if want_id:
            hits = [(i, raw) for i, raw in numbered
                    if cols["id"] and (raw.get(cols["id"]) or "").strip() == want_id]
        else:
            hits = [(i, raw) for i, raw in numbered if i == index]
        if len(hits) != 1 or keys.get(want_id or f"#{index}", 0) != 1:
            raise HeldError("A row is not in this run any more. Nothing changed.")
        i, raw = hits[0]
        row = _row_of(i, raw, cols)
        if (row.row_id != want_id or row.address != (address or "").strip()
                or row.amount_sats != amount or (not want_id and i != index)):
            raise HeldError("A row does not match this run. Nothing changed.")
        if row.status not in MOVABLE_STATUSES:
            raise HeldError(f"Row {i} is {row.status} now, not failed or unsent. "
                            "Nothing changed.")
        if not movable(row.status, row.error):
            raise HeldError(f"Row {i}: {MARKED_NOT_MOVABLE} Nothing changed.")
        if any(j == i for j, _r in found):
            raise HeldError("A row is listed twice. Nothing changed.")
        found.append((i, raw))

    before = [_row_of(i, raw, cols) for i, raw in found]
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC")
    for (i, raw), row in zip(found, before):
        was = f"was {row.status}" + (f": {row.error}" if row.error else "")
        raw["status"] = STATUS_MOVED
        raw["error"] = f"moved to payout {payout_id} {stamp} ({was})"

    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=fields, restval="")
    writer.writeheader()
    for r in all_raw:
        writer.writerow({k: ("" if v is None else v) for k, v in r.items()})
    _atomic_replace(path, buf.getvalue().encode("utf-8"), expect=original)
    return before


def _atomic_replace(path: Path, payload: bytes, *, expect: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.",
                                    suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        # Last check: the file must be exactly what was read and checked.
        try:
            if path.read_bytes() != expect:
                raise HeldError("The results file changed while marking it. "
                                "Nothing changed.")
        except OSError:
            raise HeldError("Could not read the results file. Nothing changed.")
        try:
            replace_durably(tmp_name, path)
        except OSError:
            raise HeldError("The results file is in use (open in another program?). "
                            "Close it and try again. Nothing changed.")
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def refresh_report(path: str | Path) -> None:
    """Best-effort: rewrite the run's saved HTML receipt to match the file."""
    try:
        from .report import report_path_for, write_report
        records = list(load_results(path).values())
        rp = report_path_for(path)
        if rp.exists():
            write_report(rp, records, input_name=Path(path).name, live=True,
                         running=False)
    except Exception:
        pass
