"""CSV input and the annotated results CSV.

Input columns (header row, case-insensitive, flexible order):
    address, amount_sats, memo/reference, [id]

Output = the input columns plus:
    status, tx_id, fee_sats, settled_at, error, payment_hash, invoice_expires_at,
    attempted_at, wallet

The results CSV IS the state: it is the receipt, the resume log and the
double-pay guard all at once. It is written atomically (temp file + rename)
after every row so a crash mid-run never loses a recorded outcome.
"""

from __future__ import annotations

import csv
import io
import os
import re
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from .models import PayoutRow

# Accepted header spellings -> canonical field.
_ADDRESS_KEYS = ("address", "lightning_address", "ln_address", "addr")
_AMOUNT_KEYS = ("amount_sats", "amount", "sats", "amount_sat")
_MEMO_KEYS = ("memo", "reference", "ref", "note", "description")
_ID_KEYS = ("id", "row_id", "reference_id")
_NAME_KEYS = ("name", "recipient", "full_name", "fullname")

# The columns Kesa appends to the input for the results file. ``payment_hash``
# and ``invoice_expires_at`` (the invoice being paid, recorded with the
# ``sending`` mark BEFORE the money moves) came later: a results file without
# them still reads, its rows simply have no hash to look up. ``attempted_at``
# (when the last send of the row started, written with the ``sending`` mark)
# came later still; without it a held row just shows no try time. ``wallet``
# (which wallet made the last send: a short hash, never the wallet's id or key;
# see backends.wallet_ref) came with NWC; a row without it was sent with Blink.
RESULT_FIELDS = ["status", "tx_id", "fee_sats", "settled_at", "error",
                 "payment_hash", "invoice_expires_at", "attempted_at", "wallet"]

INPUT_FIELDS = ["address", "amount_sats", "memo", "id"]


class CsvError(Exception):
    """Raised on a malformed input CSV.

    ``problems`` lists every problem found (one line each), so a file with three
    bad rows is fixed in one go; ``str(exc)`` is those lines joined.
    """

    def __init__(self, message: str = "", problems: Optional[List[str]] = None):
        self.problems = list(problems) if problems else [message]
        super().__init__("\n".join(self.problems))


class NotResultsFile(CsvError):
    """A file that should be a results file but isn't one any more: empty, no
    address, amount or ``status`` column, or a row without a cell for every
    column (saved from a spreadsheet with ``;`` between columns, or with each
    line as one cell), or not UTF-8 text."""


RESULTS_AS_PAYOUT_MESSAGE = ("This is a results file, not a payout. To resume it, use "
                             "the payout it came from.")

# At most this many problems are listed; the rest are counted.
MAX_PROBLEMS = 20


def problem_lines(problems: List[str]) -> List[str]:
    """``problems`` capped at MAX_PROBLEMS, with an "And N more." line."""
    if len(problems) <= MAX_PROBLEMS:
        return list(problems)
    more = len(problems) - MAX_PROBLEMS
    return problems[:MAX_PROBLEMS] + [f"And {more:,} more."]


def sniff_delimiter(text: str, address_keys=None) -> str:
    """``,`` unless the header only makes sense split on ``;``.

    Excel writes ``;``-separated CSVs in locales whose decimal mark is a comma
    (South Africa among them). A file is read as ``;`` only when its header has
    no address column split on commas but does split on semicolons, so every
    file that read before still reads the same way.
    """
    keys = address_keys or _ADDRESS_KEYS
    text = (text or "").lstrip("\ufeff")

    def has_address(delim: str) -> bool:
        # The header exactly as DictReader will read it (quoted newlines too).
        try:
            cells = next(csv.reader(io.StringIO(text, newline=""), delimiter=delim))
        except (csv.Error, StopIteration):
            return False
        return any(_norm(c) in keys for c in cells)

    if not has_address(",") and has_address(";"):
        return ";"
    return ","


# Whole sats: plain digits (``_`` allowed between them), or digits grouped in
# threes by commas (``1,234,567``). Anything else with a comma - ``1,5`` from a
# comma-decimal sheet - is refused, never read as 15.
# Every sat there will ever be (21 million BTC): no amount is larger.
MAX_SATS = 2_100_000_000_000_000
_SATS_RE = re.compile(r"[+-]?(?:[0-9]+(?:_[0-9]+)*|[0-9]{1,3}(?:,[0-9]{3})+)")


def parse_sats(raw: str, delimiter: str = ",") -> Optional[int]:
    """A whole, positive-or-not number of sats, or None if it isn't one.

    ``1,234`` and ``1_234`` read as 1234 in a comma CSV; ``1,5`` is refused. In a
    ``;`` CSV a comma is the decimal mark (``1,5`` = one and a half), so any
    comma there is refused.
    """
    raw = (raw or "").strip()
    if delimiter == ";" and "," in raw:
        return None
    if not _SATS_RE.fullmatch(raw):
        return None
    clean = raw.replace(",", "").replace("_", "")
    sign = -1 if clean.startswith("-") else 1
    digits = clean.lstrip("+-").lstrip("0") or "0"
    if len(digits) > 16:            # more than all the bitcoin there is (and int's limit)
        return None
    amount = sign * int(digits)
    return amount if abs(amount) <= MAX_SATS else None


def _found(fieldnames) -> str:
    names = [str(f).strip() for f in (fieldnames or []) if str(f or "").strip()]
    return ", ".join(names[:8]) + (" …" if len(names) > 8 else "") if names else "none"


def _norm(name: str) -> str:
    return (name or "").strip().lower().replace(" ", "_")


def _pick(header_map: Dict[str, str], keys) -> Optional[str]:
    for k in keys:
        if k in header_map:
            return header_map[k]
    return None


@dataclass
class ResultRecord:
    """One row of the results CSV: the input fields plus the result fields."""

    row: PayoutRow
    status: str = ""
    tx_id: str = ""
    fee_sats: str = ""
    settled_at: str = ""
    error: str = ""
    payment_hash: str = ""        # hex, of the invoice last sent for this row
    invoice_expires_at: str = ""  # ISO-8601 UTC, when that invoice expires
    attempted_at: str = ""        # ISO-8601 UTC, when the last send of it started
    wallet: str = ""              # which wallet made that send (backends.wallet_ref)

    def to_dict(self) -> Dict[str, str]:
        return {
            "name": self.row.name,
            "address": self.row.address,
            "amount_sats": str(self.row.amount_sats),
            "memo": self.row.memo,
            "id": self.row.row_id,
            "status": self.status,
            "tx_id": self.tx_id,
            "fee_sats": self.fee_sats,
            "settled_at": self.settled_at,
            "error": self.error,
            "payment_hash": self.payment_hash,
            "invoice_expires_at": self.invoice_expires_at,
            "attempted_at": self.attempted_at,
            "wallet": self.wallet,
        }


def read_payouts(path: str | Path) -> List[PayoutRow]:
    """Parse the input CSV file into PayoutRows (see ``parse_payouts``)."""
    path = Path(path)
    if not path.exists():
        raise CsvError(f"Input CSV not found: {path}")
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return parse_payouts(fh.read())


# A plausible Lightning address (LUD-16): name@domain.tld, no spaces. A format
# check only (no network). The builder's JS uses this same pattern.
ADDRESS_PATTERN = (r"[^@\s]+@(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+"
                   r"[A-Za-z][A-Za-z0-9-]*[A-Za-z0-9]")
_ADDRESS_RE = re.compile(ADDRESS_PATTERN)


def plausible_address(address: str) -> bool:
    """True when ``address`` looks like name@domain.tld (no network)."""
    return _ADDRESS_RE.fullmatch((address or "").strip()) is not None


# Text a spreadsheet would run when a results or payout CSV is opened: anything
# starting with "=", or with + - @ when it could call something ("(" or "|").
# Telegram handles (@glenn), phone numbers (+27...) and "- bonus" are fine.
def _formula(value: str) -> bool:
    return bool(value) and (value[0] == "=" or (value[0] in "+-@"
                                                and ("(" in value or "|" in value)))


# Characters that reorder text (they can make one address look like another on
# Review). Joiners used in real names and emoji (U+200C, U+200D) are fine.
_BIDI = frozenset("\u200e\u200f\u061c\u202a\u202b\u202c\u202d\u202e"
                  "\u2066\u2067\u2068\u2069")


def _hidden(value: str, *, strict: bool) -> bool:
    for c in value:
        cat = unicodedata.category(c)
        if cat == "Cc" or c in _BIDI or (strict and cat == "Cf"):
            return True
    return False


def field_problems(row: int, *, address: str = "", name: str = "", memo: str = "",
                   row_id: str = "", check_address: bool = True) -> List[str]:
    """Why a NEW row's text can't be used: control or text-reordering
    characters; an address with any hidden character or letters outside ASCII
    (they can imitate a known address); a name, memo or id a spreadsheet would
    run as a formula. Checked where a payout or roster comes in, never on one
    that already has a run (it must still resume)."""
    problems: List[str] = []
    for label, value, strict in (("address", address, True), ("name", name, False),
                                 ("memo", memo, False), ("id", row_id, False)):
        if _hidden(value, strict=strict):
            problems.append(f"Row {row}: the {label} contains a hidden or control "
                            "character.")
    # Letters outside ASCII are refused (they can imitate a known address). A
    # mistyped address is not: an old payout holding one must still open, and
    # sending fails it safely (nothing is paid).
    if check_address and address and not address.isascii():
        problems.append(f"Row {row}: the address {address!r} has letters outside "
                        "plain ASCII, which can imitate another address.")
    for label, value in (("name", name), ("memo", memo), ("id", row_id)):
        if _formula(value):
            problems.append(f"Row {row}: the {label} {value[:20]!r} would run as a "
                            "formula in a spreadsheet. Start it differently.")
    return problems


def check_new_rows(rows: List[PayoutRow]) -> None:
    """Raise CsvError if any row's text can't be used in a NEW payout (see
    ``field_problems``). Not for a payout that already has a run."""
    problems: List[str] = []
    for r in rows:
        problems += field_problems(r.line_no, address=r.address, name=r.name,
                                   memo=r.memo, row_id=r.row_id)
    if problems:
        raise CsvError(problems=problem_lines(problems))


def parse_payouts(text: str) -> List[PayoutRow]:
    """Parse payout CSV text into PayoutRows. Raises CsvError on malformed
    input, listing every bad row at once (``CsvError.problems``)."""
    if text.startswith("\ufeff"):
        text = text[1:]
    delimiter = sniff_delimiter(text)
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
    if reader.fieldnames is None:
        raise CsvError("The file is empty.")

    header_map = {_norm(h): h for h in reader.fieldnames}
    addr_col = _pick(header_map, _ADDRESS_KEYS)
    amount_col = _pick(header_map, _AMOUNT_KEYS)
    memo_col = _pick(header_map, _MEMO_KEYS)
    id_col = _pick(header_map, _ID_KEYS)
    name_col = _pick(header_map, _NAME_KEYS)

    if not addr_col or not amount_col:
        raise CsvError("Needs an address column and an amount column. "
                       f"Found: {_found(reader.fieldnames)}.")
    if "status" in header_map and "tx_id" in header_map:
        # A results file read as a payout would ignore what it records: every
        # row - paid ones too - would be paid again under a fresh results file.
        raise CsvError(RESULTS_AS_PAYOUT_MESSAGE)

    rows: List[PayoutRow] = []
    problems: List[str] = []
    position = 0          # the row's place among the payout's (non-blank) rows
    try:
        numbered = list(enumerate(reader, start=1))
    except csv.Error as exc:
        raise CsvError(f"The file couldn't be read as CSV ({exc}).")
    for i, raw in numbered:
        address = (raw.get(addr_col) or "").strip()
        amount_raw = (raw.get(amount_col) or "").strip()
        memo = (raw.get(memo_col) or "").strip() if memo_col else ""
        row_id = (raw.get(id_col) or "").strip() if id_col else ""
        name = (raw.get(name_col) or "").strip() if name_col else ""

        # Skip fully blank lines silently; they are common at a file's end.
        if not address and not amount_raw and not memo and not row_id:
            continue
        position += 1

        bad = False
        if not address:
            problems.append(f"Row {i}: missing address.")
            bad = True
        amount = parse_sats(amount_raw, delimiter)
        if amount is None:
            problems.append(f"Row {i}: {amount_raw!r} isn't a whole number of sats."
                            if amount_raw else f"Row {i}: missing amount.")
            bad = True
        elif amount <= 0:
            problems.append(f"Row {i}: amount must be positive, got {amount}.")
            bad = True
        if bad:
            continue
        # Keyed by position, not file line: a results file has no blank rows,
        # so a blank line above an id-less row must not shift its resume key.
        rows.append(PayoutRow(address=address, amount_sats=amount, memo=memo,
                              row_id=row_id, line_no=position, name=name))

    if problems:
        raise CsvError(problems=problem_lines(problems))
    if not rows:
        raise CsvError("The file has a header but no rows.")

    # Guard against ambiguous resume keys: if there is no usable id column and
    # duplicate (address, amount, memo) rows exist, the line-number fallback is the
    # only key — safe as long as the file is not reordered between runs. We only
    # hard-fail on a duplicate EXPLICIT id, which would make resume incoherent.
    seen_ids: Dict[str, int] = {}
    for r in rows:
        rid = r.row_id.strip()
        if rid and re.fullmatch(r"#[0-9]+", rid):
            problems.append(f"Row {r.line_no}: id {rid!r} looks like a row number. "
                            "Use another id.")
        elif rid:
            if rid in seen_ids:
                problems.append(
                    f"Duplicate id {rid!r} on rows {seen_ids[rid]} and {r.line_no}. "
                    "Ids must be unique – they are the resume key.")
            else:
                seen_ids[rid] = r.line_no
    if problems:
        raise CsvError(problems=problem_lines(problems))

    return rows


def load_results(path: str | Path, *, must_be_results: bool = False
                 ) -> Dict[str, ResultRecord]:
    """Read an existing results CSV into a dict keyed by row key.

    Returns {} if the file does not exist. Used for idempotent resume.

    ``must_be_results``: raise ``NotResultsFile`` when the file is empty, its
    header has no address, amount or ``status`` column, or a row has fewer or
    more cells than the header (Kesa writes every column of every row).
    Without it such a file reads as rows with no address or no status - nobody
    paid, nobody owed - so a check of who a run paid must ask for it
    (``runs.read_records``).
    """
    path = Path(path)
    if not path.exists():
        return {}

    out: Dict[str, ResultRecord] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        not_results = NotResultsFile(f"{path.name} is not a Kesa results file.")
        if reader.fieldnames is None:
            if must_be_results:         # Kesa never writes an empty results file
                raise not_results
            return {}
        header_map = {_norm(h): h for h in reader.fieldnames}
        addr_col = _pick(header_map, _ADDRESS_KEYS)
        amount_col = _pick(header_map, _AMOUNT_KEYS)
        if must_be_results and not (addr_col and amount_col and (
                "status" in reader.fieldnames or "Status" in reader.fieldnames)):
            raise not_results
        memo_col = _pick(header_map, _MEMO_KEYS)
        id_col = _pick(header_map, _ID_KEYS)
        name_col = _pick(header_map, _NAME_KEYS)

        i = 0                 # position among the file's rows (blank ones skipped)
        try:
            raws = list(reader)
        except csv.Error as exc:
            raise CsvError(f"The results file {path.name} couldn't be read as CSV "
                           f"({exc}).")
        for raw in raws:
            # Fewer cells than the header (a missing status would read as
            # "never sent") or more: a line a spreadsheet saved as one cell.
            if must_be_results and (None in raw or any(v is None for v in raw.values())):
                raise not_results
            address = (raw.get(addr_col) or "").strip() if addr_col else ""
            amount_raw = (raw.get(amount_col) or "").strip() if amount_col else "0"
            if not address and not amount_raw:
                continue
            i += 1
            try:
                amount = int((amount_raw or "0").replace(",", "").replace("_", ""))
            except ValueError:
                amount = 0
            memo = (raw.get(memo_col) or "").strip() if memo_col else ""
            row_id = (raw.get(id_col) or "").strip() if id_col else ""
            name = (raw.get(name_col) or "").strip() if name_col else ""
            row = PayoutRow(address=address, amount_sats=amount, memo=memo,
                            row_id=row_id, line_no=i, name=name)
            rec = ResultRecord(
                row=row,
                status=(raw.get("status") or raw.get("Status") or "").strip(),
                tx_id=(raw.get("tx_id") or "").strip(),
                fee_sats=(raw.get("fee_sats") or "").strip(),
                settled_at=(raw.get("settled_at") or "").strip(),
                error=(raw.get("error") or "").strip(),
                payment_hash=(raw.get("payment_hash") or "").strip(),
                invoice_expires_at=(raw.get("invoice_expires_at") or "").strip(),
                attempted_at=(raw.get("attempted_at") or "").strip(),
                wallet=(raw.get("wallet") or "").strip(),
            )
            out[row.key()] = rec
    return out


def results_bytes(records: List[ResultRecord]) -> bytes:
    """The results CSV for ``records``, exactly as ``write_results`` writes it."""
    buf = io.StringIO(newline="")
    # A name column only when some row has a name: a payout without names
    # (every one made before names were kept) is written byte for byte as before.
    names = ["name"] if any(rec.row.name for rec in records) else []
    writer = csv.DictWriter(buf, fieldnames=names + INPUT_FIELDS + RESULT_FIELDS,
                            extrasaction="ignore")
    writer.writeheader()
    for rec in records:
        writer.writerow(rec.to_dict())
    # "replace": text that can't be UTF-8 (a lone surrogate some outside answer
    # slipped through) becomes "?" rather than stopping the run mid-payout.
    return buf.getvalue().encode("utf-8", "replace")


if os.name == "nt":
    import ctypes

    _MOVEFILE_REPLACE_EXISTING = 0x1
    _MOVEFILE_WRITE_THROUGH = 0x8
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _MoveFileExW = _kernel32.MoveFileExW
    _MoveFileExW.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32)
    _MoveFileExW.restype = ctypes.c_int

    def replace_durably(src: str | Path, dst: str | Path) -> None:
        """``os.replace`` with ``MOVEFILE_WRITE_THROUGH`` (best effort: Windows
        documents it for moves done as copy + delete), so a results file's
        ``sending`` mark is as likely as can be to survive a power cut - lost,
        the next resume could pay that row again. The file's data is fsynced
        before. Raises OSError (PermissionError while a reader holds ``dst``)."""
        if not _MoveFileExW(str(src), str(dst),
                            _MOVEFILE_REPLACE_EXISTING | _MOVEFILE_WRITE_THROUGH):
            raise ctypes.WinError(ctypes.get_last_error())
else:  # pragma: no cover - exercised on POSIX only
    def replace_durably(src: str | Path, dst: str | Path) -> None:
        """``os.replace``, then the directory fsynced so the rename itself is
        on disk (see the Windows version)."""
        os.replace(src, dst)
        try:
            fd = os.open(str(Path(dst).parent), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass         # a filesystem that can't fsync a directory: the rename stands
        finally:
            os.close(fd)


_REPLACE_TRIES = 25      # about 6 seconds in all


def write_file_atomic(path: str | Path, payload: bytes, *,
                      tries: int = _REPLACE_TRIES) -> None:
    """Write ``payload`` to ``path`` atomically: a temp file in the same folder,
    fsynced, then ``os.replace``d over it, so a reader never sees half a file
    and a failed write leaves the old one whole. A PermissionError on the
    replace (on Windows, a reader holding the file open) is retried up to
    ``tries`` times, then raised; the temp file is removed on any failure."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        tries = max(1, tries)
        for attempt in range(tries):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                if attempt == tries - 1:
                    raise
                time.sleep(min(0.05 * (attempt + 1), 0.3))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_results(path: str | Path, records: List[ResultRecord]) -> bytes:
    """Write the full results CSV atomically (temp file + os.replace).

    Called after every row so the on-disk results are never half-written.
    Returns the exact bytes written (what the file holds unless someone else
    writes it afterwards).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = results_bytes(records)

    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(_REPLACE_TRIES):
            try:
                replace_durably(tmp_name, path)
                break
            except PermissionError:
                # On Windows a reader holding the file open (a page load in
                # another process) blocks the replace for a moment. Keep
                # trying for several seconds: giving up stops the run.
                if attempt == _REPLACE_TRIES - 1:
                    raise
                time.sleep(min(0.05 * (attempt + 1), 0.3))
        return payload
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def collect_tx_ids(records: List[ResultRecord]) -> set:
    """Every non-empty tx id already recorded — the 'ledger' for reconciliation."""
    return {r.tx_id.strip() for r in records if r.tx_id.strip()}
