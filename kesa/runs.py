"""The ``runs/`` folder: where every payout's results file lives, and how it is named.

One results file per payout, whichever tool sends it: the app (``kesa serve``)
and ``kesa pay`` both keep it in ``runs/`` beside the config (or the current
folder when there is no config file), named by the payout itself. So both read
the same record of what was paid and take the same cross-process lock
(``runlock``): either can resume a payout the other started, and neither can
pay a row the other already paid.

Also here: the read-only scans of ``runs/`` that guard a send against another
copy of the same payout.
"""

from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .csv_io import (_ID_KEYS, CsvError, ResultRecord, _norm, _pick, load_results,
                     parse_payouts, sniff_delimiter)
from .models import (HELD_STATUSES, PAYABLE_PRIOR_STATUSES, STATUS_GIVEN_UP, STATUS_MOVED,
                     TERMINAL_PAID_STATUSES, PayoutRow)
from . import timefmt
from .report import last_settled
from .split import _STAMPED_ID_RE, payout_id_of

RUNS_DIR_NAME = "runs"
CONFIG_NAME = "kesa.toml"

# The scans read at most this many run files (newest first), each at most this
# size; the stamped-id check reads more and every size (see runs_with_these_ids).
SCAN_MAX_FILES = 200
SCAN_MAX_BYTES = 5 * 1024 * 1024
ID_SCAN_MAX_FILES = 5000

IDS_ELSEWHERE_MESSAGE = "These rows are already in another run. Open it from Runs."
IDS_UNREADABLE_MESSAGE = ("A run file couldn't be read ({name} – open in another "
                          "program?). Close it and try again.")
RESUME_HINT = "To resume it: kesa pay {path} --confirm."


def config_path_or_default(config_path: Optional[str | Path]) -> Path:
    """The config file the runs folder sits beside: the given one, else
    ``kesa.toml`` in the current folder (it need not exist)."""
    return Path(config_path) if config_path else Path.cwd() / CONFIG_NAME


def runs_dir(config_path: str | Path) -> Path:
    return Path(config_path).parent / RUNS_DIR_NAME


def digest(text: str) -> str:
    """32 hex characters (128 bits) of SHA-256: a payout's run id. Long enough
    that no two payouts ever share one, even a payout someone crafts to."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def canonical_csv(records, *, include_id: Optional[bool] = None,
                  include_name: Optional[bool] = None) -> str:
    """Payout records as the one canonical payout CSV text: name when any record
    has one (or ``include_name``), address, amount_sats, memo, and id when any
    record carries one (or ``include_id``). ``records`` are anything with
    address, amount_sats, memo and row_id (and optionally name)."""
    if include_id is None:
        include_id = any(getattr(r, "row_id", "") for r in records)
    if include_name is None:
        include_name = any(getattr(r, "name", "") for r in records)
    fieldnames = ((["name"] if include_name else []) + ["address", "amount_sats", "memo"]
                  + (["id"] if include_id else []))
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for rec in records:
        row = {"address": rec.address, "amount_sats": str(rec.amount_sats),
               "memo": rec.memo}
        if include_name:
            row["name"] = getattr(rec, "name", "")
        if include_id:
            row["id"] = getattr(rec, "row_id", "")
        writer.writerow(row)
    return buf.getvalue()


def payout_identity(csv_text: str) -> Optional[str]:
    """The payout itself, whatever bytes carry it: its rows re-serialised the
    one canonical way (rows sorted by id when every row has one, since rows
    are then resumed by id), or None if the text is not a valid payout.

    A spreadsheet re-save (``;`` separators, quoting, column order, blank
    lines, line endings, a BOM) or a reorder of an id'd payout is the SAME
    payout, so it must reach the same results file - a second file would be a
    fresh job and pay everyone again."""
    try:
        rows = parse_payouts(csv_text)
    except CsvError:
        return None
    if all(r.row_id for r in rows):
        rows = sorted(rows, key=lambda r: r.row_id)
    # Names are shown, never part of which payout it is: a corrected name is
    # the same payout (the same results file, resumed - never paid again).
    return canonical_csv(rows, include_name=False)


def results_path_for_payout(config_path: str | Path, csv_text: str) -> Path:
    """The payout's results file: ``runs/kesa-run-<hash of the payout>.results.csv``.

    Re-sending the SAME payout - from the app or ``kesa pay``, in any file
    style - targets the SAME results file, and so the same lock. That is what
    makes a re-run idempotent: the runner reads that file as prior state and
    skips rows already ``paid``, holds ``unknown``/``sending`` rows, and only
    retries ``failed`` ones. A different payout gets a different file.
    """
    ident = payout_identity(csv_text)
    return runs_dir(config_path) / (
        f"kesa-run-{digest(csv_text if ident is None else ident)}.results.csv")


# Parsed run files, keyed by path and what stat says about them: the scans
# read every run file on each Review and send.
_RECORDS_CACHE: Dict[Tuple[str, int, int], List[ResultRecord]] = {}
_RECORDS_CACHE_MAX = 10000


def read_records(path: Path) -> List[ResultRecord]:
    """``load_results(path)``'s records, reused while the file is unchanged."""
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    hit = _RECORDS_CACHE.get(key)
    if hit is None:
        hit = list(load_results(path).values())
        if len(_RECORDS_CACHE) >= _RECORDS_CACHE_MAX:
            _RECORDS_CACHE.clear()
        _RECORDS_CACHE[key] = hit
    return hit


def run_file_in_runs(config_path: str | Path, path: str | Path) -> Optional[Path]:
    """``path`` itself when it is a run's own results file in this config's
    ``runs/`` (giving it to ``kesa pay`` resumes that run, as the app's
    Resume this run does), else None. Only the run's record counts: a copy
    kept elsewhere, or renamed inside ``runs/`` (its rows don't name it),
    never does - exactly the test the app's Resume this run applies."""
    p = Path(path)
    if not RUN_FILE_RE.fullmatch(p.name) or not p.is_file():
        return None
    folder = runs_dir(config_path)
    try:
        if not (folder.is_dir() and p.parent.samefile(folder)):
            return None
        rebuilt = canonical_csv([r.row for r in load_results(p).values()])
    except (OSError, ValueError, csv.Error, CsvError):
        return None
    return p if results_path_for_payout(config_path, rebuilt).name == p.name else None


def run_files(config_path: str | Path, *, skip: Optional[Path] = None,
              exclude: str = "", max_age: Optional[float] = None,
              limit: int = 0, max_bytes: Optional[int] = SCAN_MAX_BYTES) -> List[Path]:
    """Results files in ``runs/``, newest first, at most ``limit`` (default
    ``SCAN_MAX_FILES``) of them, each at most ``max_bytes`` (None: any size).
    Never ``skip`` (the in-flight run's file: on Windows a reader holding it
    open can make the runner's atomic replace fail), nor the file named
    ``exclude``. Read-only."""
    try:
        entries = list(os.scandir(runs_dir(config_path)))
    except OSError:          # no runs/ yet (nothing sent) or unreadable
        return []
    now = time.time()
    found = []
    for e in entries:
        if (e.name == exclude or e.name.startswith(".")
                or not e.name.endswith(".results.csv")
                or (skip is not None and Path(e.path) == Path(skip))):
            continue
        try:
            if not e.is_file():
                continue
            st = e.stat()
        except OSError:
            continue
        if (max_bytes is None or st.st_size <= max_bytes) and (
                max_age is None or now - st.st_mtime <= max_age):
            found.append((st.st_mtime, Path(e.path)))
    found.sort(reverse=True)
    return [p for _m, p in found[:limit or SCAN_MAX_FILES]]


def runs_with_these_ids(config_path: str | Path, rows: List[PayoutRow], *,
                        own: Optional[Path], skip: Optional[Path] = None
                        ) -> List[Tuple[Path, str]]:
    """(run file, why) for each file in ``runs/`` other than ``own`` that holds
    a stamped row id of this payout (``<payout id>-...``, as the app builds
    them) - or that can't be read, so might. A stamped id is never reused on
    purpose ("Pay these people again" restamps), so finding one elsewhere
    means another copy of this payout - re-saved, edited, a row added, rebuilt
    with the same id - already has a run: sending this one could pay those
    rows again. Each row counts on its own (one unstamped row added does not
    turn the check off). Fails closed: an unreadable file counts. Read-only;
    ``skip`` (the in-flight run's file) is never opened."""
    ids = {r.row_id.strip() for r in rows if _STAMPED_ID_RE.fullmatch(r.row_id.strip())}
    if not ids:
        return []
    found: List[Tuple[Path, str]] = []
    for path in run_files(config_path, skip=skip, limit=ID_SCAN_MAX_FILES, max_bytes=None):
        if own is not None and path.name == Path(own).name:
            continue
        try:
            text = path.read_bytes().decode("utf-8-sig", errors="replace")
            reader = csv.DictReader(io.StringIO(text, newline=""),
                                    delimiter=sniff_delimiter(text))
            id_col = _pick({_norm(h): h for h in (reader.fieldnames or [])}, _ID_KEYS)
            if id_col is not None and any((raw.get(id_col) or "").strip() in ids
                                          for raw in reader):
                found.append((path, IDS_ELSEWHERE_MESSAGE))
        except (OSError, csv.Error, MemoryError):
            found.append((path, IDS_UNREADABLE_MESSAGE.format(name=path.name)))
    return found


def ids_elsewhere(config_path: str | Path, rows: List[PayoutRow], *,
                  own: Optional[Path], skip: Optional[Path] = None) -> str:
    """Why this payout can't be sent (see ``runs_with_these_ids``), or ""."""
    whys = [why for _p, why in runs_with_these_ids(config_path, rows, own=own, skip=skip)]
    return (IDS_ELSEWHERE_MESSAGE if IDS_ELSEWHERE_MESSAGE in whys
            else whys[0] if whys else "")


# --------------------------------------------------------------------------- #
# Past runs: their ids, and the repeat warning (read-only)                  #
# --------------------------------------------------------------------------- #
RUN_FILE_RE = re.compile(r"^kesa-run-([0-9a-f]{32})\.results\.csv$")
RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def run_id_for(results_path: str | Path) -> Optional[str]:
    """The URL-safe id of a GUI results file (its 32-hex hash), else None."""
    m = RUN_FILE_RE.fullmatch(Path(results_path).name)
    return m.group(1) if m else None


def results_path_for_run_id(config_path: str | Path, run_id: str) -> Optional[Path]:
    """Map a run id from a URL back to its results file in ``runs/``.

    Strictly validated (exactly 32 lowercase hex chars), so a URL can never
    name any other file. Returns None for a malformed id; the file may not exist.
    """
    if not RUN_ID_RE.fullmatch(run_id or ""):
        return None
    return runs_dir(config_path) / f"kesa-run-{run_id}.results.csv"


def sent_at_label(records: List[ResultRecord], path: Optional[Path]) -> str:
    """When a run was last paid, in local time: '24 Nov 2026, 14:35 (UTC+2)'.
    Falls back to the file's modified time."""
    try:
        when = last_settled(records)
        if when is None:
            when = datetime.fromtimestamp(Path(path).stat().st_mtime, tz=timezone.utc)
        return timefmt.stamp(when)
    except (OSError, TypeError, ValueError, OverflowError):
        return "earlier"


def _pair(address: str, amount: int) -> Tuple[str, int]:
    return (address.strip().lower(), int(amount))


def find_repeat(config_path: str | Path, csv_text: str,
                 rows: List[PayoutRow], *,
                 skip: Optional[Path] = None) -> Optional[Dict[str, object]]:
    """Earlier runs in ``runs/`` (any age, not this payout's own) that already
    paid, hold (so may have paid) or still have to pay recipients of this
    payout (counted by address, whatever the amount): a rebuilt, edited or
    re-imported payout, or a repeat payroll.

    In priority order, returns a dict with ``kind``:
      * "unreadable" - a run file that can't be read (``label`` is its name):
        it might be this very payout, so it counts as one;
      * "unfinished" - a run for exactly this address+amount set that is not
        fully paid (a rebuild here could pay its paid or held rows again).
        Also ``paid``, ``held``, ``unsent`` and ``resume_csv``: the payout CSV
        that resumes it, offered only when its hash names that very file;
      * "overlap" - the run with the most of this payout's recipients paid
        (``count``), held (``held``) or still to pay (``unpaid``): one with
        held ones first (an unchecked outcome), then the most, then the newest.
        Weekly payrolls over years overlap many runs; only that one is named.
    Every kind has ``label`` and ``run_id`` (or ""). None when nothing overlaps.
    Read-only; ``skip`` (the in-flight run's file) is never opened - on
    Windows a reader holding it open can make the runner's atomic replace
    fail mid-run.
    """
    own = results_path_for_payout(config_path, csv_text).name
    want = sorted(_pair(r.address, r.amount_sats) for r in rows)
    # Overlap is counted by recipient: an amount changed in an edited copy is
    # still a payment to someone that run already paid.
    want_counts: Dict[str, int] = {}
    for address, _amount in want:
        want_counts[address] = want_counts.get(address, 0) + 1
    # This payout's own id: a row moved TO it ("Fix failed rows") is the row it
    # pays, not an earlier payment to warn about.
    own_pid = payout_id_of([r.row_id or "" for r in rows]) or ""

    overlap = None
    unreadable = None
    for path in run_files(config_path, skip=skip, exclude=own,
                          limit=ID_SCAN_MAX_FILES, max_bytes=None):
        try:
            records = read_records(path)
            # Moved rows belong to the payout they moved to ("Fix failed rows"),
            # which may have paid them - perhaps at a corrected address. They
            # never make a run unfinished, but a NEW payout to the same person
            # is mentioned: "1 moved to another payout".
            live = [r for r in records if r.status not in (STATUS_MOVED, STATUS_GIVEN_UP)]
            moved_recs = [r for r in records if r.status == STATUS_MOVED
                          and not (own_pid and _moved_to(r) == own_pid)]
            # Given up by the user: settled for that run (it never makes the
            # run unfinished), but a NEW payout to the same person is warned
            # about - that payment may still have gone through.
            given_up_recs = [r for r in records if r.status == STATUS_GIVEN_UP]
            if not live and not moved_recs and not given_up_recs:
                continue
            paid_recs = [r for r in live if r.status in TERMINAL_PAID_STATUSES]
            unpaid_recs = [r for r in live if r.status in PAYABLE_PRIOR_STATUSES]
            # Held, or a status this version doesn't know: maybe paid.
            held_recs = [r for r in live if r.status not in TERMINAL_PAID_STATUSES
                         and r.status not in PAYABLE_PRIOR_STATUSES]
            base = {"label": sent_at_label(paid_recs or records, path),
                    "run_id": run_id_for(path) or ""}
            if held_recs or unpaid_recs:
                # An unfinished run is "this payout again" when everyone it
                # paid or may have paid is in this payout (re-saved, sorted,
                # rebuilt, an address corrected...): sending it as new would
                # pay them twice. Finish that run first.
                # With rows paid or held there: this payout includes them all.
                # With none: it includes the given-up rows (which may have been
                # paid), or it is exactly the run's other rows. A given-up row is
                # never REQUIRED beside paid or held ones, so dropping the person
                # given up on never gets a copy of an unfinished run past this.
                def pairs(recs):
                    return sorted(_pair(r.row.address, r.row.amount_sats) for r in recs)
                if paid_recs or held_recs:
                    same = _contains(want, pairs(paid_recs + held_recs))
                else:
                    same = ((bool(given_up_recs) and _contains(want, pairs(given_up_recs)))
                            or pairs(live) == want)
                if same:
                    rebuilt = canonical_csv([r.row for r in records])
                    resume_ok = results_path_for_payout(config_path, rebuilt).name == path.name
                    return {**base, "kind": "unfinished", "paid": len(paid_recs),
                            "held": len(held_recs), "unsent": len(unpaid_recs),
                            "given_up": len(given_up_recs),
                            "resume_csv": rebuilt if resume_ok else None,
                            "file": path.name}
            # Rows of this payout whose recipient was already paid there, is
            # held there (so possibly paid), or is still to be paid there (a
            # resume of that run would pay them too) - a multiset intersection
            # by address, paid rows matched first.
            left = dict(want_counts)
            got = {"count": 0, "held": 0, "unpaid": 0, "moved": 0, "given_up": 0}
            groups = (("count", paid_recs), ("held", held_recs), ("given_up", given_up_recs),
                      ("unpaid", unpaid_recs), ("moved", moved_recs))
            for what, group in groups:
                for r in group:
                    k = r.row.address.strip().lower()
                    if left.get(k, 0) > 0:
                        left[k] -= 1
                        got[what] += 1
            # Rows really paid, held or owed rank first; moved rows only break ties.
            def _score(g):
                return (g["held"] > 0, g["unpaid"] > 0, g["given_up"] > 0,
                        g["count"] + g["held"] + g["given_up"] + g["unpaid"], g["moved"])
            score = _score(got)
            if sum(got.values()) and (overlap is None or score > _score(overlap)):
                targets = sorted({_moved_to(r) for r in moved_recs} - {""})
                # A person this run gave up on, matched above to one of their
                # paid rows instead: still said, it may have gone through.
                gave_up_on = {r.row.address.strip().lower() for r in given_up_recs}
                also = (not got["given_up"]
                        and any(k in gave_up_on for k in want_counts))
                overlap = {**base, "kind": "overlap", **got,
                           "moved_to": targets[0] if len(targets) == 1 else "",
                           "given_up_same": also}
        except Exception:
            # Can't tell what it holds: fail closed (it might be this payout).
            unreadable = unreadable or path
    if unreadable is not None:
        return {"kind": "unreadable", "label": unreadable.name,
                "run_id": run_id_for(unreadable) or "", "file": unreadable.name}
    return overlap


_MOVED_TO_RE = re.compile(r"^moved to payout (\S+)")


def _moved_to(rec: ResultRecord) -> str:
    """The payout id a moved row went to (from its note), else ""."""
    m = _MOVED_TO_RE.match(rec.error or "")
    return m.group(1) if m else ""


def _contains(have: List[Tuple[str, int]], need: List[Tuple[str, int]]) -> bool:
    """Every item of ``need`` is in ``have``, counting repeats."""
    left: Dict[Tuple[str, int], int] = {}
    for k in have:
        left[k] = left.get(k, 0) + 1
    for k in need:
        if left.get(k, 0) <= 0:
            return False
        left[k] -= 1
    return True


def repeat_words(repeat_of: Dict[str, object]) -> str:
    """The repeat line, one or two whole sentences, for Review and ``kesa pay``
    alike: '2 of these were paid in a run from 19 Nov 2026, 14:35 (UTC+2).'"""
    if repeat_of["kind"] == "unreadable":
        return IDS_UNREADABLE_MESSAGE.format(name=repeat_of["label"])
    if repeat_of["kind"] == "unfinished":
        bits = [f"{repeat_of['paid']} paid"]
        if repeat_of["held"]:
            bits.append(f"{repeat_of['held']} held")
        if repeat_of.get("given_up"):
            bits.append(f"{repeat_of['given_up']} given up")
        if repeat_of["unsent"]:
            bits.append(f"{repeat_of['unsent']} not paid")
        return (f"Unfinished run with these rows from {repeat_of['label']}: "
                f"{', '.join(bits)}. Finish that run first.")
    bits = []
    if repeat_of["count"]:
        n = int(repeat_of["count"])
        bits.append(f"{n} of these {'was' if n == 1 else 'were'} paid")
    if repeat_of["held"]:
        bits.append(f"{int(repeat_of['held'])} held (check your wallet)")
    if repeat_of.get("given_up"):
        bits.append(f"{int(repeat_of['given_up'])} given up")
    if repeat_of.get("unpaid"):
        bits.append(f"{int(repeat_of['unpaid'])} still owed")
    line = f"{', '.join(bits)} in a run from {repeat_of['label']}." if bits else ""
    if repeat_of.get("unpaid"):
        line += " Resume that run to pay what it owes."
    if repeat_of.get("given_up_same"):
        line += " That run also gave up on a payment to the same person."
    if repeat_of.get("held") or repeat_of.get("given_up") or repeat_of.get("given_up_same"):
        # A held or given-up payment may still have gone through.
        line += (" If a held or given-up payment there still went through, paying "
                 "that person again here pays them twice.")
    if repeat_of.get("moved"):
        # Moved by Fix failed rows: the payout it went to may have paid that
        # person, perhaps at a corrected address.
        n = int(repeat_of["moved"])
        to = (f"payout {repeat_of['moved_to']}" if repeat_of.get("moved_to")
              else "other payouts")
        line = (line + " " if line else "") + (
            f"{n} {'was' if n == 1 else 'were'} moved to {to} by Fix failed rows.")
    return line


def repeat_blocks(repeat_of: Optional[Dict[str, object]]) -> bool:
    """The one repeat that stops a send (the app and ``kesa pay`` alike): an
    unfinished run of exactly these rows - almost always this payout
    re-saved or rebuilt, so sending it as new would pay its paid and held
    rows again: finish that run instead - or a run file that can't be read
    (it might be one). Any other overlap is a payout of its own (every run
    stands alone) and is only mentioned before the send."""
    return bool(repeat_of) and repeat_of["kind"] in ("unfinished", "unreadable")
