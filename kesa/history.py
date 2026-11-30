"""Runs history: every GUI run in ``runs/``, newest first. READ-ONLY.

Each results file there (``kesa-run-<32 hex>.results.csv``) is summarised for
the Runs list: when it was paid (or, with nothing paid, when the file was last
written), its payout id, paid / total, total sats, and how it ended - the same
words the report uses (Complete / Finished · N held / Finished · N failed /
Stopped).

The in-flight run's file (``busy``) is NEVER opened: on Windows a reader holding
it open can make the runner's atomic replace fail mid-run. It is listed as in
progress from its directory entry alone.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from .csv_io import load_results
from .report import _stats, last_settled
from .split import payout_id_of

RUN_FILE_RE = re.compile(r"kesa-run-([0-9a-f]{32})\.results\.csv")
# Bounds, so a stray huge file or a crowded folder cannot stall the page.
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_RUNS = 500

# How a run ended (the report's words, without a live run).
COMPLETE, HELD, FAILED, SKIPPED, STOPPED, LIVE, UNREADABLE = (
    "complete", "held", "failed", "skipped", "stopped", "live", "unreadable")


@dataclass
class RunEntry:
    run_id: str
    name: str                       # the results file's name
    status: str                     # one of the constants above
    when: Optional[datetime]        # last paid, else the file's modified time (UTC)
    paid_date: bool = False         # True when ``when`` is a payment time
    payout_id: Optional[str] = None
    paid: int = 0
    total: int = 0
    total_sats: int = 0
    sent_sats: int = 0              # sats of the paid rows
    count: int = 0                  # N held / N failed
    held: int = 0                   # rows held (outcome unknown; never resent)
    failed: int = 0                 # rows that definitely failed

    @property
    def needs_attention(self) -> bool:
        """Held or failed rows, or rows never tried: the user has a step left."""
        return (self.status in (HELD, FAILED, SKIPPED)
                or (self.status == STOPPED and self.total > 0))


def _mtime(st) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _summarise(path: Path, run_id: str, mtime: Optional[datetime]) -> RunEntry:
    records = list(load_results(path).values())
    s = _stats(records)
    held = s.unknown + s.sending          # no run in flight: sending = held
    if s.pending or not records:
        status, count = STOPPED, 0
    elif held:
        status, count = HELD, held
    elif s.failed:
        status, count = FAILED, s.failed
    elif s.invalid:
        status, count = SKIPPED, s.invalid
    else:
        status, count = COMPLETE, 0
    settled = last_settled(records)
    return RunEntry(
        run_id=run_id, name=path.name, status=status,
        when=settled or mtime, paid_date=settled is not None,
        payout_id=payout_id_of([r.row.row_id for r in records]),
        paid=s.paid, total=s.total,
        total_sats=sum(r.row.amount_sats for r in records), sent_sats=s.sent_sats,
        count=count, held=held, failed=s.failed)


def list_runs(runs_dir: str | Path, *, busy: Optional[str | Path] = None
              ) -> List[RunEntry]:
    """Every GUI run in ``runs_dir``, newest first (at most MAX_RUNS).

    ``busy`` is the in-flight run's results file: listed as LIVE, never read.
    An unreadable or oversized file is listed as UNREADABLE rather than hidden.
    """
    try:
        entries = list(os.scandir(runs_dir))
    except OSError:                 # no runs/ yet (nothing sent) or unreadable
        return []
    busy_name = Path(busy).name if busy is not None else None
    busy_dir = Path(busy).parent if busy is not None else None
    found = []
    for e in entries:
        m = RUN_FILE_RE.fullmatch(e.name)
        if not m:
            continue
        try:
            if not e.is_file():
                continue
            st = e.stat()
        except OSError:
            continue
        found.append((st, e, m.group(1)))
    # The newest files first, so the cap keeps the recent ones.
    found.sort(key=lambda t: t[0].st_mtime, reverse=True)

    out: List[RunEntry] = []
    for st, e, run_id in found[:MAX_RUNS]:
        path = Path(e.path)
        mtime = _mtime(st)
        if (busy_name is not None and e.name == busy_name
                and _same_dir(path.parent, busy_dir)):
            out.append(RunEntry(run_id=run_id, name=e.name, status=LIVE, when=mtime))
            continue
        if st.st_size > MAX_FILE_BYTES:
            out.append(RunEntry(run_id=run_id, name=e.name, status=UNREADABLE,
                                when=mtime))
            continue
        try:
            out.append(_summarise(path, run_id, mtime))
        except Exception:
            out.append(RunEntry(run_id=run_id, name=e.name, status=UNREADABLE,
                                when=mtime))
    floor = datetime.min.replace(tzinfo=timezone.utc)
    # A live run is always first; then by date (paid, else written), newest first.
    out.sort(key=lambda r: (r.status == LIVE, r.when or floor, r.name), reverse=True)
    return out


def _same_dir(a: Path, b: Optional[Path]) -> bool:
    if b is None:
        return False
    try:
        return os.path.samefile(a, b)
    except OSError:
        return Path(a) == Path(b)
