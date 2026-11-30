"""The fee buffer: sats a run keeps back on top of the total for routing fees.

Lightning routing fees are a fixed part per payment (the base fee; about 10 sats
per external payment, 0 between Blink users) plus a percentage that matters on
big payments. So the buffer is a hybrid: ``per_payment`` sats for every payment
this run will send, plus ``percent`` of the total it sends. The runner's balance
precheck then requires ``total + buffer`` and fails closed below it.

One helper (``fee_buffer_for``) does the maths for the CLI and the GUI alike:
integer arithmetic only (the percent is an exact fraction, never a float),
rounded UP, never negative.

A flat buffer is still possible as an explicit override (``kesa pay
--fee-buffer N`` / ``KESA_FEE_BUFFER``), and a config file that only has the old
``fee_buffer`` key keeps it as a flat buffer, exactly as before, until the new
keys are saved (see ``policy_from_config``).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Mapping, Optional

DEFAULT_FEE_PER_PAYMENT = 10
DEFAULT_FEE_PERCENT = Decimal("1")
# A percent may have up to this many decimal places (0.0001% is far below a sat
# on any real batch). The cap keeps a TOML float round-trip exact and the
# fraction maths small.
MAX_PERCENT_DECIMALS = 4

# The minimum safe buffer: a conservative floor for this run's routing fees,
# used only to WARN when the buffer in use is below it (never to block; the
# runner's precheck is unchanged). Every payment counts, blink.sv included: a
# blink.sv address can be self-custodial and routed, and that can't be told
# before sending. 10 sats is about the base fee seen per external payment in
# the bulk test; 0.5% covers the part that grows with the amount.
SAFE_FEE_PER_PAYMENT = 10
SAFE_FEE_PERCENT = Decimal("0.5")

# Config-file / prefs keys.
KEY_PER_PAYMENT = "fee_per_payment"
KEY_PERCENT = "fee_percent"
KEY_FLAT = "fee_buffer"  # the old flat buffer; now an explicit override


def _whole_sats(value, name: str) -> int:
    """A whole number of sats >= 0 (bools and fractional values refused)."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a whole number of sats")
    if isinstance(value, int):
        n = value
    elif isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{name} must be a whole number of sats")
        n = int(value)
    else:
        try:
            n = int(str(value).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be a whole number of sats") from exc
    if n < 0:
        raise ValueError(f"{name} cannot be negative")
    return n


def parse_per_payment(value) -> int:
    """Validate a per-payment buffer: whole sats >= 0."""
    return _whole_sats(value, "Fee buffer per payment")


def parse_flat(value) -> int:
    """Validate a flat buffer: whole sats >= 0."""
    return _whole_sats(value, "Fee buffer")


def parse_percent(value) -> Decimal:
    """Validate a percent: a finite number from 0 to 100, up to
    MAX_PERCENT_DECIMALS decimal places.

    Floats go through ``str`` first so 0.1 means exactly one tenth.
    """
    if isinstance(value, bool):
        raise ValueError("Fee buffer % must be a number from 0 to 100")
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Fee buffer % must be a number from 0 to 100") from exc
    if not d.is_finite() or d < 0 or d > 100:
        raise ValueError("Fee buffer % must be a number from 0 to 100")
    if d != d.quantize(Decimal(1).scaleb(-MAX_PERCENT_DECIMALS)):
        raise ValueError(f"Fee buffer % can have at most {MAX_PERCENT_DECIMALS} decimal places")
    return d


def fee_buffer_for(n_payments: int, total_sats: int,
                   per_payment: int = DEFAULT_FEE_PER_PAYMENT,
                   percent=DEFAULT_FEE_PERCENT) -> int:
    """``per_payment`` sats per payment + ``percent``% of ``total_sats``, rounded up.

    ``n_payments`` and ``total_sats`` must cover only the rows this run will
    actually send (not paid, held or invalid ones). Integer maths: the percent
    becomes an exact fraction, so there is no float rounding. Raises ValueError
    on a negative count/total or an out-of-range setting; never returns < 0.
    """
    if isinstance(n_payments, bool) or not isinstance(n_payments, int) or n_payments < 0:
        raise ValueError("n_payments must be a whole number >= 0")
    if isinstance(total_sats, bool) or not isinstance(total_sats, int) or total_sats < 0:
        raise ValueError("total_sats must be a whole number >= 0")
    per = parse_per_payment(per_payment)
    pct = Fraction(parse_percent(percent))
    num = total_sats * pct.numerator
    den = 100 * pct.denominator
    pct_part = -(-num // den)  # ceiling division, integers only
    return n_payments * per + pct_part


def min_safe_buffer(n_payments: int, total_sats: int) -> int:
    """The conservative fee estimate for the rows this run will send."""
    return fee_buffer_for(n_payments, total_sats, SAFE_FEE_PER_PAYMENT, SAFE_FEE_PERCENT)


def low_buffer_warning(fee_buffer: int, n_payments: int, total_sats: int) -> Optional[str]:
    """One line when ``fee_buffer`` is below the minimum safe buffer, else None."""
    safe = min_safe_buffer(n_payments, total_sats)
    if fee_buffer >= safe:
        return None
    return (f"Fee buffer {fee_buffer:,} sats looks low for this run "
            f"– about {safe:,} sats is safer.")


def low_buffer_warning_for_plan(fee_buffer: int, plan) -> Optional[str]:
    return low_buffer_warning(fee_buffer, len(plan.to_pay), plan.total_to_pay_sats)


def format_percent(percent) -> str:
    """1 -> '1', 0.50 -> '0.5', 12.25 -> '12.25' (no exponent, no trailing zeros)."""
    return format(parse_percent(percent).normalize(), "f")


@dataclass(frozen=True)
class FeeBuffer:
    """How a run's fee buffer is worked out: the hybrid, or a flat override."""

    per_payment: int = DEFAULT_FEE_PER_PAYMENT
    percent: Decimal = DEFAULT_FEE_PERCENT
    flat: Optional[int] = None

    def compute(self, n_payments: int, total_sats: int) -> int:
        if self.flat is not None:
            return parse_flat(self.flat)
        return fee_buffer_for(n_payments, total_sats, self.per_payment, self.percent)

    def for_plan(self, plan) -> int:
        """The buffer for the rows ``plan`` will actually send this run."""
        return self.compute(len(plan.to_pay), plan.total_to_pay_sats)

    def basis(self) -> str:
        """How the figure was reached, e.g. '10/payment + 1%' or 'flat'."""
        if self.flat is not None:
            return "flat"
        return f"{self.per_payment:,}/payment + {format_percent(self.percent)}%"


def policy_from_config(values: Mapping[str, object]) -> FeeBuffer:
    """The fee buffer a config file (flat key/value mapping) asks for.

    - ``fee_per_payment`` / ``fee_percent`` set the hybrid (defaults 10 and 1).
    - Migration: a file with the old ``fee_buffer`` key and NEITHER new key is
      read as a flat buffer, exactly as before, so an existing config keeps
      working. Once either new key is present the old key is ignored (saving
      Settings writes the new keys and drops the old one).
    Raises ValueError on a malformed value.
    """
    has_new = KEY_PER_PAYMENT in values or KEY_PERCENT in values
    if not has_new and values.get(KEY_FLAT) not in (None, ""):
        return FeeBuffer(flat=parse_flat(values[KEY_FLAT]))
    per = values.get(KEY_PER_PAYMENT)
    pct = values.get(KEY_PERCENT)
    return FeeBuffer(
        per_payment=(DEFAULT_FEE_PER_PAYMENT if per in (None, "")
                     else parse_per_payment(per)),
        percent=(DEFAULT_FEE_PERCENT if pct in (None, "") else parse_percent(pct)),
    )


def resolve_fee_buffer(fee_buffer, plan) -> int:
    """The int buffer for ``plan``: a FeeBuffer is computed from the plan, an int
    is used as given. Anything else, or a negative int, raises ValueError."""
    if isinstance(fee_buffer, FeeBuffer):
        return fee_buffer.for_plan(plan)
    if isinstance(fee_buffer, int):
        return parse_flat(fee_buffer)  # refuses bools and negatives
    raise ValueError("fee buffer must be a whole number of sats")
