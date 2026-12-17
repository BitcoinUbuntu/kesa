"""The live HTML report — Kesa's visual surface.

Kesa rewrites this file after every row (same cadence as the results CSV), so a
browser pointed at it shows the batch filling in live. It is a single
self-contained file (inline CSS, no network, no server) — true to Kesa being a
no-server tool — and it doubles as the shareable receipt once the run is done.

While a run is in progress the page updates itself every 2 seconds, in place
(it fetches itself and swaps only what changed, so the view never reloads or
jumps); the final write drops that and shows a "complete" banner. Opened from
disk (file://, where a page can't fetch itself) it reloads instead, and with
scripts off a <noscript> refresh does the same. The app (`kesa serve`) shows the same
report for each run.

Design: a professional Lightning-payments console — sharp (no rounded boxes),
restrained colour, tabular figures, monospace for addresses and tx ids. Nothing
here renders a secret.
"""

from __future__ import annotations

import html
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import __stage__, __version__, timefmt
from .csv_io import ResultRecord, write_file_atomic
from .split import payout_id_of
from .models import (WALLET_SILENT_NOTE, STATUS_FAILED, STATUS_GIVEN_UP, STATUS_MOVED, STATUS_PAID,
                     STATUS_SENDING,
                     STATUS_SKIPPED, STATUS_UNKNOWN, address_domain, is_not_tried)

# status -> (label, css-class)
_BADGE = {
    STATUS_PAID: ("Paid", "paid"),
    STATUS_FAILED: ("Failed", "failed"),
    STATUS_UNKNOWN: ("Unknown", "unknown"),
    STATUS_SENDING: ("Sending", "sending"),
    STATUS_SKIPPED: ("Skipped", "skipped"),
    STATUS_MOVED: ("Moved", "skipped"),
    STATUS_GIVEN_UP: ("Given up", "unknown"),
    "": ("Pending", "pending"),
}


@dataclass
class ReportStats:
    total: int = 0
    paid: int = 0
    failed: int = 0
    unknown: int = 0
    sending: int = 0
    skipped: int = 0          # skipped (never sent here) + moved (another payout's now)
    invalid: int = 0          # skipped alone: never sent, a resume tries them again
    given_up: int = 0         # given up by the user: never sent from this payout
    pending: int = 0
    sent_sats: int = 0
    fee_sats: int = 0
    fee_unreported: int = 0   # paid rows whose wallet reported no fee (NWC's is optional)

    @property
    def done(self) -> int:
        return self.paid + self.failed + self.unknown + self.skipped


def _stats(records: List[ResultRecord]) -> ReportStats:
    s = ReportStats(total=len(records))
    for r in records:
        st = r.status or ""
        if st == STATUS_PAID:
            s.paid += 1
            s.sent_sats += r.row.amount_sats
            try:
                s.fee_sats += int(r.fee_sats)
            except (TypeError, ValueError):
                s.fee_unreported += 1
        elif st == STATUS_FAILED:
            s.failed += 1
        elif st == STATUS_UNKNOWN:
            s.unknown += 1
        elif st == STATUS_SENDING:
            s.sending += 1
        elif st in (STATUS_SKIPPED, STATUS_MOVED, STATUS_GIVEN_UP):   # not sent here, by design
            s.skipped += 1
            s.invalid += st == STATUS_SKIPPED
            s.given_up += st == STATUS_GIVEN_UP
        else:
            s.pending += 1
    return s


def report_path_for(results_path) -> Path:
    """`foo.results.csv` -> `foo.report.html` (else append .report.html)."""
    p = Path(results_path)
    name = p.name
    if name.endswith(".results.csv"):
        name = name[: -len(".results.csv")] + ".report.html"
    else:
        name = p.stem + ".report.html"
    return p.with_name(name)


def _esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


# Outside the f-string that uses it: Python 3.11 allows no backslash inside {...}.
_DASH_HTML = "<span class='dash'>–</span>"


def short_note(error: str) -> str:
    """A results-file note as the report shows it: the latest step only. The
    file keeps the whole trail ("paid per Blink … (was unknown: …)"); a reader
    needs "Paid per Blink …". The runner's long no-answer text reads as "No
    clear answer from the wallet." """
    text = (error or "").strip()
    if text.startswith("Outcome unknown after"):
        # Keep why the run stopped here, when it did.
        return "No clear answer from the wallet." + (
            f" {WALLET_SILENT_NOTE}" if WALLET_SILENT_NOTE in text else "")
    return text.split(" (was ", 1)[0].strip()


def refused_notes(records: List[ResultRecord]) -> List[str]:
    """One plain line per recipient provider whose rows the run didn't try
    because it kept refusing (``models.is_not_tried``): escaped HTML."""
    counts: Dict[str, int] = {}
    for r in records:
        if is_not_tried(r.status or "", r.error):
            d = address_domain(r.row.address)
            counts[d] = counts.get(d, 0) + 1
    return [f"<b>{_esc(d)}</b> kept refusing, so {n} payment{'s' if n != 1 else ''} "
            f"to it {'were' if n != 1 else 'was'} not tried. It’s the recipients’ "
            "provider, not Kesa or your wallet. Nothing was sent; resume later to "
            f"retry {'them' if n != 1 else 'it'}. A longer wait between payments "
            "(Settings) can help."
            for d, n in sorted(counts.items())]


def _addr_html(address: str) -> str:
    """An escaped address that may wrap only after its @ and dots."""
    return _esc(address).replace("@", "@<wbr>").replace(".", ".<wbr>")


def _short_tx(tx: str) -> str:
    tx = (tx or "").strip()
    if len(tx) <= 18:
        return tx
    return f"{tx[:10]}…{tx[-6:]}"


_FONT_FACES = "".join(
    f'@font-face{{font-family:"{fam}";src:url(/static/fonts/{fn}.woff2) format("woff2");'
    f'font-weight:{w};font-style:normal;font-display:swap}}\n'
    for fam, fn, w in (("IBM Plex Sans", "IBMPlexSans-Regular-Latin1", 400),
                       ("IBM Plex Sans", "IBMPlexSans-Medium-Latin1", 500),
                       ("IBM Plex Sans", "IBMPlexSans-SemiBold-Latin1", 600),
                       ("IBM Plex Mono", "IBMPlexMono-Regular-Latin1", 400),
                       ("IBM Plex Mono", "IBMPlexMono-Medium-Latin1", 500)))

# The B1 wordmark, inlined so a saved receipt carries the brand with no files.
try:
    _WORDMARK = (Path(__file__).parent / "static" / "wordmark.svg").read_text(
        encoding="utf-8").split("?>", 1)[-1].strip()
except OSError:  # pragma: no cover - the package ships it
    _WORDMARK = "<b>Kesa</b>"

# One status style for a row, wherever it shows (the report, Review): a
# coloured dot and a word. Paid green, failed red, held amber.
STATUS_CSS = """span.st{display:inline-flex;align-items:center;gap:9px;font-weight:600;font-size:12.5px;white-space:nowrap}
span.st .dot{width:7px;height:7px;border-radius:50%;flex:none}
span.st.paid{color:var(--green)}span.st.paid .dot{background:var(--green)}
span.st.failed{color:var(--red)}span.st.failed .dot{background:var(--red)}
span.st.unknown{color:var(--amber)}span.st.unknown .dot{background:var(--amber)}
span.st.sending{color:var(--slate)}span.st.sending .dot{background:var(--slate);animation:pulse 1.1s infinite}
span.st.skipped{color:var(--mut)}span.st.skipped .dot{background:var(--mut)}
span.st.pending{color:var(--mut)}span.st.pending .dot{background:transparent;border:1.5px solid var(--mut)}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.25}}"""


def status_html(label: str, cls: str, *, label_html: Optional[str] = None) -> str:
    """A row's status: a coloured dot and its word (``_BADGE``'s classes).
    ``label_html``: TRUSTED markup in place of the escaped ``label``, kept
    in one span so the badge's flex gap stays between the dot and the words."""
    inner = _esc(label) if label_html is None else f"<span>{label_html}</span>"
    return f'<span class="st {cls}"><span class="dot"></span>{inner}</span>'


class WaitText(str):
    """A run step's text that counts down by itself on the page (the wait
    between payments, "Waiting 40 s…"). ``until`` is when the wait ends
    (wall clock, seconds since the epoch); the text's first number is the
    seconds left. Anywhere else it is the plain text."""

    until: float

    def __new__(cls, text: str, until: float):
        obj = super().__new__(cls, text)
        obj.until = float(until)
        return obj


_FIRST_NUMBER = re.compile(r"\d+")


def work_html(text: str, now: Optional[float] = None) -> str:
    """``text`` escaped. For a ``WaitText``, its seconds become the seconds
    left now, in a span the page's script counts down (``data-until``: the
    end, in ms since the epoch)."""
    until = getattr(text, "until", None)
    m = _FIRST_NUMBER.search(text) if until is not None else None
    if m is None or not math.isfinite(until):
        return _esc(text)
    left = max(0, math.ceil(until - (time.time() if now is None else now)))
    return (f'{_esc(text[:m.start()])}<span class="k-left" data-until="{int(until * 1000)}">'
            f'{left}</span>{_esc(text[m.end():])}')


_CSS = _FONT_FACES + """
:root{
 --bg:#0D1420;--panel:#121C2E;--panel-2:#18253A;
 --line:#1C2A40;--line-2:#26354E;
 --ink:#EAF0F8;--dim:#93A4BE;--mut:#62738D;
 --green:#35C27A;--red:#EF5A50;--amber:#E0A42B;--slate:#8FA9CF;--brand:#E0A42B;
 --sans:"IBM Plex Sans",-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
 --mono:"IBM Plex Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
*{box-sizing:border-box}
html,body{margin:0}
html{scrollbar-gutter:stable}
body{background:var(--bg);color:var(--ink);-webkit-font-smoothing:antialiased;
 font:14px/1.55 var(--sans)}
.wrap{max-width:900px;margin:0 auto;padding:18px 26px 90px}
.topbar{position:sticky;top:0;z-index:20;background:var(--bg);padding-top:16px}

/* brand + (in the app) the nav */
.brand{display:flex;align-items:center;gap:12px;padding-bottom:18px;border-bottom:1px solid var(--line)}
td.addr .who{font-weight:500;color:var(--ink);font-size:13.5px}
.brand .stage{margin-left:auto;font-family:var(--mono);font-size:10.5px;font-weight:500;
 letter-spacing:.08em;text-transform:uppercase;color:var(--brand);padding:3px 8px;text-decoration:none;
 border:1px solid color-mix(in srgb,var(--brand) 55%,transparent)}
.logo{display:block;line-height:0}
.logo svg{height:20px;width:auto;display:block}
.nav{display:flex;gap:4px;flex-wrap:wrap;border-bottom:1px solid var(--line);margin-bottom:26px;padding:10px 0 0}
.nav a{color:var(--dim);text-decoration:none;font-size:14px;font-weight:500;padding:8px 13px;
 border-bottom:2px solid transparent;margin-bottom:-1px}
.nav a:hover{color:var(--ink)}
.nav a.on{color:var(--ink);border-bottom-color:var(--brand)}
.nav .nb{display:inline-block;min-width:18px;margin-left:6px;padding:0 5px;text-align:center;
 font:600 11px/17px var(--mono);color:#0E1726;background:var(--brand);vertical-align:1px}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}

/* run header */
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:20px;flex-wrap:wrap;
 margin:24px 0}
.nav+.wrap-in .top,.nav~.top{margin-top:0}
.runh{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.runh h1{font-size:20px;font-weight:600;letter-spacing:-.01em;margin:0}
.mode{font-family:var(--mono);font-size:10.5px;font-weight:500;letter-spacing:.08em;padding:3px 8px;
 border:1px solid var(--line-2);color:var(--dim)}
.mode.live{color:var(--amber);border-color:color-mix(in srgb,var(--amber) 60%,transparent)}
.mode.done{color:var(--green);border-color:color-mix(in srgb,var(--green) 55%,transparent)}
.mode.stop,.mode.held{color:var(--amber);border-color:color-mix(in srgb,var(--amber) 60%,transparent)}
.mode.failed{color:var(--red);border-color:color-mix(in srgb,var(--red) 55%,transparent)}
.when{color:var(--dim);font-family:var(--mono);font-size:12.5px;margin-top:8px;font-variant-numeric:tabular-nums}
.acts{margin-top:8px;font-size:13px}
.acts a,.acts button{color:var(--brand);text-decoration:none;font:600 13px var(--sans);
 background:none;border:none;padding:0;cursor:pointer}
.acts a:hover,.acts button:hover{text-decoration:underline}
.acts form{display:inline}
.acts .sep{color:var(--mut);margin:0 8px}
.acts .k-work{margin-right:14px}
.acts .btn{display:inline-block;background:var(--brand);color:#0E1726;border:1px solid var(--brand);
 padding:8px 16px;margin:4px 14px 4px 0;font:600 13px var(--sans);cursor:pointer}
.acts .btn:hover{text-decoration:none;filter:brightness(1.07)}
.acts .btn.ghost{background:transparent;color:var(--ink);border-color:var(--line-2)}
.acts .btn.ghost:hover{border-color:var(--brand);filter:none}
.acts.after{margin-top:22px}
.run-err{border:1px solid color-mix(in srgb,var(--red) 55%,transparent);
 background:color-mix(in srgb,var(--red) 8%,var(--panel));padding:14px 18px;margin:0 0 20px}
.run-err b{color:var(--red)}
.refused{border:1px solid color-mix(in srgb,var(--amber) 55%,transparent);
 background:color-mix(in srgb,var(--amber) 8%,var(--panel));padding:12px 18px;margin:0 0 20px}
.refused b{color:var(--amber)}

/* stats */
.stats{display:flex;flex-wrap:wrap;border:1px solid var(--line);background:var(--panel);margin-bottom:24px}
.stat{flex:1 1 150px;padding:16px 20px;border-right:1px solid var(--line)}
.stat:last-child{border-right:none}
.stat .lbl{color:var(--mut);font-size:10.5px;text-transform:uppercase;letter-spacing:.1em}
.stat .val{display:block;font-size:24px;font-weight:600;margin-top:7px;font-variant-numeric:tabular-nums;letter-spacing:-.015em}
.stat .val .sub{color:var(--mut);font-size:13px;font-weight:400;margin-left:4px;letter-spacing:0}
.stat .fn{display:block;color:var(--mut);font-size:11px;margin-top:4px}
.feenote{color:var(--mut);font-size:12px;line-height:1.5;margin:-14px 0 20px}
.stat.ok .val{color:var(--green)}
.stat.bad .val{color:var(--red)}
.stat.warn .val{color:var(--amber)}

/* table. Fixed layout: the <col> widths alone set the columns, so a row's
   status changing mid-run ("Getting invoice…" -> "Paid") never moves one. */
table{width:100%;border-collapse:separate;border-spacing:0;border:1px solid var(--line);background:var(--panel);
 table-layout:fixed}
/* The progress strip and column heads stay just under the pinned top bar
   (its height is measured below; the fallback fits the app's bar). */
thead{position:sticky;top:var(--topbar-h,108px);z-index:5}
.prog th{background:var(--panel-2);padding:15px 18px 14px;border-bottom:1px solid var(--line)}
/* One colour per outcome, the same everywhere: paid green, failed red, held amber. */
.pbar{height:5px;background:var(--line-2);overflow:hidden;display:flex}
.pbar>i{display:block;height:100%;background:var(--green);transition:width .45s ease}
.pbar>i.failed{background:var(--red)}.pbar>i.held{background:var(--amber)}
.pbar>i.skipped{background:var(--mut)}
.pmeta{display:flex;justify-content:space-between;align-items:center;margin-top:12px;
 color:var(--dim);font-size:12.5px;font-variant-numeric:tabular-nums}
.pmeta b{color:var(--ink);font-weight:600}
.pmeta .sep{color:var(--mut);margin:0 10px}
.pmeta .pct{color:var(--dim);font-size:12.5px;white-space:nowrap}
.pmeta .pct b{color:var(--ink)}
.pmeta .k-failed b{color:var(--red)}.pmeta .k-held b{color:var(--amber)}
.k-work{color:var(--amber)}
.k-left{font-variant-numeric:tabular-nums}
.cols th{background:var(--panel);color:var(--mut);font-size:11px;
 font-weight:500;text-align:left;padding:10px 18px;border-bottom:1px solid var(--line)}
.cols th.r{text-align:right}
tbody td{padding:12px 18px;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums;vertical-align:middle}
tbody tr:last-child td{border-bottom:none}
tbody tr:hover td{background:rgba(255,255,255,.018)}
td.r{text-align:right}
.num{width:56px;color:var(--mut);font-family:var(--mono);font-size:12px}
th.num,td.num{padding-right:6px}
/* Fits every status and run step on one line; only "Held – check your
   wallet" (a held row without the app's links) wraps. Keep the runner's
   step texts short. */
.st-col{width:156px}
th.st-col,td.st-col{padding-right:8px}
td.st-col span.st{white-space:normal;align-items:flex-start}
td.st-col span.st .dot{margin-top:6px}
td.addr{overflow-wrap:anywhere}
.amt{width:104px;font-weight:600}
.fee{width:78px;color:var(--dim)}
.tx{width:160px;font-family:var(--mono);font-size:12px;color:var(--mut);white-space:nowrap}
.addr .a{font-family:var(--mono);font-size:12.5px;color:var(--ink);max-width:380px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* Chrome breaks at <wbr> even in nowrap: on a wide window keep the address on
   one line (the narrow layout turns the breaks back on). */
.addr .a wbr{display:none}
.addr .note{margin-top:3px;font-size:12.5px;line-height:1.45;overflow-wrap:anywhere}
.memo{color:var(--dim)}
.err{color:var(--red)}
.dash{color:var(--mut)}

/* status: STATUS_CSS */
""" + STATUS_CSS + """

/* foot */
.foot{display:flex;align-items:center;gap:10px;margin-top:20px;color:var(--mut);font-size:12.5px}
.foot .d{width:8px;height:8px;border-radius:50%;flex:none}
.foot .d.live{background:var(--amber);animation:pulse 1.1s infinite}
.foot .d.done{background:var(--green)}
.foot .d.stop{background:var(--amber)}
.act{display:block;margin-top:4px;color:var(--dim);font-size:12.5px}
.act a{color:var(--brand);text-decoration:none;font-weight:600;white-space:nowrap}
.act .ans{display:block;margin-top:2px}
.act a:hover{text-decoration:underline}
.act .sep{color:var(--mut);margin:0 6px}
.act details{display:inline;margin-left:12px}
.act details summary{display:inline;cursor:pointer;color:var(--dim);font-weight:500}
.act details summary:hover{color:var(--ink)}
.act details[open] summary{margin-right:8px}

/* Narrow windows: tighter padding and stat tiles. */
@media(max-width:600px){
 .wrap{padding:22px 16px 60px}
 .nav a{padding:8px 9px}
 .stat{flex:1 1 110px;padding:12px 14px}
 .stat .lbl{display:block;line-height:1.4;min-height:2.8em}
 .stat .val{font-size:20px}
}
/* Narrower windows: each row stacks (number, status, amount on top; the
   address on its own line, wrapping only after its @ or a dot), never wider
   than the window - from 860px, before the fixed columns squeeze the address. */
@media(max-width:860px){
 table,thead,tbody,thead tr{display:block}
 colgroup{display:none}
 .prog th{display:block}
 .pmeta{flex-wrap:wrap;gap:6px 12px}
 .cols{display:none}
 tbody tr{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 12px;padding:12px 14px;
  border-bottom:1px solid var(--line)}
 tbody tr:last-child{border-bottom:none}
 tbody td,td.num,td.st-col{display:block;padding:0;border:none;width:auto}
 td.num,td.st-col,td.amt,td.fee,td.tx{width:auto}
 td.fee:empty,td.tx:has(>.dash:only-child){display:none}
 td.amt{margin-left:auto}
 td.addr{order:2;flex-basis:100%}
 .addr .a{white-space:normal;max-width:none;overflow:visible;overflow-wrap:break-word}
 .addr .a wbr{display:inline}
 td.fee{order:3}
 td.fee:not(:empty)::before{content:"Fee ";color:var(--mut)}
 td.tx{order:4}
}
"""


def _stat(label: str, value_html: str, cls: str = "", note: str = "") -> str:
    fn = f'<span class="fn">{note}</span>' if note else ""
    return (f'<div class="stat {cls}"><span class="lbl">{label}</span>'
            f'<span class="val">{value_html}</span>{fn}</div>')


# A wallet can leave the fee out (NIP-47 makes it optional) or report it wrong
# (Primal: sats in a millisat field). The report shows what it was told, never a
# 0 it wasn't.
FEE_HINT = "The fee your wallet reported. Check your wallet for the exact fee."
NO_FEE_HINT = "Your wallet didn't report a fee."
# Shown under the stats (and in `kesa pay`'s summary) when an NWC wallet paid a
# row: Kesa can't tell a wrongly reported fee from a real one, so it says where
# the true record is. Blink's fees come back reliably: no note there.
FEE_NOTE = ("Fees as your wallet reported them. Some wallets leave them out or "
            "report them wrong. For your records, use your wallet's own history.")


def nwc_paid(records: List[ResultRecord]) -> bool:
    """True when an NWC wallet paid any row (its ``wallet`` column says so)."""
    return any(r.status == STATUS_PAID and (r.wallet or "").startswith("nwc:")
               for r in records)


def fees_words(total: int, unreported: int, paid: int) -> Tuple[str, str]:
    """(value, note) for a fees total: '–' when no paid row reported one."""
    note = f"{unreported} not reported" if unreported else ""
    if unreported and unreported >= paid:
        return "–", note
    return f"{total:,}", note


def last_settled(records: List[ResultRecord]) -> Optional[datetime]:
    """The latest ``settled_at`` among the rows, as an aware UTC datetime.

    Odd or out-of-range values (a hand-edited file) are skipped, never raised:
    this runs inside the runner's report write.
    """
    best = None
    for r in records:
        try:
            dt = datetime.fromisoformat((r.settled_at or "").strip())
            dt = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
        except (ValueError, OverflowError, OSError):
            continue
        if best is None or dt > best:
            best = dt
    return best


def render_report(records: List[ResultRecord], *, input_name: str, live: bool,
                  running: bool,
                  fee_buffer: int = 0, auto_refresh: Optional[bool] = None,
                  row_actions: Optional[Dict[int, str]] = None,
                  app_nav: str = "", app_actions: str = "",
                  app_banner: str = "", app_after: str = "",
                  working: Optional[Tuple[Optional[int], str]] = None,
                  starting: bool = False,
                  stopped_unsent: Optional[int] = None) -> str:
    """Render the report. ``starting``: a live run that has not sent anything
    yet (reading the balance, checking held rows with the wallet) - badged STARTING, not LIVE. ``working`` (shown only while running) is what the run
    is doing now: (0-based row index or None, short text), e.g. (2, "Checking
    with Blink…") - that row shows it in place of its old status, which a resume
    would otherwise show until the step ends. ``row_actions`` maps a 1-based row number to TRUSTED
    extra HTML for that row (the app's held-row links); the saved receipt never
    passes it. ``app_nav`` / ``app_actions`` / ``app_banner`` / ``app_after``
    are TRUSTED app markup (nav bar; download / resume links; an error banner;
    "Pay these people again" under the table) shown only when the app serves
    the page - the saved receipt is standalone and has none.
    ``stopped_unsent``: the run was stopped (Stop / Ctrl-C) with this many rows
    it would have sent left unsent (failed ones from before included). None:
    read from the rows (pending ones mean it stopped part way)."""
    if auto_refresh is None:
        auto_refresh = running
    s = _stats(records)
    # HELD = never resent until the user checks their wallet: every ``unknown``
    # row, plus a ``sending`` row once no run is in flight (while one is, that
    # row really is being sent).
    held = s.unknown + (0 if running else s.sending)
    # Not running yet rows never attempted: the run was interrupted, not complete.
    unsent = s.pending if stopped_unsent is None else stopped_unsent
    stopped = live and not running and not auto_refresh and unsent > 0
    finished_held = live and not running and not auto_refresh and not stopped and held > 0
    # Failed rows need a resume to retry them, so a run with any is not "complete";
    # nor is one whose rows were skipped (never sent - e.g. an address that didn't
    # resolve), whatever else it paid.
    finished_failed = (live and not running and not auto_refresh and not stopped
                       and not finished_held and s.failed > 0)
    finished_skipped = (live and not running and not auto_refresh and not stopped
                        and not finished_held and not finished_failed and s.invalid > 0)
    done = s.done + (0 if running else s.sending)
    # Live: the script below updates the page in place; without scripts the
    # <noscript> refresh reloads it as before.
    refresh = ('<noscript><meta http-equiv="refresh" content="2"></noscript>'
               if auto_refresh else "")
    poll = " data-poll" if auto_refresh else ""
    if not live:
        mode = '<span class="mode">DRY&nbsp;RUN</span>'
    elif running and starting:
        mode = '<span class="mode live">STARTING</span>'
    elif running:
        mode = '<span class="mode live">LIVE</span>'
    elif stopped:
        mode = f'<span class="mode stop">STOPPED &middot; {unsent} NOT SENT</span>'
    elif finished_held:
        # Held amber, failed red - both said when both happened.
        mode = f'<span class="mode held">FINISHED &middot; {held} HELD</span>'
        if s.failed:
            mode += f'<span class="mode failed">{s.failed} FAILED</span>'
    elif finished_failed:
        mode = f'<span class="mode failed">FINISHED &middot; {s.failed} FAILED</span>'
    elif finished_skipped:
        mode = f'<span class="mode stop">FINISHED &middot; {s.invalid} SKIPPED</span>'
    elif live and not running and not auto_refresh and s.given_up:
        # Settled, but not everyone was paid: never "COMPLETE".
        mode = f'<span class="mode stop">FINISHED &middot; {s.given_up} GIVEN UP</span>'
    else:
        mode = '<span class="mode done">COMPLETE</span>'
    now = timefmt.stamp(datetime.now(timezone.utc))
    # A payout the builder stamped is named by its payout id, and a finished run
    # is dated by when it was paid, so the saved report reads as a payroll record.
    pid = payout_id_of([r.row.row_id for r in records])
    run_label = f"Payout {pid}" if pid else input_name
    settled = last_settled(records) if (live and not running) else None
    if settled is not None:
        all_paid = all(r.status == STATUS_PAID for r in records)
        when = (f"{'Paid' if all_paid else 'Last paid'} "
                f"{timefmt.stamp(settled)}")
    else:
        when = now

    fee_val, fee_note = fees_words(s.fee_sats, s.fee_unreported, s.paid)
    stats_html = "".join([
        _stat("Paid", f'{s.paid}<span class="sub">/ {s.total}</span>',
              "ok" if s.paid else ""),
        _stat("Sent", f'{s.sent_sats:,}<span class="sub">sats</span>'),
        _stat("Fees reported", (f'{fee_val}<span class="sub">sats</span>' if fee_val != "–"
                       else '<span class="dash">–</span>'), note=fee_note),
        _stat("Failed", f'{s.failed}', "bad" if s.failed else ""),
        _stat("Held", f'{held}', "warn" if held else ""),
    ])
    fee_note_html = (f'<p class="feenote">{FEE_NOTE}</p>' if live and nwc_paid(records)
                     else "")

    logo = (f'<a class="logo" href="/">{_WORDMARK}</a>' if app_nav
            else f'<span class="logo">{_WORDMARK}</span>')
    # Release stage + version: a link in the app, plain on the saved receipt
    # (which also records which version made it).
    tag = f"{__stage__.capitalize()} &middot; v{__version__}"
    stage = (f'<a class="stage" href="/docs/status">{tag}</a>' if app_nav
             else f'<span class="stage">{tag}</span>')
    acts = f'<div class="acts">{app_actions}</div>' if app_actions else ""
    after = f'<div class="acts after">{app_after}</div>' if app_after else ""
    sep = '<span class="sep">/</span>'
    meta_parts = [f'<b>{s.paid}</b> paid']
    if s.failed:
        meta_parts.append(f'<span class="k-failed"><b>{s.failed}</b> failed</span>')
    if held:
        meta_parts.append(f'<span class="k-held"><b>{held}</b> held</span>')
    if s.given_up:
        meta_parts.append(f'<b>{s.given_up}</b> given up')
    if fee_val == "–":
        meta_parts.append('fees not reported')
    else:
        meta_parts.append(f'<b>{fee_val}</b> sats fees reported'
                          + (f' ({fee_note})' if fee_note else ''))
    pmeta_left = sep.join(meta_parts)
    # The bar shows each outcome in its own colour (never "100%" green over
    # failed or held rows); the count says how many rows were processed.
    pbar = "".join(
        f'<i class="{cls}" style="width:{100 * n / s.total:.3f}%"></i>'
        for cls, n in (("paid", s.paid), ("failed", s.failed), ("held", held),
                       ("skipped", s.skipped))
        if n and s.total)
    processed = f'<b>{done}</b> of {s.total} processed'
    work_idx, work_text = (working if (running and working and working[1])
                           else (None, ""))
    wall = time.time()
    if work_text:
        where = f"Row {work_idx + 1}: " if work_idx is not None else ""
        processed += (f' &middot; <span class="k-work">{_esc(where)}'
                      f'{work_html(work_text, wall)}</span>')

    body_rows = []
    for i, r in enumerate(records, 1):
        label, cls = _BADGE.get(r.status or "", _BADGE[""])
        label_html = None
        if work_text and work_idx == i - 1:
            label, cls = work_text, "sending"
            if isinstance(work_text, WaitText):      # other steps: plain text
                label_html = work_html(work_text, wall)
        elif r.status == STATUS_UNKNOWN or (r.status == STATUS_SENDING and not running):
            # Beside the app's wallet-check links, plain "Held" is enough.
            has_act = bool(row_actions and i in row_actions)
            label = "Held" if has_act else "Held – check your wallet"
            cls = "unknown"
        who = f'<div class="who">{_esc(r.row.name)}</div>' if r.row.name else ""
        tx = _short_tx(r.tx_id)
        fee = ''
        if r.status == STATUS_PAID:
            if not str(r.fee_sats or "").strip():
                fee = f'<span class="dash" title="{NO_FEE_HINT}">–</span>'
            elif r.fee_sats == "0":
                fee = '<span class="dash">0</span>'
            else:
                fee = _esc(r.fee_sats)
        if r.error and r.status in (STATUS_MOVED, STATUS_GIVEN_UP):
            note = f'<span class="memo">{_esc(short_note(r.error))}</span>'
        elif r.error and r.status in (STATUS_FAILED, STATUS_UNKNOWN, STATUS_SKIPPED):
            note = f'<span class="err">{_esc(short_note(r.error))}</span>'
        elif r.error and r.status == STATUS_PAID:   # e.g. marked paid by hand
            note = f'<span class="memo">{_esc(short_note(r.error))}</span>'
        else:
            note = f'<span class="memo">{_esc(r.row.memo)}</span>'
        if row_actions and i in row_actions:
            note += row_actions[i]
        # The memo / error sits on its own line under the address, full width,
        # instead of a squeezed last column.
        has_note = bool((r.error or "").strip() or (r.row.memo or "").strip()
                        or (row_actions and i in row_actions))
        note_html = f'<div class="note">{note}</div>' if has_note else ""
        body_rows.append(
            f'<tr><td class="num">{i}</td>'
            f'<td class="st-col">{status_html(label, cls, label_html=label_html)}</td>'
            f'<td class="r amt">{r.row.amount_sats:,}</td>'
            f'<td class="addr">{who}<div class="a" title="{_esc(r.row.address)}">{_addr_html(r.row.address)}</div>'
            f'{note_html}</td>'
            f'<td class="r fee">{fee}</td>'
            f'<td class="tx">{_esc(tx) or _DASH_HTML}</td></tr>')

    refused_html = "".join(f'<div class="refused">{line}</div>'
                           for line in refused_notes(records))

    if running and starting:
        foot = '<div class="foot"><span class="d live"></span>Starting – nothing sent yet</div>'
    elif running:
        foot = '<div class="foot"><span class="d live"></span>Live – updating every 2 seconds</div>'
    elif auto_refresh:
        foot = '<div class="foot"><span class="d live"></span>Ready – waiting for the run to start</div>'
    elif stopped or finished_held:
        word = "stopped" if stopped else "finished"
        tail = f" &middot; {held} held – check your wallet" if held else ""
        tail += f" &middot; {unsent} not sent" if stopped else ""
        if s.failed and not stopped:
            # Stopped: failed rows not reached are already in "not sent" (the
            # Failed tile still counts every failed row).
            tail += f" &middot; {s.failed} failed"
        foot = f'<div class="foot"><span class="d stop"></span>Run {word}{tail}</div>'
    elif finished_failed:
        foot = (f'<div class="foot"><span class="d stop"></span>Run finished &middot; '
                f'{s.failed} failed – resume to retry</div>')
    elif finished_skipped:
        foot = (f'<div class="foot"><span class="d stop"></span>Run finished &middot; '
                f'{s.invalid} skipped – fix or resume to retry</div>')
    elif live and not running and not auto_refresh and s.given_up:
        foot = (f'<div class="foot"><span class="d stop"></span>Run finished &middot; '
                f'{s.given_up} given up</div>')
    else:
        foot = '<div class="foot"><span class="d done"></span>Run complete</div>'

    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">{refresh}
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kesa – {_esc(run_label)}</title><style>{_CSS}</style></head><body{poll}><div class="wrap">
<div class="topbar"><div class="brand">{logo}{stage}</div>
{app_nav}</div>
<main id="rep">
<header class="top">
<div><div class="runh"><h1>{_esc(run_label)}</h1>{mode}</div>
<div class="when">{_esc(when)}</div>
{acts}</div>
</header>
{app_banner}
<section class="stats">{stats_html}</section>
{fee_note_html}
{refused_html}
<table><colgroup><col class="num"><col class="st-col"><col class="amt"><col>
<col class="fee"><col class="tx"></colgroup><thead>
<tr class="prog"><th colspan="6">
<div class="pbar">{pbar}</div>
<div class="pmeta"><span>{pmeta_left}</span><span class="pct">{processed}</span></div>
</th></tr>
<tr class="cols"><th class="num">#</th><th class="st-col">Status</th><th class="r amt">Amount</th>
<th>Address</th><th class="r fee" title="{FEE_HINT}">Fee</th><th class="tx">Tx</th></tr>
</thead>
<tbody>{''.join(body_rows)}</tbody></table>
{foot}{after}
</main>
</div>
<script>
(function(){{
  /* A reload (the file:// fallback) keeps the scroll position. */
  try{{if('scrollRestoration' in history) history.scrollRestoration='manual';}}catch(e){{}}
  try{{var y=+(sessionStorage.getItem('kesaY')||0);if(y)window.scrollTo(0,y);}}catch(e){{}}
  addEventListener('scroll',function(){{try{{sessionStorage.setItem('kesaY',window.scrollY);}}catch(e){{}}}},{{passive:true}});
  /* Live: fetch this page every 2 s and swap in only the parts that changed
     (a row, the stats, the bar), so the view never reloads, flickers or
     jumps. The page is this report's own (escaped) render; the parser runs
     no script. Once it is no longer live, it stops. */
  var b=document.body;
  /* The wait between payments counts down by itself, from its end time
     (data-until, ms). Each tick looks the spans up afresh: the live update
     above, or anything else that swaps the page's markup in, may have
     replaced them; a swap is caught at once, so it never shows an older
     number. The next tick is timed for when the number changes, so every
     second lasts a second. With no countdown showing (the wait is over, the
     run stopped, a saved receipt) it only looks again once a second; a
     swap, or the page being shown again, wakes it at once. */
  var count=function(){{
    var s=document.querySelectorAll('.k-left[data-until]'),i,n,r,t,w=1000;
    for(i=0;i<s.length;i++){{
      n=+s[i].getAttribute('data-until');
      if(!isFinite(n))continue;
      r=n-Date.now();
      t=Math.max(0,Math.ceil(r/1000));
      if(s[i].textContent!==String(t))s[i].textContent=String(t);
      if(t>0)w=Math.min(w,r-(t-1)*1000+10);
    }}
    return Math.max(20,w);
  }};
  var timer=0;
  var counting=function(){{clearTimeout(timer);timer=setTimeout(counting,count());}};
  counting();
  if(window.MutationObserver){{
    new MutationObserver(counting).observe(b,{{childList:true,subtree:true,characterData:true}});
  }}else{{
    setInterval(count,250);
  }}
  document.addEventListener('visibilitychange',counting);
  if(b.hasAttribute('data-poll')){{
    if(!/^https?:$/.test(location.protocol)){{
      setTimeout(function(){{location.reload();}},2000);
    }}else if(window.fetch&&window.DOMParser){{
      /* Lists (rows, sections) may grow or shrink; anything else whose
         shape or attributes changed is replaced whole. Text changes in
         place, so an unchanged button (Stop) is never swapped from under
         a click or the keyboard focus. */
      var lists=/^(MAIN|TBODY)$/;
      var put=function(o,n){{o.parentNode.replaceChild(document.importNode(n,true),o);}};
      var sameAttrs=function(o,n){{
        var a=o.attributes,i;if(a.length!==n.attributes.length)return false;
        for(i=0;i<a.length;i++){{if(n.getAttribute(a[i].name)!==a[i].value)return false;}}
        return true;
      }};
      var patch=function(o,n){{
        if(o.isEqualNode(n))return;
        if(o.nodeType!==n.nodeType||o.nodeName!==n.nodeName){{put(o,n);return;}}
        if(o.nodeType!==1){{o.nodeValue=n.nodeValue;return;}}
        if(!sameAttrs(o,n)){{put(o,n);return;}}
        var oc=o.childNodes,nc=n.childNodes,i;
        if(oc.length!==nc.length&&!lists.test(o.nodeName)){{put(o,n);return;}}
        for(i=0;i<nc.length;i++){{
          if(i<oc.length)patch(oc[i],nc[i]);else o.appendChild(document.importNode(nc[i],true));
        }}
        while(oc.length>nc.length)o.removeChild(o.lastChild);
      }};
      var fails=0;
      var tick=function(){{
        var ac=window.AbortController?new AbortController():null;
        var stop=ac?setTimeout(function(){{ac.abort();}},10000):0;
        fetch(location.href,{{cache:'no-store',credentials:'same-origin',
                             signal:ac?ac.signal:undefined}}).then(function(r){{
          clearTimeout(stop);
          if(!r.ok)throw r;return r.text();
        }}).then(function(t){{
          fails=0;
          var d=new DOMParser().parseFromString(t,'text/html'),m=d.getElementById('rep'),
              om=document.getElementById('rep');
          if(!m||!om){{
            /* Another page now (e.g. a refused start back on Review): go
               there - unless it is a brief "updating" page. */
            if(!d.querySelector('meta[http-equiv=refresh]')){{location.reload();return;}}
            setTimeout(tick,2000);return;
          }}
          patch(om,m);
          var on=document.querySelector('.topbar .nav'),nn=d.querySelector('.topbar .nav');
          if(on&&nn){{patch(on,nn);bar();}}
          if(d.title&&d.title!==document.title)document.title=d.title;
          if(d.body.hasAttribute('data-poll'))setTimeout(tick,2000);
          else b.removeAttribute('data-poll');
        }}).catch(function(e){{
          clearTimeout(stop);
          /* Kesa stopped (or no answer 3 times running): reload, so the
             browser says so, rather than a frozen page that looks live. */
          if((e&&e.status)||++fails>=3){{location.reload();return;}}
          setTimeout(tick,2000);
        }});
      }};
      setTimeout(tick,2000);
    }}else{{
      setTimeout(function(){{location.reload();}},2000);
    }}
  }}
  /* Pin the progress strip right under the top bar, however tall it is -
     rounded down, so it tucks under the bar and no page shows between them. */
  function bar(){{var t=document.querySelector('.topbar');
    if(t)document.documentElement.style.setProperty('--topbar-h',
      Math.floor(t.getBoundingClientRect().height)+'px');}}
  bar();addEventListener('resize',bar);
}})();
</script>
</body></html>"""


_REPORT_REPLACE_TRIES = 5     # about half a second in all


def write_report(path, records: List[ResultRecord], *, input_name: str, live: bool,
                 running: bool,
                 fee_buffer: int = 0, auto_refresh: Optional[bool] = None,
                 working: Optional[Tuple[Optional[int], str]] = None,
                 stopped_unsent: Optional[int] = None,
                 tries: Optional[int] = None) -> None:
    html_text = render_report(records, input_name=input_name, live=live,
                              running=running, fee_buffer=fee_buffer,
                              auto_refresh=auto_refresh, working=working,
                              stopped_unsent=stopped_unsent)
    # "replace": odd text (a lone surrogate) never stops a run at the report.
    # Atomic, so a page opened mid-write never shows half a report. A reader
    # holding the file is waited out only briefly: the report is display only
    # (the results file is the record), and a run never waits long on it.
    write_file_atomic(path, html_text.encode("utf-8", "replace"),
                      tries=tries or _REPORT_REPLACE_TRIES)
