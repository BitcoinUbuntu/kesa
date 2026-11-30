"""Never pay twice - a seeded, model-based chaos test of the whole money path.

A fake wallet and fake payee servers keep a ledger of every payment that left
the wallet (settled, or still pending and so maybe settling). Random sequences
of user and system actions drive the REAL code - the app's handlers (Review,
/send, It went out / It didn't go out, Check with Blink, Fix failed rows, Make a
new payout from this) and the CLI's runner path - with failures injected all
along: the process dying before or after the ``sending`` mark, mid-pay, after
the money left but before it was recorded, before or after a results file's
replace; a disk error on a write; payee servers down, reusing an invoice,
sending one for the wrong amount, one already expired or one whose hash can't
be read; wallet answers of every kind (paid, failed, pending, no answer, not
found); a second Kesa process - or an older, lock-less one, or a hand edit -
acting on the same results file mid-run; stale Review tabs; time passing.

After every action, and again after a final drain (pending payments settle,
every held row is answered truthfully, every payout resumed on a healthy
wallet until nothing is left to pay):
  * no results row was paid more than once;
  * no address received more than the rows the user actually created for it
    (a resume, a re-import or re-save of the same payout, a reorder of the same
    file adds none; a brand-new payout and "Make a new payout from this" do);
  * a row once recorded ``paid`` stays ``paid``.

The simulated user answers held rows truthfully ("Pending counts as went out")
and never reorders an id-less file in a spreadsheet before re-importing it into
the app. Every payout stands alone: a payout the user already sent, sent again
in another form after Kesa's line named the earlier run, is a new payout they
chose to make (its rows count as new payments); anything Kesa neither blocks
nor says first must never pay twice. Re-saved
copies (other separators, quoting, column order, blank lines, BOM) of any
payout, and reordered copies of an id'd one, are fair game, as is mistaking a
results file for the payout. ``user_errors=True`` adds a WRONG answer now and then ("It
didn't go out" when it did, and the reverse) - a user error, reported, not a
failure. A wrong "It didn't go out" is caught whenever the row's last payment
has a recorded hash (Kesa asks the wallet before resending it).

Fast slice: in the normal suite. Long run, and reproducing one seed:
    python tests/test_never_pay_twice.py --seeds 0:5000
    python tests/test_never_pay_twice.py --seeds 1234 -v
No network, no real key, no real send.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import csv
import hashlib
import html
import io
import os
import random
import re
import shutil
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kesa import cli, csv_io, held, runner, runs, serve  # noqa: E402
from kesa import drafts as drafts_mod  # noqa: E402
from kesa.csv_io import CsvError, load_results, read_payouts  # noqa: E402
from kesa.keystore import Credential  # noqa: E402
from kesa.models import (HELD_STATUSES, MOVABLE_STATUSES, STATUS_PAID,  # noqa: E402
                         STATUS_SENDING, Outcome, PayResult, PreparedPayment,
                         ResolveResult, WalletStatus)
from kesa.runner import PreflightError, ResultsChangedError  # noqa: E402

ADDRESSES = ("ana@pay.example", "ben@pay.example", "cy@wallet.example",
             "dee@wallet.example", "eve@zap.example")
SPARE = ("fix1@good.example", "fix2@good.example")
AMOUNTS = (21, 21, 50, 100, 333)
PASSWORD = "chaos-password-1"
PREFS = {"fee_buffer": 0}


class ChaosCrash(BaseException):
    """The process dies here (killed, power cut). A BaseException, so no
    ``except Exception`` in Kesa can treat it as an error it handles; ``finally``
    blocks still run, as the OS closes the files (and drops the locks)."""


class HarnessError(AssertionError):
    """The harness itself saw something impossible (a pay with no mark)."""


@dataclass
class Invoice:
    uid: int
    bolt11: str
    address: str
    amount: int
    payment_hash: str            # "" = the invoice's hash can't be read
    expires_at: int
    state: str = "open"          # open | pending | settled | failed
    paid_for: Optional[Tuple[str, str]] = None   # (results file, row key) that paid it
    tx_id: str = ""


@dataclass
class LRow:
    """One payment the user means to make (the oracle's unit)."""
    address: str
    amount: int
    memo: str = ""
    ref: str = ""
    max_amount: int = 0
    moved_away: bool = False      # fixed to another address: its budget went with it

    def __post_init__(self):
        self.max_amount = max(self.max_amount, self.amount)


@dataclass
class Payout:
    kind: str                     # "gui" | "cli"
    lrows: List[LRow]
    text: str                     # what the user (re)submits
    ids: List[str] = field(default_factory=list)     # cli payouts with ids
    pid: str = ""
    cli_file: Optional[Path] = None
    prev_text: str = ""
    name: str = ""
    sent: bool = False            # the user has sent it (from either tool) before
    sent_as: str = ""             # the payout's identity when it was last sent
    prev_rows: Optional[tuple] = None   # (lrows, ids, amounts) before an edit, to undo it
    source: str = ""              # a fix payout: the run its rows were moved out of


# --------------------------------------------------------------------------- #
# The world: wallet, payees, ledger, clock, oracle                             #
# --------------------------------------------------------------------------- #
class World:
    def __init__(self, seed: int, root: Path, *, user_errors: bool = False,
                 verbose: bool = False):
        self.seed = seed
        self.rng = random.Random(seed)
        self.root = root
        self.app = root / "app"
        self.app.mkdir(parents=True)
        self.cfg = self.app / "kesa.toml"
        self.cfg.write_text('backend = "blink"\nwallet_id = "w-chaos"\n', encoding="utf-8")
        self.key_file = self.app / "kesa.key.enc"
        self.key_file.write_bytes(b"not a key: the send backend is injected")
        self.cli_dir = root / "cli"
        self.cli_dir.mkdir()
        self.user_errors = user_errors
        self.verbose = verbose
        self.faults = True
        self.clock = 0.0                    # seconds added to the real clock
        self.invoices: Dict[str, Invoice] = {}
        self.by_hash: Dict[str, Invoice] = {}
        self.last_invoice: Dict[str, Invoice] = {}
        self.uid = 0
        self.down: set = set()
        self.lrows: List[LRow] = []         # every payment the user ever created
        self.payouts: List[Payout] = []
        self.file_payout: Dict[str, Payout] = {}
        self.file_keys: Dict[str, Dict[str, LRow]] = {}   # each run's row key -> payment
        self.tabs: List[Dict[str, List[str]]] = []
        self.attempt: Optional[tuple] = None
        self.lists: Dict[int, tuple] = {}
        self.paid_seen: set = set()
        # (file, key, address, had a payment hash, the wrong answer given)
        self.wrong: List[Tuple[str, str, str, bool, str]] = []
        self.proc = serve.RunManager(synchronous=True)
        self.depth = 0
        self.log: List[str] = []
        self.stats = collections.Counter()
        self.pid_n = 0
        self.cli_n = 0
        self.violations: List[str] = []

    # -- clock and randomness ----------------------------------------------
    def now(self) -> datetime:
        return datetime.now(timezone.utc) + timedelta(seconds=self.clock)

    def chance(self, p: float) -> bool:
        return self.faults and self.rng.random() < p

    def say(self, msg: str) -> None:
        self.log.append(msg)
        if self.verbose:
            print("   " * self.depth + msg)

    def new_pid(self, now=None) -> str:
        self.pid_n += 1
        alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
        rand = "".join(self.rng.choice(alphabet) for _ in range(4))
        return f"p-20261126-{(self.pid_n // 60) % 24:02d}{self.pid_n % 60:02d}-{rand}"

    def maybe_crash(self, where: str, p: float) -> None:
        if self.chance(p):
            self.stats[f"crash: {where}"] += 1
            self.say(f"CRASH {where}")
            raise ChaosCrash(where)

    # -- payee servers -------------------------------------------------------
    def issue_invoice(self, address: str, amount: int) -> Tuple[Optional[Invoice], str]:
        if address in self.down:
            return None, "callback host not allowed / unreachable"
        last = self.last_invoice.get(address)
        if last is not None and last.amount == amount and self.chance(0.08):
            self.stats["payee reused an invoice"] += 1
            return last, ""
        if self.chance(0.05):
            return None, f"invoice is for {amount + 1} sats, not the requested {amount}"
        self.uid += 1
        h = hashlib.sha256(f"{self.seed}:{self.uid}".encode()).hexdigest()
        if self.chance(0.04):
            h = ""                                       # hash not readable
        ttl = self.rng.choice((600, 3600, 3600, -300)) if self.faults else 3600
        inv = Invoice(uid=self.uid, bolt11=f"lnchaos1{self.uid}x", address=address,
                      amount=amount, payment_hash=h,
                      expires_at=int(self.now().timestamp()) + ttl)
        self.invoices[inv.bolt11] = inv
        if h:
            self.by_hash[h] = inv
        self.last_invoice[address] = inv
        return inv, ""

    # -- the wallet ------------------------------------------------------------
    def _commit(self, inv: Invoice, attempt, state: str) -> None:
        if inv.state in ("settled", "pending"):
            raise HarnessError("the fake wallet paid one invoice twice")
        inv.state = state
        inv.paid_for = (attempt[0], attempt[1])
        inv.tx_id = f"tx-{inv.uid:05d}"
        self.stats["payments"] += 1

    def pay(self, prepared: PreparedPayment, address: str, amount: int) -> PayResult:
        attempt, self.attempt = self.attempt, None
        if attempt is None or attempt[2:] != (address.strip().lower(), amount):
            raise HarnessError(f"pay {address} {amount} without its sending mark ({attempt})")
        inv = self.invoices[prepared.bolt11]
        self.meddle(attempt)
        self.maybe_crash("before the payment left", 0.04)
        if inv.state in ("settled", "pending"):
            return PayResult(outcome=Outcome.UNKNOWN, error="ALREADY_PAID")
        if inv.expires_at <= self.now().timestamp():
            inv.state = "failed"
            return PayResult(outcome=Outcome.FAILURE, error="invoice expired")
        r = self.rng.random() if self.faults else 0.0
        if r < 0.55:
            self._commit(inv, attempt, "settled")
            self.meddle(attempt, after=True)
            return PayResult(outcome=Outcome.SUCCESS, tx_id=inv.tx_id,
                             fee_sats=self.rng.choice((0, 1)),
                             settled_at=self.now().strftime("%Y-%m-%dT%H:%M:%SZ"))
        if r < 0.66:
            inv.state = "failed"
            return PayResult(outcome=Outcome.FAILURE, error="no route")
        if r < 0.74:
            self._commit(inv, attempt, "settled")
            self.meddle(attempt, after=True)
            return PayResult(outcome=Outcome.UNKNOWN, error="ReadTimeout")
        if r < 0.80:
            inv.state = "failed"
            return PayResult(outcome=Outcome.UNKNOWN, error="HTTP 502")
        if r < 0.86:
            self._commit(inv, attempt, "pending")
            return PayResult(outcome=Outcome.UNKNOWN, error="PENDING")
        if r < 0.93:
            self._commit(inv, attempt, "settled")
            self.stats["crash: after the payment left"] += 1
            self.say("CRASH after the payment left")
            raise ChaosCrash("after the payment left")
        return PayResult(outcome=Outcome.UNKNOWN, error="no answer")

    def wallet_status(self, payment_hash: str, amount: Optional[int]) -> WalletStatus:
        self.maybe_crash("asking the wallet", 0.02)
        if self.chance(0.08):
            return WalletStatus(outcome=Outcome.UNKNOWN, detail="Could not ask Blink.")
        inv = self.by_hash.get(payment_hash)
        if inv is None or inv.state == "open":
            return WalletStatus(outcome=Outcome.UNKNOWN, detail="Not found in your wallet.")
        if amount is not None and inv.amount != amount:
            return WalletStatus(outcome=Outcome.UNKNOWN, detail="Amounts differ.")
        if inv.state == "settled":
            return WalletStatus(outcome=Outcome.SUCCESS, tx_id=inv.tx_id, fee_sats=0)
        if inv.state == "pending":
            return WalletStatus(outcome=Outcome.UNKNOWN, detail="Still pending.")
        return WalletStatus(outcome=Outcome.FAILURE, detail="Failed.")

    def truth(self, path, key: str) -> str:
        """What the user finds in their wallet for one results row: "sent" when a
        payment for it left (pending counts as went out), else "not-sent"."""
        for inv in self.invoices.values():
            if inv.paid_for == (str(path), key) and inv.state in ("settled", "pending"):
                return held.OUTCOME_SENT
        return held.OUTCOME_NOT_SENT

    # -- the runner's writes: attribution + crash points ----------------------
    def on_write(self, path, records) -> None:
        if str(path).endswith(".unmerged.csv"):
            return
        now = {r.row.key(): r.status for r in records}
        ent = self.lists.get(id(records))
        if ent is None:
            self.attempt = None                    # a new run started
        else:
            for r in records:
                k = r.row.key()
                if r.status == STATUS_SENDING and ent[1].get(k) != STATUS_SENDING:
                    self.attempt = (str(path), k, r.row.address.strip().lower(),
                                    r.row.amount_sats)
        self.lists[id(records)] = (records, now)   # keeps the list alive: ids stay unique

    # -- a second process / an older lock-less one / a hand edit, mid-run ------
    def meddle(self, attempt, after: bool = False) -> None:
        if self.depth or not self.chance(0.10):
            return
        path = Path(attempt[0])
        self.depth += 1
        try:
            kind = self.rng.choice(("run", "mark", "gui-resolve", "gui-fix", "own-resolve",
                                    "lockless-mark", "lockless-move"))
            self.stats[f"meddle: {kind}"] += 1
            self.say(f"MEDDLE {kind} on {path.name} ({'after' if after else 'before'} pay)")
            try:
                if kind == "run":
                    rows = [r.row for r in load_results(path).values()]
                    try:
                        runner.run(rows, ChaosBackend(self), path, fee_buffer=0,
                                   confirm=True, report=False)
                        self.stats["!! second run was NOT refused"] += 1
                    except PreflightError as exc:
                        if exc.kind != runner.PREFLIGHT_LOCKED:
                            self.stats["!! second run refused, not by the lock"] += 1
                elif kind == "mark":
                    row = self._some_held(path, exclude_key=attempt[1])
                    if row is not None:
                        try:
                            self._mark(path, row, self.truth(path, _key(row)), locked=True)
                            self.stats["!! locked mark was NOT refused"] += 1
                        except held.HeldError:
                            pass
                elif kind in ("gui-resolve", "own-resolve"):
                    row = self._some_held(path, exclude_key=attempt[1])
                    rid = runs.run_id_for(path)
                    if row is not None and rid:
                        mgr = self.proc if kind == "own-resolve" else serve.RunManager()
                        res, _ = serve.handle_resolve(
                            _resolve_form(rid, row, self.truth(path, _key(row))),
                            self.cfg, self.key_file, PREFS, mgr,
                            password_check=lambda *a: True)
                        if res == "redirect":
                            self.stats["!! resolve mid-run was NOT refused"] += 1
                elif kind == "gui-fix":
                    rid = runs.run_id_for(path)
                    rows = _rows_where(path, MOVABLE_STATUSES)
                    if rid and rows:
                        res, _ = serve.handle_fix(_fix_form(rid, rows), self.cfg, PREFS,
                                                  serve.RunManager())
                        if res == "redirect":
                            self.stats["!! fix mid-run was NOT refused"] += 1
                elif kind == "lockless-mark":
                    # An older Kesa (no lock) or a hand edit settles ANOTHER
                    # held row, truthfully.
                    row = self._some_held(path, exclude_key=attempt[1])
                    if row is not None:
                        with contextlib.suppress(held.HeldError):
                            held._mark_held_row(path, index=row.index, row_id=row.row_id,
                                                address=row.address,
                                                amount_sats=row.amount_sats,
                                                outcome=self.truth(path, _key(row)))
                elif kind == "lockless-move":
                    rows = [r for r in _rows_where(path, MOVABLE_STATUSES)
                            if _key(r) != attempt[1]]
                    if rows:
                        with contextlib.suppress(held.HeldError):
                            held._move_rows(path, [(r.index, r.row_id, r.address,
                                                    r.amount_sats) for r in rows[:1]],
                                            payout_id=self.new_pid())
                        # Nobody builds that payout: the moved row is simply
                        # never paid (an underpay, never a double pay).
            except ChaosCrash:
                pass                        # that other process died; this one goes on
        finally:
            self.depth -= 1

    def _some_held(self, path, exclude_key=""):
        try:
            rows = [r for r in held.held_rows(path) if _key(r) != exclude_key]
        except held.HeldError:
            return None
        return self.rng.choice(rows) if rows else None

    def _mark(self, path, row, outcome, *, locked=True):
        fn = held.mark_held_row if locked else held._mark_held_row
        return fn(path, index=row.index, row_id=row.row_id, address=row.address,
                  amount_sats=row.amount_sats, outcome=outcome)

    # -- the oracle ---------------------------------------------------------------
    def budget(self) -> collections.Counter:
        b = collections.Counter()
        for lr in self.lrows:
            if not lr.moved_away:
                b[lr.address] += lr.max_amount
        return b

    def results_files(self) -> List[Path]:
        runs_dir = self.app / "runs"
        return sorted(runs_dir.glob("*.results.csv")) if runs_dir.exists() else []

    def check(self, when: str) -> None:
        committed = collections.Counter()
        per_row = collections.Counter()
        for inv in self.invoices.values():
            if inv.state in ("settled", "pending"):
                committed[inv.address] += inv.amount
                per_row[inv.paid_for] += 1
        for row, n in per_row.items():
            if n > 1:
                self.violations.append(f"{when}: row {row[1]} of {Path(row[0]).name} "
                                       f"paid {n} times")
        budget = self.budget()
        for addr, c in committed.items():
            if c > budget[addr]:
                self.violations.append(f"{when}: {addr} received {c} sats, the user's "
                                       f"rows for it total {budget[addr]}")
        for f in self.results_files():
            try:
                recs = load_results(f)
            except Exception:
                continue
            for k, rec in recs.items():
                if rec.status == STATUS_PAID:
                    self.paid_seen.add((str(f), k))
        for f, k in sorted(self.paid_seen):
            rec = load_results(f).get(k) if Path(f).exists() else None
            if rec is None or rec.status != STATUS_PAID:
                self.violations.append(f"{when}: row {k} of {Path(f).name} was paid, now "
                                       f"{rec.status if rec else 'gone'}")
                self.paid_seen.discard((f, k))
        if self.violations and self.verbose:
            print("\n".join(self.violations))


def _key(row: held.HeldRow) -> str:
    return row.row_id or f"#{row.index}"


def _rows_where(path, statuses) -> List[held.HeldRow]:
    try:
        return [r for r in held.all_rows(path) if r.status in statuses]
    except held.HeldError:
        return []


class ChaosBackend:
    """The send backend the app builds after the password: the world's wallet."""
    name = "blink"

    def __init__(self, world: World):
        self.w = world
        self.last_error = ""

    def close(self):
        pass

    def resolve(self, address: str) -> ResolveResult:
        if address in self.w.down:
            return ResolveResult(ok=False, detail="host not allowed / unreachable")
        return ResolveResult(ok=True, detail="ok", min_sats=1, max_sats=1_000_000,
                             callback="https://cb.example/lnurlp")

    def balance(self):
        if self.w.chance(0.03):
            self.last_error = "Blink did not answer."
            return None
        if self.w.chance(0.03):
            return 5
        return 100_000_000

    def prepare(self, address, amount_sats, memo=""):
        self.w.maybe_crash("fetching an invoice", 0.02)
        inv, why = self.w.issue_invoice(address, amount_sats)
        if inv is None:
            return None, f"invoice fetch failed: {why}"
        return PreparedPayment(bolt11=inv.bolt11, payment_hash=inv.payment_hash,
                               expires_at=inv.expires_at), ""

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        return self.w.pay(prepared, address, amount_sats)

    def pay(self, address, amount_sats, memo="", known_tx_ids=frozenset()):
        raise HarnessError("the runner must use prepare + pay_prepared")

    def status(self, payment_hash, amount_sats=None):
        return self.w.wallet_status(payment_hash, amount_sats)


# --------------------------------------------------------------------------- #
# Patches: crash points in every write, the shifted clock, rng payout ids      #
# --------------------------------------------------------------------------- #
_CURRENT: List[World] = []


class _ShiftedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        w = _CURRENT[-1] if _CURRENT else None
        base = datetime.now(tz)
        return base + timedelta(seconds=w.clock) if w else base


@contextlib.contextmanager
def patched(world: World):
    orig_write = csv_io.write_results
    orig_replace = held._atomic_replace

    def write_results(path, records):
        side = str(path).endswith(".unmerged.csv")
        if not side:
            world.maybe_crash("before a results write", 0.015)
            if world.chance(0.008):
                world.stats["disk error on a write"] += 1
                raise OSError("disk full (injected)")
        out = orig_write(path, records)
        world.on_write(path, records)
        if not side:
            world.maybe_crash("after a results write", 0.015)
        return out

    def atomic_replace(path, payload, *, expect):
        world.maybe_crash("before a settle/move/merge replace", 0.03)
        orig_replace(path, payload, expect=expect)
        world.maybe_crash("after a settle/move/merge replace", 0.03)

    saved = [(cli, "build_backend", cli.build_backend),
             (runner, "write_results", runner.write_results),
             (held, "_atomic_replace", held._atomic_replace),
             (held, "datetime", held.datetime),
             (serve, "new_payout_id", serve.new_payout_id),
             (cli, "_unlock_key_file", cli._unlock_key_file)]
    cli.build_backend = lambda config: ChaosBackend(world)
    # kesa pay --confirm unlocks the app's key file (made at setup) with no prompt.
    cli._unlock_key_file = lambda path: Credential("blink", "chaos-not-a-key")
    runner.write_results = write_results
    held._atomic_replace = atomic_replace
    held.datetime = _ShiftedDatetime
    serve.new_payout_id = world.new_pid
    _CURRENT.append(world)
    try:
        yield
    finally:
        _CURRENT.pop()
        for mod, name, val in saved:
            setattr(mod, name, val)


# --------------------------------------------------------------------------- #
# CSV text, as files and browsers make it                                      #
# --------------------------------------------------------------------------- #
def render_csv(rows: List[Tuple[str, int, str, str]], rng: random.Random, *,
               with_ids: bool, shuffle: bool = False, plain: bool = False) -> str:
    """Payout CSV text for (address, amount, memo, id) rows in some file style:
    column order, quoting, line endings, blank lines in the middle and at the
    end. ``shuffle`` reorders the rows too."""
    rows = list(rows)
    if shuffle:
        rng.shuffle(rows)
    cols = ["address", "amount_sats", "memo"] + (["id"] if with_ids else [])
    if not plain:
        rng.shuffle(cols)
    buf = io.StringIO()
    quoting = csv.QUOTE_ALL if (not plain and rng.random() < 0.3) else csv.QUOTE_MINIMAL
    eol = "\r\n" if (plain or rng.random() < 0.5) else "\n"
    w = csv.writer(buf, quoting=quoting, lineterminator=eol)
    w.writerow(cols)
    for (address, amount, memo, rid) in rows:
        if not plain and rng.random() < 0.12:
            w.writerow([""] * len(cols))                 # a comma-only line
        cell = {"address": address, "amount_sats": str(amount), "memo": memo, "id": rid}
        w.writerow([cell[c] for c in cols])
    text = buf.getvalue()
    if not plain and rng.random() < 0.2:
        text += eol
    return text


def browser_text(raw: str) -> str:
    """How a browser submits a hidden textarea: entities decoded, one leading
    newline dropped by the HTML parser, every line break sent as CRLF."""
    t = html.unescape(raw).replace("\r\n", "\n").replace("\r", "\n")
    if t.startswith("\n"):
        t = t[1:]
    return t.replace("\n", "\r\n")


_FORM_RE = re.compile(r'<form method="post" action="(/[a-z]+)"[^>]*>(.*?)</form>', re.S)
_TEXTAREA_RE = re.compile(r'<textarea name="([a-z_]+)" hidden>(.*?)</textarea>', re.S)
_HIDDEN_RE = re.compile(r'<input type="hidden" name="([a-z_]+)" value="([^"]*)">')


def page_forms(page: str) -> List[Tuple[str, Dict[str, List[str]]]]:
    out = []
    for action, body in _FORM_RE.findall(page):
        fields: Dict[str, List[str]] = {}
        for name, raw in _TEXTAREA_RE.findall(body):
            fields.setdefault(name, []).append(browser_text(raw))
        for name, raw in _HIDDEN_RE.findall(body):
            fields.setdefault(name, []).append(html.unescape(raw))
        out.append((action, fields))
    return out


def _resolve_form(run_id, row, outcome):
    return {"run_id": [run_id], "outcome": [outcome], "row": [str(row.index)],
            "row_id": [row.row_id], "address": [row.address],
            "amount": [str(row.amount_sats)], "confirm": ["checked"],
            "password": [PASSWORD]}


def _fix_form(run_id, rows):
    return {"run_id": [run_id], "row": [str(r.index) for r in rows],
            "row_id": [r.row_id for r in rows], "address": [r.address for r in rows],
            "amount": [str(r.amount_sats) for r in rows]}


# --------------------------------------------------------------------------- #
# The user's actions                                                           #
# --------------------------------------------------------------------------- #
class Actor:
    def __init__(self, w: World):
        self.w = w
        self.rng = w.rng
        self._pending_sent: List[tuple] = []

    # -- making payouts ------------------------------------------------------
    def _new_lrows(self, n_max=6) -> List[LRow]:
        n = self.rng.randint(1, n_max)
        rows = []
        for i in range(n):
            lr = LRow(address=self.rng.choice(ADDRESSES), amount=self.rng.choice(AMOUNTS),
                      memo=self.rng.choice(("", "", "thanks", "nov")),
                      ref=self.rng.choice(("", f"E{i}")))
            rows.append(lr)
        # Duplicate refs are not unique roster ids: drop them.
        seen = set()
        for lr in rows:
            if lr.ref in seen:
                lr.ref = ""
            seen.add(lr.ref)
        self.w.lrows.extend(rows)
        return rows

    def gui_build(self) -> Payout:
        lrows = self._new_lrows()
        with_ref = any(lr.ref for lr in lrows)
        roster = render_csv([(lr.address, lr.amount, lr.memo, lr.ref) for lr in lrows],
                            self.rng, with_ids=with_ref, plain=True)
        _lines, text = serve.build_payout_from_form(
            {"roster": [roster], "mode": ["payroll"]}, PREFS, payout_id=self.w.new_pid())
        p = Payout(kind="gui", lrows=lrows, text=text,
                   pid=split_pid(text), name="built")
        self.w.payouts.append(p)
        self.w.say(f"build payout {p.pid}: " + ", ".join(f"{lr.address} {lr.amount}"
                                                         for lr in lrows))
        return p

    def gui_import(self) -> Payout:
        lrows = self._new_lrows()
        with_ids = self.rng.random() < 0.3
        ids = [f"inv-{self.w.uid}-{i}" for i in range(len(lrows))] if with_ids else [""] * len(lrows)
        text = render_csv([(lr.address, lr.amount, lr.memo, rid)
                           for lr, rid in zip(lrows, ids)], self.rng, with_ids=with_ids)
        p = Payout(kind="gui", lrows=lrows, text=text, name="imported")
        self.w.payouts.append(p)
        self.w.say(f"import payout ({'ids' if with_ids else 'no ids'}): "
                   + ", ".join(f"{lr.address} {lr.amount}" for lr in lrows))
        return p

    def cli_new(self) -> Payout:
        lrows = self._new_lrows()
        with_ids = self.rng.random() < 0.5
        self.w.cli_n += 1
        ids = [f"r{self.w.cli_n}-{i}" for i in range(len(lrows))] if with_ids else []
        p = Payout(kind="cli", lrows=lrows, text="", ids=ids,
                   cli_file=self.w.cli_dir / f"payout{self.w.cli_n}.csv", name="cli")
        p.text = self._cli_text(p)
        p.cli_file.write_text(p.text, encoding="utf-8", newline="")
        self.w.payouts.append(p)
        self.w.say(f"cli payout {p.cli_file.name} ({'ids' if with_ids else 'no ids'}): "
                   + ", ".join(f"{lr.address} {lr.amount}" for lr in lrows))
        return p

    def _cli_text(self, p: Payout, shuffle=False) -> str:
        """The CLI payout's file. ``shuffle`` reorders its rows for good (the
        user saved the file sorted another way)."""
        ids = p.ids or [""] * len(p.lrows)
        pairs = list(zip(p.lrows, ids))
        if shuffle:
            self.rng.shuffle(pairs)
            p.lrows = [lr for lr, _i in pairs]
            p.ids = [i for _lr, i in pairs] if p.ids else []
        return render_csv([(lr.address, lr.amount, lr.memo, rid) for lr, rid in pairs],
                          self.rng, with_ids=bool(p.ids))

    # -- sending in the app ----------------------------------------------------
    def _variant(self, p: Payout) -> str:
        """The text the user brings back to the app: the payout itself, or the
        same payout re-saved by a spreadsheet (other separators, quoting,
        column order, blank lines; rows reordered only when every row has an
        id, since an id-less payout's rows are known by position)."""
        if self.rng.random() < 0.3:
            rows = [(r.address, r.amount_sats, r.memo, r.row_id)
                    for r in serve._rows_from_csv_text(p.text)]
            ids = all(r[3] for r in rows)
            self.w.stats["re-saved payout"] += 1
            text = render_csv(rows, self.rng, with_ids=any(r[3] for r in rows),
                              shuffle=ids and self.rng.random() < 0.5)
            if self.rng.random() < 0.3:
                text = "﻿" + text
            return text.lstrip("﻿")             # the upload decodes utf-8-sig
        return p.text

    def review(self, text: str, *, check: bool = True) -> Tuple[str, Dict[str, List[str]]]:
        form = {"payout_csv": [browser_text(text)]}
        if check and self.w.down and self.rng.random() < 0.4:
            # Check addresses on Review found these payees down.
            try:
                rows = serve._rows_from_csv_text(form["payout_csv"][0])
            except CsvError:
                rows = []
            bad = {r.key(): "unresolvable address: down" for r in rows
                   if r.address in self.w.down}
            if bad:
                import json
                form["checked"] = [json.dumps(bad, sort_keys=True)]
        status, page = serve.handle_review(form, self.w.cfg, self.w.key_file, PREFS,
                                           busy_path=None)
        return page, form

    def gui_send(self, p: Payout, *, strict_text: bool = False, want_send: float = 0.85) -> None:
        w = self.w
        text = p.text if strict_text else self._variant(p)
        page, _ = self.review(text, check=not strict_text)
        forms = page_forms(page)
        # "Resume that run" - not Check addresses or Make a new payout, which
        # post to Review too.
        resume = [f for a, f in forms if a == "/review"
                  and "resolve" not in f and "new_payout" not in f]
        if resume and self.rng.random() < 0.9:
            w.stats["clicked Resume that run"] += 1
            page, _ = self.review(resume[0]["payout_csv"][0], check=False)
            forms = page_forms(page)
        newp = [f for a, f in forms if a == "/review" and f.get("new_payout") == ["1"]]
        if newp:
            if not strict_text and self.rng.random() < 0.3:
                self.repeat(newp[0], p)
            return
        sends = [f for a, f in forms if a == "/send"]
        if not sends:
            w.stats["review: nothing to send"] += 1
            return
        p = self._past_the_line(p, sends[0]["payout_csv"][0])
        form = dict(sends[0])
        form["confirm"] = ["send"]
        form["password"] = [PASSWORD]
        if self.rng.random() < 0.25:
            w.tabs.append(dict(form))
        if self.rng.random() > want_send:
            return
        self.submit(form, p)

    def submit(self, form, p: Optional[Payout]) -> None:
        w = self.w
        if p is not None:
            p.sent = True
        path = runs.results_path_for_payout(w.cfg, form["payout_csv"][0])
        if p is not None:
            w.file_payout.setdefault(str(path), p)
            w.file_keys.setdefault(str(path), _keymap(p))
        w.say(f"send {path.name}")
        if p is not None:
            self._note_sent(p, form["payout_csv"][0])
        try:
            res, _page = serve.handle_send(form, w.cfg, w.key_file, PREFS, w.proc,
                                           backend_builder=lambda *a, **k: ChaosBackend(w))
        except ChaosCrash:
            self.restart()
            return
        if res == "redirect":
            w.stats[f"run: {w.proc.state}"] += 1
            if w.proc.state == "error":
                w.say(f"  stopped: {w.proc.error_message[:90]}")
        else:
            w.stats["send refused"] += 1
            w.say("  refused")

    def _past_the_line(self, p: Payout, text: str) -> Payout:
        """Every payout stands alone: a payout the user already sent, sent
        again in another form (edited, reordered) after Kesa's line said who
        earlier runs paid or owe, is a NEW payout the user chose to make - its
        rows are new payments. Returns the payout to send (``p`` unless that
        happened). Any double pay Kesa did not block or say first stays a
        violation."""
        w = self.w
        if runs.results_path_for_payout(w.cfg, text).exists():
            return p                # a re-save must reach its own file: never forgiven
        if runs.payout_identity(text) != runs.payout_identity(p.text):
            return p                # a re-save that isn't its own payout: Kesa's bug
        if p.source:
            # A fix payout's first send: its rows are the moved ones. Only
            # while they are still "moved" in the run they came from (a run
            # paying a moved row is Kesa's bug, never forgiven).
            if p.sent_as or not self._still_moved(p):     # it already has a run
                return p
        elif not (p.sent and p.sent_as and runs.payout_identity(p.text) != p.sent_as):
            return p                # not edited since it was last sent
        try:
            rows = serve._rows_from_csv_text(text)
        except CsvError:
            return p
        repeat = runs.find_repeat(w.cfg, text, rows)
        if repeat is None or runs.repeat_blocks(repeat):
            return p
        fresh = [LRow(address=lr.address, amount=lr.amount, memo=lr.memo, ref=lr.ref)
                 for lr in p.lrows]
        w.lrows.extend(fresh)
        q = Payout(kind=p.kind, lrows=fresh, text=p.text, ids=list(p.ids), pid=p.pid,
                   cli_file=p.cli_file, name=p.name + "+new")
        w.payouts[w.payouts.index(p)] = q
        w.stats["sent again past the line: a new payout"] += 1
        w.say("  (sent past the line: a new payout)")
        return q

    def _note_sent(self, p: Payout, text: str) -> None:
        """Remember the form of ``p`` that has a run (a refused send leaves
        none), so a later edit of its file is told apart from a re-send."""
        self._pending_sent.append((p, text))

    def settle_sent(self) -> None:
        for p, text in self._pending_sent:
            if runs.results_path_for_payout(self.w.cfg, text).exists():
                p.sent_as = runs.payout_identity(text) or ""      # what was really sent
        self._pending_sent.clear()

    def _still_moved(self, p: Payout) -> bool:
        keys = self.w.file_keys.get(p.source) or {}
        try:
            recs = load_results(p.source)
        except Exception:
            return False
        mine = {id(lr) for lr in p.lrows}
        return all(recs[k].status == "moved" for k, lr in keys.items()
                   if id(lr) in mine and k in recs)

    def stale_tab(self) -> None:
        if self.w.tabs:
            form = self.rng.choice(self.w.tabs)
            self.w.stats["stale tab submitted"] += 1
            self.submit(form, None)

    def repeat(self, form, src: Payout) -> None:
        """Make a new payout from this (a fully paid payout): new payments."""
        status, page = serve.handle_review(form, self.w.cfg, self.w.key_file, PREFS)
        texts = [f["payout_csv"][0] for a, f in page_forms(page) if "payout_csv" in f]
        if not texts:
            return
        rows = serve._rows_from_csv_text(texts[0])
        lrows = [LRow(address=r.address, amount=r.amount_sats, memo=r.memo) for r in rows]
        self.w.lrows.extend(lrows)
        p = Payout(kind="gui", lrows=lrows, text=texts[0], pid=split_pid(texts[0]),
                   name="repeat")
        self.w.payouts.append(p)
        self.w.stats["made a new payout from a paid one"] += 1
        self.w.say(f"new payout from a paid one: {p.pid}")

    def restart(self) -> None:
        self.w.proc = serve.RunManager(synchronous=True)
        self.w.say("(app restarted)")

    # -- sending with the CLI ---------------------------------------------------
    def cli_send(self, p: Payout, *, strict_text: bool = False) -> None:
        """``kesa pay <file> --confirm`` in the app's folder: the payout's own
        file (a CLI payout, maybe reordered, re-saved or edited first), or an
        app payout's download."""
        w = self.w
        edited = False
        if p.kind == "cli" and not strict_text:
            r = self.rng.random()
            if r < 0.2:
                p.prev_rows = (list(p.lrows), list(p.ids), [lr.amount for lr in p.lrows])
                p.prev_text, p.text = p.text, self._cli_text(p, shuffle=True)
                edited = not p.ids                 # an id-less reorder is a new payout
                w.say("  (file reordered)")
            elif r < 0.3:
                self._cli_edit(p)
                edited = True
            elif r < 0.5:
                p.text = self._cli_text(p)                  # re-saved, same rows
        if p.kind == "cli":
            path = p.cli_file
        else:
            path = w.cli_dir / f"download-{p.pid or id(p)}.csv"
            w.stats["app payout sent with kesa pay"] += 1
        text = p.text if (p.kind == "cli" or strict_text) else self._variant(p)
        path.write_text(text, encoding="utf-8", newline="")
        results = runs.results_path_for_payout(w.cfg, text)
        p = self._past_the_line(p, text)
        p.sent = True
        w.file_payout.setdefault(str(results), p)
        w.file_keys.setdefault(str(results), _keymap(p))
        args = ["pay", str(path), "--confirm", "--config", str(w.cfg), "--fee-buffer", "0"]
        w.say(f"kesa pay {path.name} --confirm")
        self._note_sent(p, text)
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                rc = cli.main(args)
            w.stats[f"cli run: exit {rc}"] += 1
            if rc == 2 and edited and p.prev_text and self.rng.random() < 0.8:
                self._undo_edit(p)              # refused: the user undoes the edit
        except OSError:
            w.stats["cli run: disk error"] += 1
        except ChaosCrash:
            pass

    def _undo_edit(self, p: Payout) -> None:
        p.text, p.prev_text = p.prev_text, ""
        if p.prev_rows is not None:
            p.lrows, p.ids, amounts = p.prev_rows
            for lr, amount in zip(p.lrows, amounts):
                lr.amount = amount
        p.prev_rows = None
        p.cli_file.write_text(p.text, encoding="utf-8", newline="")
        self.w.say("  (edit undone)")

    def _cli_edit(self, p: Payout) -> None:
        """The user edits their own CSV: add a row, drop one, or change an
        amount. A new row is a new payment; a changed amount counts once, at
        the larger amount."""
        p.prev_text = p.text
        p.prev_rows = (list(p.lrows), list(p.ids), [lr.amount for lr in p.lrows])
        r = self.rng.random()
        if r < 0.4 or len(p.lrows) < 2:
            lr = LRow(address=self.rng.choice(ADDRESSES), amount=self.rng.choice(AMOUNTS))
            self.w.lrows.append(lr)
            at = self.rng.randint(0, len(p.lrows))
            p.lrows.insert(at, lr)
            if p.ids:
                self.w.cli_n += 1
                p.ids.insert(at, f"r{self.w.cli_n}-new")
            self.w.say(f"  (row added at {at + 1}: {lr.address} {lr.amount})")
        elif r < 0.7:
            at = self.rng.randrange(len(p.lrows))
            p.lrows.pop(at)
            if p.ids:
                p.ids.pop(at)
            self.w.say(f"  (row {at + 1} dropped)")
        else:
            lr = self.rng.choice(p.lrows)
            lr.amount = self.rng.choice(AMOUNTS)
            lr.max_amount = max(lr.max_amount, lr.amount)
            self.w.say(f"  (amount changed: {lr.address} {lr.amount})")
        p.text = self._cli_text(p)

    def results_as_payout(self) -> None:
        """The user mistakes a results file for the payout: imports it into the
        app, or runs ``kesa pay`` on it. Its statuses must never be ignored."""
        w = self.w
        files = w.results_files()
        if not files:
            return
        path = self.rng.choice(files)
        w.stats["results file used as a payout"] += 1
        w.say(f"(user sends the results file {path.name} as a payout)")
        if self.rng.random() < 0.5:
            page, _ = self.review(path.read_text(encoding="utf-8"), check=False)
            if any(a == "/send" for a, _f in page_forms(page)):
                w.stats["!! results file offered for sending"] += 1
                form = {**[f for a, f in page_forms(page) if a == "/send"][0],
                        "confirm": ["send"], "password": [PASSWORD]}
                self.submit(form, None)
        else:
            out = io.StringIO()
            with contextlib.suppress(OSError, ChaosCrash), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                rc = cli.main(["pay", str(path), "--confirm", "--config", str(w.cfg),
                               "--fee-buffer", "0"])
                if rc != 2:
                    w.stats["!! results file read as a payout"] += 1

    # -- held rows ------------------------------------------------------------
    def _answer(self, path, row) -> str:
        right = self.w.truth(path, _key(row))
        if self.w.user_errors and self.rng.random() < 0.2:
            wrong = (held.OUTCOME_NOT_SENT if right == held.OUTCOME_SENT
                     else held.OUTCOME_SENT)
            self.w.wrong.append((str(path), _key(row), row.address,
                                 bool(row.payment_hash), wrong))
            self.w.stats["user answered wrongly"] += 1
            self.w.say(f"  (WRONG answer: {wrong}, truth {right})")
            return wrong
        return right

    def settle(self) -> None:
        w = self.w
        files = [f for f in w.results_files() if _rows_where(f, HELD_STATUSES)]
        if not files:
            return
        path = self.rng.choice(files)
        row = self.rng.choice(_rows_where(path, HELD_STATUSES))
        outcome = self._answer(path, row)
        w.say(f"settle {path.name} row {row.index} ({row.status}) -> {outcome}")
        rid = runs.run_id_for(path)
        try:
            if rid:
                res, _ = serve.handle_resolve(_resolve_form(rid, row, outcome), w.cfg,
                                              w.key_file, PREFS, w.proc,
                                              password_check=lambda *a: True)
                w.stats["settle: " + ("done" if res == "redirect" else "refused")] += 1
            else:
                try:
                    held.mark_held_row(path, index=row.index, row_id=row.row_id,
                                       address=row.address, amount_sats=row.amount_sats,
                                       outcome=outcome)
                    w.stats["cli settle: done"] += 1
                except held.HeldError:
                    w.stats["cli settle: refused"] += 1
        except ChaosCrash:
            self.restart()

    def check_wallet(self) -> None:
        w = self.w
        files = [f for f in w.results_files() if runs.run_id_for(f)]
        rows = [(f, r) for f in files for r in _rows_where(f, HELD_STATUSES)
                if re.fullmatch(r"[0-9a-f]{64}", r.payment_hash or "")]
        if not rows:
            return
        path, row = self.rng.choice(rows)
        form = {"run_id": [runs.run_id_for(path)], "row": [str(row.index)],
                "row_id": [row.row_id], "address": [row.address],
                "amount": [str(row.amount_sats)], "payment_hash": [row.payment_hash],
                "password": [PASSWORD]}
        w.say(f"Check with Blink {path.name} row {row.index}")
        try:
            res, _ = serve.handle_check(form, w.cfg, w.key_file, PREFS, w.proc,
                                        backend_builder=lambda *a, **k: ChaosBackend(w),
                                        now=w.now())
            w.stats["check: " + ("recorded" if res == "redirect" else "no change")] += 1
        except ChaosCrash:
            self.restart()

    def fix(self) -> None:
        """Fix failed rows: move them to a new payout, maybe fix an address,
        build it (the same payments, now in the new payout)."""
        w = self.w
        files = [f for f in w.results_files() if runs.run_id_for(f)
                 and _rows_where(f, MOVABLE_STATUSES) and str(f) in w.file_payout]
        if not files:
            return
        path = self.rng.choice(files)
        rows = _rows_where(path, MOVABLE_STATUSES)
        src = w.file_payout[str(path)]
        keymap = w.file_keys.get(str(path)) or _keymap(src)
        w.say(f"fix failed rows of {path.name}: rows {[r.index for r in rows]}")
        try:
            res, _ = serve.handle_fix(_fix_form(runs.run_id_for(path), rows), w.cfg,
                                      PREFS, w.proc, now=w.now())
        except ChaosCrash:
            self.restart()
            return
        if res != "redirect":
            w.stats["fix: refused"] += 1
            return
        w.stats["fix: moved"] += 1
        draft = drafts_mod.current_draft(w.cfg)
        if draft is None or not draft.builder:
            return
        roster = draft.builder.get("roster", "")
        pid = draft.builder.get("payout_id", "")
        moved = [keymap.get(_key(r)) for r in rows]
        if any(m is None for m in moved):
            raise HarnessError("a moved row has no payment in the model")
        lines = roster.splitlines()
        if self.rng.random() < 0.4 and len(lines) > 1:
            # The user fixes one address in the builder.
            i = self.rng.randrange(1, len(lines))
            new_addr = self.rng.choice(SPARE)
            old = moved[i - 1].address
            if old in lines[i]:
                lines[i] = lines[i].replace(old, new_addr, 1)
                # The payment now goes to the fixed address: a new row for the
                # fix payout carries it; the original payout's row (its file
                # still says the old address) may no longer be paid at all.
                was = moved[i - 1]
                moved[i - 1] = LRow(address=new_addr, amount=was.amount, memo=was.memo,
                                    max_amount=was.max_amount)
                w.lrows.append(moved[i - 1])
                was.moved_away = True
                w.say(f"  (address fixed: {old} -> {new_addr})")
            roster = "\n".join(lines) + "\n"
        try:
            _l, text = serve.build_payout_from_form(
                {"roster": [roster], "mode": ["payroll"], "payout_id": [pid]}, PREFS)
        except Exception as exc:      # a roster the builder refuses: nothing built
            w.say(f"  build refused: {exc}")
            return
        p = Payout(kind="gui", lrows=moved, text=text, pid=split_pid(text), name="fix",
                   source=str(path))
        w.payouts.append(p)
        w.say(f"  built the fix payout {p.pid}")

    # -- the world moving on -----------------------------------------------------
    def time_passes(self) -> None:
        w = self.w
        w.clock += 2 * 3600
        past = time.time() - 3 * 3600
        for folder in (w.app / "runs", w.cli_dir):
            if folder.exists():
                for f in folder.iterdir():
                    with contextlib.suppress(OSError):
                        os.utime(f, (past, past))
        w.say("(two hours pass)")

    def payee_flap(self) -> None:
        addr = self.rng.choice(ADDRESSES)
        if addr in self.w.down:
            self.w.down.discard(addr)
            self.w.say(f"(payee {addr} back up)")
        else:
            self.w.down.add(addr)
            self.w.say(f"(payee {addr} down)")

    def pending_settle(self) -> None:
        for inv in self.w.invoices.values():
            if inv.state == "pending" and self.rng.random() < 0.6:
                inv.state = "settled" if self.rng.random() < 0.6 else "failed"
                self.w.say(f"(pending payment {inv.uid} {inv.state})")


def split_pid(text: str) -> str:
    from kesa.split import payout_id_of
    return payout_id_of([r.row_id for r in serve._rows_from_csv_text(text)]) or ""


def _keymap(p: Payout) -> Dict[str, LRow]:
    """Row key -> the payment it stands for, for the text this payout sent."""
    rows = read_payouts(p.cli_file) if p.kind == "cli" else serve._rows_from_csv_text(p.text)
    return {r.key(): lr for lr, r in zip(p.lrows, rows)}


# --------------------------------------------------------------------------- #
# A sequence                                                                   #
# --------------------------------------------------------------------------- #
ACTIONS = (("gui_build", 8), ("gui_import", 4), ("cli_new", 4), ("send", 30),
           ("stale_tab", 3), ("settle", 10), ("check_wallet", 6), ("fix", 5),
           ("time_passes", 5), ("payee_flap", 4), ("pending_settle", 3),
           ("restart", 2), ("results_as_payout", 1))


@dataclass
class Result:
    seed: int
    violations: List[str]
    stats: collections.Counter
    log: List[str]
    wrong: list
    error: str = ""


def run_sequence(seed: int, *, steps: int = 30, user_errors: bool = False,
                 verbose: bool = False) -> Result:
    root = Path(tempfile.mkdtemp(prefix=f"kesa-chaos-{seed}-"))
    w = World(seed, root, user_errors=user_errors, verbose=verbose)
    a = Actor(w)
    names = [n for n, _ in ACTIONS]
    weights = [wt for _, wt in ACTIONS]
    error = ""
    try:
        with patched(w):
            for step in range(steps):
                if not w.payouts:
                    name = w.rng.choice(("gui_build", "gui_import", "cli_new"))
                else:
                    name = w.rng.choices(names, weights)[0]
                if name == "send":
                    p = w.rng.choice(w.payouts)
                    # Mostly with its own tool; now and then with the other.
                    in_app = (p.kind == "gui") != (w.rng.random() < 0.2)
                    (a.gui_send if in_app else a.cli_send)(p)
                else:
                    getattr(a, name)()
                a.settle_sent()
                w.check(f"step {step + 1} ({name})")
                if w.violations and not user_errors:
                    break
            if not w.violations or user_errors:
                drain(w, a)
                w.check("after the drain")
    except Exception:
        error = traceback.format_exc()
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return Result(seed=seed, violations=w.violations, stats=w.stats, log=w.log,
                  wrong=w.wrong, error=error)


def drain(w: World, a: Actor) -> None:
    """Nothing goes wrong any more: pending payments settle, every held row is
    answered truthfully, a side file is folded in by hand, and every payout is
    resumed until nothing is left to pay."""
    w.say("-- drain --")
    w.faults = False
    w.down.clear()
    for inv in w.invoices.values():
        if inv.state == "pending":
            inv.state = "settled" if w.rng.random() < 0.7 else "failed"
    for _round in range(4):
        a.time_passes()
        a.restart()
        for f in w.results_files():
            side = Path(str(f) + ".unmerged.csv")
            if side.exists():
                fold_side_file(f, side)
                w.stats["side file folded in by hand"] += 1
            for row in _rows_where(f, HELD_STATUSES):
                with contextlib.suppress(held.HeldError):
                    w._mark(f, row, a._answer(f, row))
        for p in list(w.payouts):
            if p.kind == "gui":
                a.gui_send(p, strict_text=True, want_send=1.0)
            else:
                a.cli_send(p, strict_text=True)
            a.settle_sent()


def fold_side_file(results: Path, side: Path) -> None:
    """What the side file's message asks the user to do: put each record into
    the results file (by key), then remove the side file."""
    main = list(load_results(results).values())
    extra = load_results(side)
    for i, rec in enumerate(main):
        if rec.row.key() in extra:
            main[i] = extra[rec.row.key()]
    csv_io.write_results(results, main)
    side.unlink()


# --------------------------------------------------------------------------- #
# pytest: the fast slice                                                       #
# --------------------------------------------------------------------------- #
FAST_SEEDS = int(os.environ.get("KESA_CHAOS_SEQUENCES", "30"))


def _explain(res: Result) -> str:
    return (f"seed {res.seed}: " + "; ".join(res.violations[:3]) + (res.error or "")
            + "\n  " + "\n  ".join(res.log[-60:])
            + f"\nReproduce: python tests/test_never_pay_twice.py --seeds {res.seed} -v")


def test_never_pay_twice_fast_slice():
    totals = collections.Counter()
    for seed in range(FAST_SEEDS):
        res = run_sequence(seed)
        assert not res.error, _explain(res)
        assert not res.violations, _explain(res)
        totals.update(res.stats)
    # The slice must really drive both tools: if kesa pay could no longer send
    # here (say, it stopped finding a key), every CLI run would end in exit 2
    # and the slice would pass while proving nothing about the CLI.
    assert totals["cli run: exit 0"] > 0, dict(totals)
    assert totals["payments"] > 0, dict(totals)


def test_a_wrong_answer_overpays_only_when_the_wallet_cant_be_asked():
    """A wrong "It didn't go out" is caught by asking the wallet about the
    row's last payment before resending it. Only a row with no recorded
    payment hash (an invoice whose hash couldn't be read) has nothing to ask
    about: a wrong answer there is the one way left to overpay."""
    for seed in range(1000, 1000 + max(10, FAST_SEEDS // 3)):
        res = run_sequence(seed, user_errors=True)
        assert not res.error, _explain(res)
        blind = [(f"row {k} of {Path(f).name} ", addr) for f, k, addr, had_hash, answer
                 in res.wrong if not had_hash and answer == held.OUTCOME_NOT_SENT]
        for v in res.violations:
            assert any(row in v or f" {addr} received" in v for row, addr in blind),                 _explain(res)


# --------------------------------------------------------------------------- #
# The long run                                                                  #
# --------------------------------------------------------------------------- #
def _seeds(spec: str) -> List[int]:
    if ":" in spec:
        lo, hi = spec.split(":")
        return list(range(int(lo), int(hi)))
    return [int(s) for s in spec.split(",")]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seeds", default="0:200")
    ap.add_argument("--steps", type=int, default=30)
    ap.add_argument("--user-errors", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    total = collections.Counter()
    bad = []
    t0 = time.time()
    for seed in _seeds(args.seeds):
        res = run_sequence(seed, steps=args.steps, user_errors=args.user_errors,
                           verbose=args.verbose)
        total.update(res.stats)
        total["sequences"] += 1
        if res.violations or res.error:
            bad.append(res)
            print(_explain(res))
            print()
    print(f"{total['sequences']} sequences in {time.time() - t0:.0f}s, "
          f"{len(bad)} with a violation or error")
    for k, v in sorted(total.items()):
        print(f"  {k}: {v}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
