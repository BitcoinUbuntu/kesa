"""Turn a roster into a validated payout CSV ready for `kesa pay`.

Pure computation, no network. Three modes:

  * Payroll   - the roster already carries a fixed `amount_sats` per recipient.
                Validate every row and pass the amounts straight through.
  * Even      - a pot of N sats (`--pot N`) split equally across all recipients.
  * Weighted  - a pot of N sats split in proportion to a `shares`/`weight`
                column, when the roster has one.

For the two pot modes the output amounts are integer sats that sum EXACTLY to
the pot: the leftover from integer division is handed out deterministically, so
the same roster + pot always produces the same CSV.

A `--memo` template supports `{name}` and `{date}` substitution. Output columns
match the payout CSV `kesa pay` consumes: address, amount_sats, memo, [id].
Validation is all-or-nothing: on any bad row we raise before a file is written,
so a rejected roster never leaves a partial payout CSV behind.
"""

from __future__ import annotations

import csv
import io
import re
import secrets
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import List, Optional, Union

# Weights may be whole (shares) or fractional. We carry them as exact rationals
# so the split arithmetic never touches float and cannot invent or drop a sat.
WeightLike = Union[int, float, Fraction]

from .csv_io import (_ADDRESS_KEYS, _AMOUNT_KEYS, _ID_KEYS, _MEMO_KEYS, _NAME_KEYS, _found,
                     _norm, _pick, field_problems, parse_sats, problem_lines,
                     sniff_delimiter)
from .csv_io import ADDRESS_PATTERN, plausible_address  # noqa: F401  (used by serve)

# Roster header spellings for the two columns `pay` does not know about.
_WEIGHT_KEYS = ("shares", "weight", "share", "weights", "points")


# The plausible-address check (ADDRESS_PATTERN, plausible_address) lives in
# csv_io, shared with payouts; the builder's JS uses the same pattern.


class SplitError(Exception):
    """Raised on a malformed roster or an impossible split."""


@dataclass
class RosterRow:
    """One line of the roster CSV, before any split is applied."""

    address: str
    line_no: int
    amount_sats: Optional[int] = None   # payroll mode only; None when absent
    name: str = ""
    memo: str = ""
    weight: Optional[Fraction] = None    # weighted mode only; None when absent
    row_id: str = ""


@dataclass
class PayoutLine:
    """One finished line of the output payout CSV."""

    address: str
    amount_sats: int
    memo: str = ""
    row_id: str = ""
    name: str = ""


def _parse_int_sats(raw: str, *, line_no: int, address: str,
                    delimiter: str = ",") -> int:
    """Parse an integer sats amount, matching read_payouts' tolerance."""
    amount = parse_sats(raw, delimiter)
    if amount is None:
        raise SplitError(f"Row {line_no}: {raw!r} isn't a whole number of sats.")
    if amount <= 0:
        raise SplitError(f"Row {line_no}: amount must be positive, got {amount}.")
    return amount


def _parse_weight(raw: str, *, line_no: int, address: str,
                  delimiter: str = ",") -> Fraction:
    """Parse a weight into an exact rational.

    Fraction(str) reads "0.1" as exactly 1/10 (not the float 0.1), so a decimal
    weight keeps the value the user wrote and the split stays exact.
    """
    # In a ``;`` file a comma is the decimal mark (``1,5`` shares = 1.5) and a
    # dot is likely a thousands mark (``1.000``): a dot there is refused. In a
    # comma file a comma is only a thousands mark (``1,000``), never ``1,5``.
    if delimiter == ";":
        text = "" if "." in raw else raw.replace(",", ".")
    elif "," in raw:
        whole, _, frac = raw.partition(".")
        text = (raw.replace(",", "")
                if re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+", whole) and "," not in frac
                else "")
    else:
        text = raw
    try:
        weight = Fraction(text.replace("_", ""))
    except (TypeError, ValueError, ZeroDivisionError) as exc:
        raise SplitError(f"Row {line_no}: shares {raw!r} isn't a number.") from exc
    if weight <= 0:
        raise SplitError(f"Row {line_no}: weight must be positive, got {weight}.")
    return weight


def read_roster(path: str | Path) -> List[RosterRow]:
    """Parse the roster CSV into RosterRows. Raises SplitError on bad input,
    listing every bad row at once.

    Only the address column is required. amount_sats, name, memo, weight and id
    are all optional; which ones matter depends on the chosen split mode. A
    ``;``-separated file (Excel in comma-decimal locales) is read too.
    """
    path = Path(path)
    if not path.exists():
        raise SplitError(f"Roster CSV not found: {path}")

    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        text = fh.read()
    delimiter = sniff_delimiter(text)
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
    if reader.fieldnames is None:
        raise SplitError("The file is empty.")

    header_map = {_norm(h): h for h in reader.fieldnames}
    addr_col = _pick(header_map, _ADDRESS_KEYS)
    amount_col = _pick(header_map, _AMOUNT_KEYS)
    memo_col = _pick(header_map, _MEMO_KEYS)
    name_col = _pick(header_map, _NAME_KEYS)
    weight_col = _pick(header_map, _WEIGHT_KEYS)
    id_col = _pick(header_map, _ID_KEYS)

    if not addr_col:
        raise SplitError(f"Needs an address column. Found: {_found(reader.fieldnames)}.")

    rows: List[RosterRow] = []
    problems: List[str] = []
    try:
        numbered = list(enumerate(reader, start=1))
    except csv.Error as exc:
        raise SplitError(f"The file couldn't be read as CSV ({exc}).")
    for i, raw in numbered:
        address = (raw.get(addr_col) or "").strip()
        amount_raw = (raw.get(amount_col) or "").strip() if amount_col else ""
        name = (raw.get(name_col) or "").strip() if name_col else ""
        memo = (raw.get(memo_col) or "").strip() if memo_col else ""
        weight_raw = (raw.get(weight_col) or "").strip() if weight_col else ""
        row_id = (raw.get(id_col) or "").strip() if id_col else ""

        # Skip fully blank lines silently; common at a file's end.
        if not (address or amount_raw or name or memo or weight_raw or row_id):
            continue

        before = len(problems)
        if not address:
            problems.append(f"Row {i}: missing address.")
        # The builder lists implausible addresses itself, so not checked here.
        problems.extend(field_problems(i, address=address, name=name, memo=memo,
                                       row_id=row_id, check_address=False))
        amount = weight = None
        try:
            if amount_raw:
                amount = _parse_int_sats(amount_raw, line_no=i, address=address,
                                         delimiter=delimiter)
        except SplitError as exc:
            problems.append(str(exc))
        try:
            if weight_raw:
                weight = _parse_weight(weight_raw, line_no=i, address=address,
                                       delimiter=delimiter)
        except SplitError as exc:
            problems.append(str(exc))
        if len(problems) > before:
            continue

        rows.append(RosterRow(address=address, line_no=i, amount_sats=amount,
                              name=name, memo=memo, weight=weight,
                              row_id=row_id))

    if problems:
        raise SplitError("\n".join(problem_lines(problems)))
    if not rows:
        raise SplitError("The file has a header but no data rows.")

    # Duplicate explicit ids would make the payout file's resume key incoherent.
    seen: dict[str, int] = {}
    for r in rows:
        if r.row_id:
            if r.row_id in seen:
                problems.append(
                    f"Duplicate id {r.row_id!r} on rows {seen[r.row_id]} and "
                    f"{r.line_no}. Ids must be unique.")
            else:
                seen[r.row_id] = r.line_no
    if problems:
        raise SplitError("\n".join(problem_lines(problems)))
    return rows


def even_split(pot: int, n: int) -> List[int]:
    """Split `pot` sats across `n` recipients as equally as possible.

    The first `pot % n` recipients get one extra sat so the parts sum EXACTLY
    to the pot. Every part is >= 1 (the caller rejects a pot too small for that).
    """
    base, remainder = divmod(pot, n)
    return [base + 1 if i < remainder else base for i in range(n)]


def weighted_split(pot: int, weights: List[WeightLike]) -> List[int]:
    """Split `pot` sats in proportion to `weights`, summing EXACTLY to the pot.

    Integer largest-remainder (Hamilton) method done in exact rational
    arithmetic, so it never invents or drops a sat at any magnitude:

      * each weight becomes an exact Fraction (a decimal weight keeps its
        written value), so there is no float64 rounding anywhere;
      * base[i]  = floor(pot * w[i] / total_weight);
      * leftover = pot - sum(base), provably in [0, n);
      * the `leftover` extra sats go one each to the rows with the largest
        fractional remainder, ties broken by original row order (lowest index
        first), so the result is stable and reproducible.

    Output order matches the input order.
    """
    fracs = [w if isinstance(w, Fraction) else Fraction(str(w)) for w in weights]
    total = sum(fracs)
    shares = [pot * f / total for f in fracs]          # exact Fraction per row
    base = [s.numerator // s.denominator for s in shares]  # floor (all >= 0)
    remainder = [shares[i] - base[i] for i in range(len(fracs))]  # in [0, 1)
    leftover = pot - sum(base)
    # Largest fractional remainder first; ties keep the earlier row.
    order = sorted(range(len(fracs)), key=lambda i: (-remainder[i], i))
    amounts = list(base)
    for k in range(leftover):
        amounts[order[k]] += 1
    return amounts


def _render_memo(template: Optional[str], roster_memo: str, name: str,
                 date: str) -> str:
    """Pick the memo for one line.

    A `--memo` template wins and gets `{name}`/`{date}` filled in; otherwise the
    roster's own memo column is passed through; otherwise the memo is empty.
    """
    if template is not None:
        return template.replace("{name}", name).replace("{date}", date)
    return roster_memo


def build_payout(roster: List[RosterRow], *, pot: Optional[int] = None,
                 memo_template: Optional[str] = None,
                 date: Optional[str] = None) -> List[PayoutLine]:
    """Turn a parsed roster into finished payout lines. Raises SplitError.

    pot is None  -> payroll mode (per-row amount_sats, validated).
    pot is set   -> even split, or weighted split if the roster has weights.
    """
    if not roster:
        raise SplitError("Roster is empty; nothing to split.")

    if date is None:
        # A memo's {date} is the day as the user (and recipient) reads it.
        from .timefmt import today
        date = today().isoformat()

    n = len(roster)

    if pot is None:
        # Payroll: every row must carry its own positive integer amount.
        amounts: List[int] = []
        for r in roster:
            if r.amount_sats is None:
                raise SplitError(
                    f"Row {r.line_no} (address {r.address!r}): no amount_sats, "
                    "and no --pot was given. Payroll mode needs an amount on "
                    "every row."
                )
            amounts.append(r.amount_sats)
    else:
        if pot <= 0:
            raise SplitError(f"--pot must be positive, got {pot}.")
        has_weights = any(r.weight is not None for r in roster)
        if has_weights:
            missing = [r.line_no for r in roster if r.weight is None]
            if missing:
                raise SplitError(
                    "Some rows have a weight and some do not "
                    f"(rows without a weight: {missing}). Give every row a "
                    "weight, or remove the column for an even split."
                )
            amounts = weighted_split(pot, [r.weight for r in roster])  # type: ignore[misc]
        else:
            if pot < n:
                raise SplitError(
                    f"--pot {pot} is smaller than the recipient count {n}: "
                    "an even split would leave someone with 0 sats."
                )
            amounts = even_split(pot, n)
        # A weighted split can still starve a tiny weight; never emit a 0.
        for r, amt in zip(roster, amounts):
            if amt <= 0:
                raise SplitError(
                    f"Row {r.line_no} (address {r.address!r}) would receive "
                    f"{amt} sats: the pot is too small for this weight. "
                    "Increase --pot or adjust the weights."
                )

    lines: List[PayoutLine] = []
    for r, amt in zip(roster, amounts):
        memo = _render_memo(memo_template, r.memo, r.name, date)
        lines.append(PayoutLine(address=r.address, amount_sats=amt, memo=memo,
                                row_id=r.row_id, name=r.name))
    return lines


@dataclass
class DuplicateAddress:
    """A recipient address that appears on more than one payout line."""

    address: str      # the first-seen spelling, for display
    count: int        # how many lines pay it
    total_sats: int   # combined sats across those lines


def find_duplicate_addresses(lines: List[PayoutLine]) -> List[DuplicateAddress]:
    """Addresses that appear two or more times across the payout lines.

    Matched case-insensitively (the domain of a Lightning address is not
    case-sensitive), so `A@Blink.sv` and `a@blink.sv` count as the same person.
    Paying one address twice can be deliberate, so this only ever warns; it is
    never an error. Returned in order of first appearance.
    """
    order: List[str] = []
    counts: dict[str, int] = {}
    totals: dict[str, int] = {}
    display: dict[str, str] = {}
    for line in lines:
        key = line.address.strip().lower()
        if key not in counts:
            counts[key] = 0
            totals[key] = 0
            display[key] = line.address
            order.append(key)
        counts[key] += 1
        totals[key] += line.amount_sats
    return [DuplicateAddress(display[k], counts[k], totals[k])
            for k in order if counts[k] >= 2]


def write_payout(path: str | Path, lines: List[PayoutLine]) -> None:
    """Write the payout CSV atomically (temp file + os.replace).

    The header is name (only when any line has one), address, amount_sats,
    memo, and id (only when any line has one) - what `kesa pay` reads back.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    include_id = any(line.row_id for line in lines)
    include_name = any(line.name for line in lines)
    fieldnames = ((["name"] if include_name else []) + ["address", "amount_sats", "memo"]
                  + (["id"] if include_id else []))

    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            for line in lines:
                record = {
                    "address": line.address,
                    "amount_sats": str(line.amount_sats),
                    "memo": line.memo,
                }
                if include_id:
                    record["id"] = line.row_id
                if include_name:
                    record["name"] = line.name
                writer.writerow(record)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def default_out_path(input_path: str | Path, payout_id: str) -> str:
    """Default output path: <input>.<payout id>.csv next to the roster, so each
    build keeps its own file (a later split never overwrites a payout sent)."""
    p = Path(input_path)
    return str(p.with_name(f"{p.stem}.{payout_id}.csv"))


# --------------------------------------------------------------------------- #
# Payout ids: every built payout is its own job.                              #
# --------------------------------------------------------------------------- #
# A payout's identity on disk is a hash of its CSV text, so two builds of the
# same roster would otherwise be byte-identical and the second would RESUME the
# first instead of paying again. Stamping a unique payout id into each row's id
# makes every build a distinct job, while re-submitting the stamped file (same
# bytes) still resumes it.
_PAYOUT_ID_ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"   # no 0/o/1/l
# ASCII only ([0-9], not \d): the id can land in a download filename header.
_PAYOUT_ID_PATTERN = r"p-[0-9]{8}-[0-9]{4}-[a-z0-9]{4}"
_PAYOUT_ID_RE = re.compile(rf"^{_PAYOUT_ID_PATTERN}$")


def new_payout_id(now: Optional[datetime] = None) -> str:
    """A fresh payout id: ``p-YYYYMMDD-HHMM-<4 random chars>`` (UTC)."""
    now = now or datetime.now(timezone.utc)
    rand = "".join(secrets.choice(_PAYOUT_ID_ALPHABET) for _ in range(4))
    return f"p-{now.strftime('%Y%m%d-%H%M')}-{rand}"


def stamp_payout_id(lines: List[PayoutLine], payout_id: str) -> List[PayoutLine]:
    """Return copies of ``lines`` whose ids are ``<payout_id>-<roster id>``.

    A line without a roster id gets ``<payout_id>-<n>`` (1-based position). If
    that mix would produce a duplicate id (a roster id of "2" beside an id-less
    second row, say), every line falls back to ``<payout_id>-<n>``, so ids stay
    unique - they are the resume key.

    Any earlier payout-id stamp on a roster id is dropped first (a Kesa-built
    file loaded back into the builder), so stamps never pile up
    (``p-new-p-old-1``); the user's own reference (``EMP-042``) is kept.
    """
    if not _PAYOUT_ID_RE.fullmatch(payout_id):
        raise ValueError(f"not a payout id: {payout_id!r}")
    ids = [f"{payout_id}-{_bare_row_id(l.row_id) or n}"
           for n, l in enumerate(lines, start=1)]
    if len(set(ids)) != len(ids):
        ids = [f"{payout_id}-{n}" for n in range(1, len(lines) + 1)]
    return [PayoutLine(address=l.address, amount_sats=l.amount_sats, memo=l.memo,
                       row_id=rid, name=l.name) for l, rid in zip(lines, ids)]


def payout_id_of(row_ids: List[str]) -> Optional[str]:
    """The payout id shared by every row id, or None.

    Only a well-formed id that prefixes EVERY row (``<payout_id>-...``) counts,
    so the result is safe to put in a download filename.
    """
    if not row_ids:
        return None
    first = row_ids[0]
    candidate = first[:20]            # len("p-YYYYMMDD-HHMM-xxxx") == 20
    if not _PAYOUT_ID_RE.fullmatch(candidate):
        return None
    prefix = candidate + "-"
    if all(r.startswith(prefix) and len(r) > len(prefix) for r in row_ids):
        return candidate
    return None


_STAMPED_ID_RE = re.compile(rf"^{_PAYOUT_ID_PATTERN}-(.+)$")


def unstamp_row_id(row_id: str) -> str:
    """Drop an earlier payout-id stamp: ``<payout_id>-<rest>`` -> ``<rest>``.

    Used when a fully paid payout is turned into a new one, so the new stamp
    replaces the old rather than piling up (``p-new-p-old-1``).
    """
    m = _STAMPED_ID_RE.fullmatch(row_id or "")
    return m.group(1) if m else (row_id or "")


def _bare_row_id(row_id: Optional[str]) -> str:
    """``row_id`` with EVERY leading payout-id stamp removed (an id stacked by an
    older build, ``p-a-p-b-1``, comes back as ``1``)."""
    rid = row_id or ""
    while True:
        bare = unstamp_row_id(rid)
        if bare == rid:
            return rid
        rid = bare
