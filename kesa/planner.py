"""Build and print the dry-run plan.

For each input row: resolve the address (LUD-16), check the amount is within the
address's min/max sendable, and note any status carried over from an existing
results CSV. Nothing is sent. The plan is printed per row, then aggregated per
address, with a grand total of what WOULD be paid this run.

A live run's plan does not look addresses up (``resolve=False``): the runner
looks each one up just before that row's payment, with ``lookup_address`` and
``lookup_problem`` below, so the reasons a row is skipped are the same.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

from .csv_io import ResultRecord
from .fees import low_buffer_warning_for_plan
from .held import user_marked_not_sent
from .models import (HELD_STATUSES, PAYABLE_PRIOR_STATUSES, STATUS_GIVEN_UP, STATUS_MOVED,
                     STATUS_PAID,
                     PayoutRow, PlanItem, ResolveResult, TERMINAL_PAID_STATUSES)


@dataclass
class Plan:
    items: List[PlanItem]

    @property
    def to_pay(self) -> List[PlanItem]:
        return [it for it in self.items if it.will_pay]

    @property
    def total_to_pay_sats(self) -> int:
        return sum(it.row.amount_sats for it in self.to_pay)

    @property
    def invalid(self) -> List[PlanItem]:
        return [it for it in self.items if not it.valid]

    @property
    def lookup_failed(self) -> List[PlanItem]:
        """Rows invalid only because of their lookup (unresolvable, or the
        amount outside the address's limits). A live run looks them up again."""
        return [it for it in self.items if not it.valid and it.resolve is not None]

    @property
    def already_paid(self) -> List[PlanItem]:
        return [it for it in self.items if it.valid and it.prior_status in TERMINAL_PAID_STATUSES]

    @property
    def held(self) -> List[PlanItem]:
        return [it for it in self.items if it.valid and it.prior_status in HELD_STATUSES]

    @property
    def moved(self) -> List[PlanItem]:
        return [it for it in self.items if it.valid and it.prior_status == STATUS_MOVED]

    @property
    def given_up(self) -> List[PlanItem]:
        return [it for it in self.items if it.valid and it.prior_status == STATUS_GIVEN_UP]

    def per_address_totals(self) -> Dict[str, int]:
        totals: Dict[str, int] = {}
        for it in self.to_pay:
            totals[it.row.address] = totals.get(it.row.address, 0) + it.row.amount_sats
        return totals


class PlanStopped(Exception):
    """``build_plan``'s ``should_stop`` said stop: the plan was not finished."""


def reused_lookup(reuse: Optional[Callable[[str], Optional[ResolveResult]]],
                  address: str) -> Optional[ResolveResult]:
    """``reuse(address)``'s answer when it is a successful lookup, else None
    (look the address up). Only a success is ever reused; never raises."""
    if reuse is None:
        return None
    try:
        res = reuse(address)
    except Exception:
        return None
    return res if isinstance(res, ResolveResult) and res.ok else None


def lookup_address(backend, address: str) -> ResolveResult:
    """Look ``address`` up over LUD-16 (``backend.resolve``). Never raises: an
    odd answer fails this row, not the payout."""
    try:
        res = backend.resolve(address)
    except Exception:
        return ResolveResult(ok=False, detail="address check failed")
    if not isinstance(res, ResolveResult):
        return ResolveResult(ok=False, detail="address check failed")
    return res


def lookup_problem(row: PayoutRow, res: ResolveResult) -> str:
    """Why ``row`` can't be paid on lookup ``res`` ("" when it can): the address
    didn't resolve, or the amount is outside its min/max. The dry run's plan and
    a live run's per-row lookup give the same reasons."""
    if not res.ok:
        return f"unresolvable address: {res.detail}"
    if res.min_sats is not None and row.amount_sats < res.min_sats:
        return f"amount {row.amount_sats} below min {res.min_sats} sats"
    if res.max_sats is not None and row.amount_sats > res.max_sats:
        return f"amount {row.amount_sats} above max {res.max_sats} sats"
    return ""


def build_plan(
    rows: List[PayoutRow],
    backend,
    prior: Optional[Dict[str, ResultRecord]] = None,
    resolve: bool = True,
    exclude: Optional[Dict[str, str]] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    reuse: Optional[Callable[[str], Optional[ResolveResult]]] = None,
) -> Plan:
    """Resolve + validate every row. `prior` carries statuses from a results CSV.

    ``progress(done, total)`` is told after each row when resolving (display
    only: the app counts the lookups up). It never decides anything.

    ``should_stop`` (a live run's Stop) is asked before each row's lookup;
    True raises PlanStopped, so no more addresses are looked up.

    resolve=False skips the network LUD-16 step (useful when you only want the
    carried-over state) — but the default dry-run resolves everything.

    ``exclude`` maps row keys to a reason: rows the user was shown as NOT to be
    sent (the GUI's address check). They are invalid here, never resolved, so a
    send never pays more rows than the review showed. A row already paid, held
    or moved is never affected (it is not paid anyway; its record stays).

    ``reuse(address)`` (the app's send only; the CLI never passes it) may
    return a fresh successful lookup of exactly that address, made moments ago
    by the app's address check: it is used instead of ``backend.resolve``, and
    the amount is still checked against its limits. None -> looked up as usual.
    """
    prior = prior or {}
    exclude = exclude or {}
    # Cache resolutions so a repeated address is only looked up once.
    resolve_cache: Dict[str, object] = {}
    items: List[PlanItem] = []

    def _tell(done: int) -> None:
        if progress is not None and resolve:
            try:
                progress(done, len(rows))
            except Exception:
                pass                # a display hook never stops a plan

    for done, row in enumerate(rows, 1):
        if should_stop is not None and should_stop():
            raise PlanStopped
        if done > 1:
            _tell(done - 1)
        prior_rec = prior.get(row.key())
        prior_status = prior_rec.status if prior_rec else None

        # Guard: if a prior record exists at this key for a DIFFERENT address or
        # amount, the input changed under a resumed run — refuse to treat them as
        # the same row.
        if prior_rec is not None:
            same = (prior_rec.row.address.lower() == row.address.lower()
                    and prior_rec.row.amount_sats == row.amount_sats)
            if not same:
                items.append(PlanItem(
                    row=row, valid=False,
                    reason=(f"input changed since last run for key {row.key()!r} "
                            f"(was {prior_rec.row.address} {prior_rec.row.amount_sats} sats)"),
                    prior_status=prior_status,
                ))
                continue

        res = None
        reason = ""
        valid = True
        # A row already paid or held is never paid in this run, so it is never
        # resolved either: a payee's LNURL server being down (or changing its
        # limits) must not turn it "invalid", which the runner would record as
        # ``skipped`` - a status a later run pays again.
        settled = prior_status not in PAYABLE_PRIOR_STATUSES
        # A row a person marked "It didn't go out" is never excluded by the
        # address check: excluded, it would keep its mark (no wallet check
        # this run) and, every Review excluding it again, never get a way out.
        # The run asks the wallet first; once that clears it, a failed lookup
        # skips it like any row (and Fix failed rows can move it).
        marked = prior_rec is not None and user_marked_not_sent(prior_rec.error)
        if not settled and row.key() in exclude and not marked:
            items.append(PlanItem(row=row, valid=False,
                                  reason=str(exclude[row.key()]) or "address check failed",
                                  prior_status=prior_status))
            continue
        if resolve and not settled:
            if row.address.lower() in resolve_cache:
                res = resolve_cache[row.address.lower()]
            else:
                res = reused_lookup(reuse, row.address)
                if res is None:
                    res = lookup_address(backend, row.address)
                resolve_cache[row.address.lower()] = res
            reason = lookup_problem(row, res)
            valid = not reason

        items.append(PlanItem(row=row, valid=valid, reason=reason,
                              resolve=res, prior_status=prior_status))

    if rows:
        _tell(len(rows))
    return Plan(items=items)


def review_fingerprint(rows: List[PayoutRow],
                       prior: Optional[Dict[str, ResultRecord]] = None,
                       exclude: Optional[Dict[str, str]] = None) -> str:
    """A short hash of what a review showed: every row (key, address, amount,
    memo) and the status its results file holds for it. Offline (no resolve), so
    the send can recompute it and refuse if anything changed since the review -
    e.g. a held row marked "didn't go out" in another tab, which would make it
    to-pay without the user ever seeing it as such.

    ``exclude`` (rows shown as not to be sent, see ``build_plan``) is part of
    it, so a send can never drop or add an exclusion the review did not show.
    With none, the hash is the same as before exclusions existed."""
    prior = prior or {}
    parts = []
    for row in rows:
        rec = prior.get(row.key())
        parts.append([row.key(), row.address.strip().lower(), int(row.amount_sats),
                      row.memo,
                      None if rec is None else [rec.status, rec.row.address.strip().lower(),
                                                int(rec.row.amount_sats)]])
    keys = {row.key() for row in rows}
    skip = sorted(k for k in (exclude or {}) if k in keys)
    if skip:
        parts.append(["exclude", skip])
    blob = json.dumps(parts, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("ascii")).hexdigest()[:32]


def format_plan(plan: Plan, *, live: bool, fee_buffer: int,
                balance: Optional[int] = None, fee_basis: str = "",
                live_needed: Optional[int] = None) -> str:
    """Render the plan as the text printed to the terminal.

    ``live_needed`` (a dry run's): what a live run's balance check will ask
    for, when that is more than this plan needs - a live run looks the rows
    whose lookup failed here up again, so it counts them too."""
    out: List[str] = []
    mode = "LIVE RUN" if live else "DRY RUN – nothing will be sent"
    out.append("")
    out.append(f"  Kesa payout plan  ·  {mode}")
    out.append("  " + "─" * 58)

    header = f"  {'#':>3}  {'status':<9} {'amount':>12}  {'address':<28} memo"
    out.append(header)
    for i, it in enumerate(plan.items, start=1):
        amt = f"{it.row.amount_sats:,}"
        addr = (it.row.address[:27] + "…") if len(it.row.address) > 28 else it.row.address
        if not it.valid:
            tag = "INVALID"
            note = it.reason
        elif it.prior_status in TERMINAL_PAID_STATUSES:
            tag = "paid ✓"
            note = "already paid – skip"
        elif it.prior_status in HELD_STATUSES:
            tag = f"{it.prior_status} ❓"
            note = "held – will NOT resend (check wallet)"
        elif it.prior_status == STATUS_MOVED:
            tag = "moved"
            note = "moved to another payout – not sent here"
        elif it.prior_status == STATUS_GIVEN_UP:
            tag = "given up"
            note = "given up by you – never sent here"
        elif it.prior_status not in PAYABLE_PRIOR_STATUSES:
            tag = "unknown"
            note = f"status {it.prior_status!r} not recognised – NOT sent"
        elif it.prior_status == "failed":
            tag = "retry"
            note = it.row.memo
        else:
            tag = "to pay"
            note = it.row.memo
        out.append(f"  {i:>3}  {tag:<9} {amt:>12}  {addr:<28} {note}")

    out.append("  " + "─" * 58)

    totals = plan.per_address_totals()
    if len(totals) != len(plan.to_pay):
        out.append(f"  Per-address totals ({len(totals)} unique addresses):")
        for addr, total in sorted(totals.items(), key=lambda kv: -kv[1]):
            out.append(f"      {total:>12,}  {addr}")
        out.append("  " + "─" * 58)

    n_pay = len(plan.to_pay)
    out.append(f"  To pay this run : {n_pay} row(s)   {plan.total_to_pay_sats:,} sats")
    if plan.already_paid:
        out.append(f"  Already paid    : {len(plan.already_paid)} row(s) (skipped)")
    if plan.held:
        out.append(f"  Held (❓)        : {len(plan.held)} row(s) – NOT resent, resolve by hand")
    if plan.moved:
        out.append(f"  Moved           : {len(plan.moved)} row(s) – paid by another payout, not here")
    if plan.given_up:
        out.append(f"  Given up        : {len(plan.given_up)} row(s) – given up by you, never "
                   "sent here")
    if plan.invalid:
        out.append(f"  Invalid         : {len(plan.invalid)} row(s) (skipped) – see INVALID rows above")
    basis = f" ({fee_basis})" if fee_basis else ""
    out.append(f"  Fee buffer      : {fee_buffer:,} sats held back{basis}")
    low = low_buffer_warning_for_plan(fee_buffer, plan)
    if low:
        out.append(f"  WARNING: {low}")
    required = plan.total_to_pay_sats + fee_buffer
    out.append(f"  Needed (incl. buffer): {required:,} sats")
    if not live and live_needed is not None and live_needed > required:
        n = len(plan.lookup_failed)
        out.append(f"  A live run looks up again the {n} row(s) whose lookup failed, "
                   f"so it needs {live_needed:,} sats")
    if balance is not None:
        ok = "OK" if balance >= required else "INSUFFICIENT"
        out.append(f"  Wallet balance  : {balance:,} sats  [{ok}]")
    out.append("")
    return "\n".join(out)
