"""`kesa serve` – the LOCAL Kesa app, in the browser.

A small, loopback-only (127.0.0.1) stdlib ``http.server`` app that gives a
non-technical user a friendly front end without ever touching the terminal.
It covers:

  * an app shell with navigation between pages;
  * a first-run setup wizard – connect a wallet, test the connection, encrypt
    the API key under a password;
  * a preferences page – fee buffer, default backend, memo template, display;
  * in-app documentation;
  * BUILD a payout two ways: import a payout CSV, or use the split builder over
    a roster (payroll / even split / weighted split), with the duplicate-address
    warning shown inline and a download of the generated payout CSV;
  * PREVIEW a payout as a dry-run plan: per-row rows, per-address totals, grand
    total, fee buffer and invalid flags – with an OPTIONAL read-only address
    resolution (LUD-16 + min/max) and an OPTIONAL read-only balance check.

Routes
------
  GET  /                  home / dashboard (connection status + quick actions)
  GET  /settings          wallet connection + payout defaults
  POST /settings          save payout defaults (form post, no secrets)
  GET  /docs[/<topic>]    in-app documentation
  GET  /runs              every run in runs/, newest first (read-only)
  GET  /report            the live HTML report for the results CSV (reuses report.py)
  GET  /results.csv       download the current/last run's annotated results CSV
  POST /review            review-and-confirm screen for a payout (no send)
  POST /send              THE live send: confirm + password -> runner.run(confirm=True)
  GET  /resolve/<run>/<n> confirm page for one HELD row (read-only)
  POST /resolve           mark one HELD row paid / not sent after a wallet check
                          (confirm tick; password for "not sent"); never sends
  GET  /check/<run>/<n>   "Check with Blink" password page for one HELD row
  POST /check             ask Blink by the row's payment hash (read-only) and
                          record a definite answer; never sends
  GET  /build             build a payout: the split builder form (rows typed
                          earlier come back; ?draft=<id> continues the draft)
  POST /draft/discard     delete the current draft
  POST /build             run the split builder -> generated payout + dup warning
  POST /build/download    download a generated payout CSV (attachment)
  POST /upload            parse + validate an imported CSV, show it on Review
  POST /api/test-connection    read-only balance() check of entered credentials (JSON)
  POST /api/setup              encrypt the key + save non-secret config (JSON)
  POST /api/change-password    re-encrypt the saved key under a new password (JSON;
                               needs the current one; never while a run sends)
  POST /api/remove-wallet      delete the saved key file (JSON; needs its password;
                               never while a run sends)
  POST /api/draft              save the builder's rows as the draft while typing (JSON;
                               never replaces another saved draft without asking)

  * SEND a payout: the deliberate review-and-confirm screen, the password
    unlock, and the live run. This is the ONE path that can move money.

What stays true (the non-negotiables; docs/security.md)
-------------------------------------------------------
Sending is delegated to the audited core, never reimplemented here. ``POST /send``
is the ONLY route that can move money, and it hands a validated plan to
``runner.run(..., confirm=True)`` - which owns every safety guard (balance
precheck fails closed, mark-before-send, idempotent/resumable results CSV, and an
unknown outcome held and NEVER auto-resent). That route is guarded by the same
session token + Host/Origin checks as every other POST, PLUS an explicit confirm
flag and the encrypted-key password unlock: a wrong password fails closed and no
backend is even built. Every other would-be send path (/pay, /confirm, /run, ...)
is 404. The other wallet network calls are READ-ONLY: ``balance()`` (setup "test
connection" and the preview balance check) and the opt-in LUD-16 resolve.

Secrets are never displayed or logged. The API key is posted over loopback only,
encrypted at rest with ``keystore.py``, and NEVER written to ``kesa.toml``. The
password is never stored in any form: it decrypts the key in memory for one run
(``build_send_backend`` / ``keystore.decrypt_credential``) and is dropped. Binding is
hard-wired to loopback (127.0.0.1) – never 0.0.0.0 – so the app is not reachable
from the network.

The live-send boundary is ``build_send_backend`` + ``RunManager`` + ``handle_send``
below: the single, guarded, routed path to the audited runner.
"""

from __future__ import annotations

import html
import io
import json
import re
import secrets
import tempfile
import errno
import os
import socket
import threading
import time
import urllib.parse
from http.cookies import SimpleCookie
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import __stage__, __version__
from . import backends
from .backends.base import CheckedLookups
from . import drafts as drafts_mod
from . import held as held_mod
from . import runlock
from . import runs as runs_mod
from . import history
from .keepawake import keep_awake
from . import timefmt
from .config import DEFAULT_API_URL, DEFAULT_CONFIG_NAME, Config, ConfigError
from .config import DEFAULT_WAIT_SECONDS, KEY_WAIT, MAX_WAIT_SECONDS, parse_wait_seconds
from .config import dump_settings as dump_kesa_toml
from .config import (NWC_AS_BLINK_KEY, blink_key_ok, nwc_in_env_message, nwc_uri_in,
                     nwc_uri_in_environment, plaintext_key_in_file, load_settings_file,
                     flatten_settings, configured_key_file, settings_key_file)
from .config import read_settings_lenient as _read_flat_toml
from .fees import (DEFAULT_FEE_PER_PAYMENT, DEFAULT_FEE_PERCENT, KEY_FLAT, FeeBuffer,
                   format_percent, low_buffer_warning_for_plan, parse_flat,
                   parse_per_payment, parse_percent, policy_from_config)
from .csv_io import (_ADDRESS_KEYS, _AMOUNT_KEYS, _ID_KEYS, _MEMO_KEYS, CsvError,
                     ResultRecord, _hidden, check_new_rows, load_results, parse_payouts,
                     parse_sats, problem_lines, write_file_atomic)
from .keystore import (KEY_FILE_BUSY, MIN_PASSWORD_LENGTH, UNRECOGNISED_KEY_FILE,
                       WRONG_PASSWORD, Credential,
                       KeystoreError, key_file_lock, read_credential,
                       write_credential)
from .models import (NO_ANSWER_MARK, HELD_STATUSES, MOVABLE_STATUSES, STATUS_FAILED, STATUS_GIVEN_UP,
                     STATUS_MOVED,
                     STATUS_SENDING, STATUS_SKIPPED, STATUS_UNKNOWN,
                     TERMINAL_PAID_STATUSES, PayoutRow)
from .planner import Plan, build_plan, review_fingerprint
from .report import STATUS_CSS, render_report, status_html
# The audited live-run core. The GUI NEVER reimplements sending: it hands a
# validated plan to runner.run(..., confirm=True), which owns every safety guard
# (balance precheck fails closed, mark-before-send, idempotent/resumable results
# CSV, and the rule that an unknown outcome is held and never auto-resent).
from .runner import (PREFLIGHT_FEE, PREFLIGHT_LOW_BALANCE, PREFLIGHT_NO_BALANCE,
                     PREFLIGHT_STALE, PreflightError,
                     ResultsChangedError, run as run_batch)
from .split import _NAME_KEYS as _SPLIT_NAME_KEYS
from .split import _WEIGHT_KEYS as _SPLIT_WEIGHT_KEYS
from .split import _PAYOUT_ID_RE
from .split import (PayoutLine, SplitError, build_payout,
                    find_duplicate_addresses, new_payout_id, payout_id_of,
                    plausible_address, read_roster, stamp_payout_id,
                    unstamp_row_id)
from .split import ADDRESS_PATTERN

# Loopback only. Never bind to 0.0.0.0 – this surface is local-only by design.
HOST = "127.0.0.1"
DEFAULT_PORT = 8808

# Brand assets shipped in kesa/static (fonts are IBM Plex, SIL OFL 1.1 - see
# static/fonts/OFL.txt). Served ONLY from this fixed map: the request path is a
# dict key, never joined onto the filesystem, so there is no traversal surface.
_STATIC_DIR = Path(__file__).parent / "static"
_STATIC_FILES = {
    "/static/wordmark.svg": ("wordmark.svg", "image/svg+xml"),
    "/static/icon.svg": ("icon.svg", "image/svg+xml"),
    **{f"/static/fonts/{n}.woff2": (f"fonts/{n}.woff2", "font/woff2") for n in (
        "IBMPlexSans-Regular-Latin1", "IBMPlexSans-Medium-Latin1",
        "IBMPlexSans-SemiBold-Latin1", "IBMPlexSans-Regular-Pi",
        "IBMPlexSans-SemiBold-Pi", "IBMPlexMono-Regular-Latin1",
        "IBMPlexMono-Medium-Latin1")},
}

# A generous-but-bounded cap on an uploaded body, so a stray large POST cannot
# exhaust memory. A payout CSV is tiny; 5 MiB is far more than any real batch.
_MAX_UPLOAD_BYTES = 5 * 1024 * 1024
# JSON/form posts (setup, preferences) are tiny; cap them hard and separately.
_MAX_FORM_BYTES = 256 * 1024

_BACKEND_CHOICES = backends.available_backends()  # ["blink"] for v1

# --------------------------------------------------------------------------- #
# Hardening constants (the web gate; docs/security.md).                       #
# --------------------------------------------------------------------------- #
# Strict Content-Security-Policy for every app page. No inline or remote
# scripts (script-src 'self' only) kills script injection from untrusted CSV.
# Inline *styles* are allowed (not a script-execution vector; the pages and the
# report use a few inline style attributes and a dynamic progress-bar width).
_CSP = ("default-src 'self'; script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "font-src 'self'; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")

# The name of the hidden field / header that carries the per-session CSRF token.
_TOKEN_FIELD = "csrf_token"
_TOKEN_HEADER = "X-Kesa-Token"


# --------------------------------------------------------------------------- #
# The live-send boundary. The ONE path that can move money.              #
# --------------------------------------------------------------------------- #
# The exact string the confirm checkbox must carry. The send handler refuses
# anything else, so a POST that omits the deliberate confirm never sends.
_CONFIRM_VALUE = "send"


class SendError(Exception):
    """A send could NOT be started. Its message is safe to show the user.

    Raised before anything moves (bad/missing password, no key, off-allowlist
    URL, backend init failure). When this is raised NO payment has been sent and,
    for a password failure, NO backend has even been built - the app fails closed.
    """


# --------------------------------------------------------------------------- #
# Password attempts. Every unlock in the app goes through _unlock_key: one at  #
# a time, a pause after each wrong password, and after too many in a row the  #
# app refuses until it is restarted. Stops anything that reaches the app from #
# guessing the password at speed.                                             #
# --------------------------------------------------------------------------- #
WRONG_PASSWORD_DELAY = 1.0        # seconds, after each wrong password
MAX_WRONG_PASSWORDS = 10          # in a row, then refuse until a restart
TOO_MANY_WRONG = ("Too many wrong passwords. Close Kesa and open it again to "
                  "try again.")


class _PasswordGate:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.wrong = 0

    def reset(self) -> None:
        with self.lock:
            self.wrong = 0


_PASSWORD_GATE = _PasswordGate()
_pause = time.sleep          # the wait after a wrong password (tests replace it)


def _unlock_key(key_file: str | Path, password: str) -> Credential:
    """read_credential, rate-limited for the whole app. Raises KeystoreError on
    a wrong password (after a pause) and once too many were wrong in a row."""
    gate = _PASSWORD_GATE
    with gate.lock:
        if gate.wrong >= MAX_WRONG_PASSWORDS:
            raise KeystoreError(TOO_MANY_WRONG)
        try:
            key = read_credential(Path(key_file), password)
        except KeystoreError:
            gate.wrong += 1
            if WRONG_PASSWORD_DELAY:
                _pause(WRONG_PASSWORD_DELAY)
            if gate.wrong >= MAX_WRONG_PASSWORDS:
                raise KeystoreError(TOO_MANY_WRONG)
            raise
        gate.wrong = 0
        return key


def build_send_backend(password: str, config_path: str | Path,
                       key_file: str | Path):
    """Unlock the stored key with ``password`` and build the REAL backend.

    FAIL CLOSED. A missing key file, a wrong password, or an off-allowlist saved
    URL raises SendError and NO backend is built - so a bad password can never
    reach the network, let alone send. Decryption goes through the single
    keystore entry point (``read_credential`` -> ``decrypt_credential``). The plaintext key
    lives only inside the returned backend's config, for this run; it is never
    logged, echoed, or returned to the caller on its own.
    """
    if not password:
        raise SendError("Enter your password.")
    key_file = Path(key_file)
    if not key_file.exists():
        raise SendError("No wallet is connected. Connect one in Settings.")
    try:
        cred = _unlock_key(key_file, password)
    except KeystoreError as exc:
        # Wrong password or an unreadable/tampered key file: fail closed.
        if str(exc) == TOO_MANY_WRONG:
            raise SendError(TOO_MANY_WRONG)
        if str(exc) == UNRECOGNISED_KEY_FILE:
            raise SendError(str(exc))
        raise SendError("Wrong password, or the key file could not be read.")

    conn = connection_info(config_path, key_file)
    backend_name = str(conn["backend"] or "blink")
    api_url = str(conn["api_url"] or DEFAULT_API_URL)
    if backend_name == "blink" and not backends.api_url_ok(api_url):
        # Never let a non-allowlisted saved URL drive an outbound call (SSRF).
        raise SendError("The saved API URL isn't an approved host. Reconnect in Settings.")
    cfg = Config(wallet_id=str(conn["wallet_id"] or ""), api_url=api_url,
                 backend=backend_name)
    try:
        # The key file decides what the secret is; it must be for the wallet
        # the settings name, or nothing is built (a secret never goes to the
        # wrong backend).
        cfg.use_credential(cred)
    except ConfigError:
        raise SendError("The saved key is for a different wallet than Settings shows. "
                        "Connect your wallet again in Settings.")
    finally:
        cred = None
    try:
        # What the command line already required: a Blink send names its wallet.
        # Without this a missing or unreadable kesa.toml (a typo, or a sync app
        # holding the file) built a Blink backend with no wallet ID, and nothing
        # says what Blink does with that (audit, 17 Dec 2026).
        cfg.require_credentials()
    except ConfigError as exc:
        if backend_name == "nwc":
            # Its own fixed wording (no connection saved, or one in an
            # environment variable): reconnecting would not fix the second.
            raise SendError(str(exc))
        raise SendError("No wallet ID is saved, or your settings file couldn't be read. "
                        "Connect your wallet again in Settings. Nothing was sent.")
    try:
        backend = backends.build_backend(cfg)
    except Exception:
        # Never surface anything that might echo the key.
        raise SendError("Could not initialise the backend.")
    return backend


# --------------------------------------------------------------------------- #
# Past runs in runs/: READ-ONLY helpers for the review status, the          #
# report links and the repeat warning. None of these is on the send path.     #
# --------------------------------------------------------------------------- #
def can_pay_again(statuses) -> bool:
    """THE rule for "Pay these people again", on the report and on Review
    alike: every row of the run is paid. Never while a row is unpaid, failed,
    held, moved or given up - a given-up payment may have gone out, so paying
    that person again could pay them twice."""
    statuses = list(statuses)
    return bool(statuses) and all(s in TERMINAL_PAID_STATUSES for s in statuses)


def _payout_complete(plan: Plan) -> bool:
    """True when a plan built against a results file shows every row paid,
    given up, or moved to another payout ("Fix failed rows"), with at least
    one paid or given up (no unpaid, failed, ``sending``, unknown or invalid
    row): nothing is left to send. Whether it may be paid again is
    ``can_pay_again``, a stricter rule."""
    return bool(plan.items) and any(
        it.prior_status in TERMINAL_PAID_STATUSES or it.prior_status == STATUS_GIVEN_UP
        for it in plan.items) and all(
        it.valid and (it.prior_status in TERMINAL_PAID_STATUSES
                      or it.prior_status in (STATUS_MOVED, STATUS_GIVEN_UP))
        for it in plan.items)


def _same_payout_runs(config_path: str | Path, rows: List[PayoutRow], *,
                      skip: Optional[Path] = None) -> List[str]:
    """The payout CSVs that resume existing runs of THIS payout (usually none
    or one). Review swaps to the run only when there is exactly one; /send
    refuses on any.

    A run in ``runs/`` matches when it carries the same payout id and exactly
    the same rows (id, address, amount) and its rebuilt CSV hashes to that very
    results file, so it can only continue that run. So only a run started from
    a canonical payout CSV (the builder's, or its download) can match. Scans
    the newest ``runs_mod.SCAN_MAX_FILES`` run files. Read-only; ``skip`` (the
    in-flight run's file) is never opened.
    """
    pid = payout_id_of([r.row_id for r in rows])
    if not pid:
        return []
    want = sorted((r.row_id, r.address.strip().lower(), int(r.amount_sats)) for r in rows)
    found = []
    for path in runs_mod.run_files(config_path, skip=skip):
        if not runs_mod.RUN_FILE_RE.fullmatch(path.name):
            continue
        try:
            records = list(load_results(path).values())
            if not records or payout_id_of([r.row.row_id for r in records]) != pid:
                continue
            have = sorted((r.row.row_id, r.row.address.strip().lower(),
                           int(r.row.amount_sats)) for r in records)
            if have != want:
                continue
            rebuilt = payout_rows_to_csv([r.row for r in records])
            if runs_mod.results_path_for_payout(config_path, rebuilt).name == path.name:
                found.append(rebuilt)
        except Exception:
            continue
    return found


def _repeat_state(repeat_of: Optional[Dict[str, object]]) -> str:
    """A short tag for the repeat warning Review showed (its kind, run and
    counts), so /send can refuse when that changed - e.g. a Review tab opened
    before an overlapping run existed. "" when there was none."""
    if not repeat_of:
        return ""
    keep = {k: v for k, v in repeat_of.items() if k not in ("label", "resume_csv")}
    return runs_mod.digest(json.dumps(keep, sort_keys=True, default=str))


def _find_same_payout_run(config_path: str | Path, rows: List[PayoutRow], *,
                          skip: Optional[Path] = None) -> Optional[str]:
    """The payout CSV that resumes the ONE existing run of this payout, else
    None (none, or ambiguous)."""
    found = _same_payout_runs(config_path, rows, skip=skip)
    return found[0] if len(found) == 1 else None


class RunManager:
    """Owns the single in-flight live run for one server process.

    Only ONE run may be active at a time (a non-blocking lock). The run executes
    in a background thread so the browser can be redirected straight to the live,
    auto-refreshing report while the batch sends. All sending is delegated to the
    audited ``runner.run``; this class only tracks which results file is live and
    whether the run finished, failed its preflight, or stopped unexpectedly.

    ``synchronous=True`` runs inline (used by tests, for deterministic results).
    """

    def __init__(self, *, synchronous: bool = False):
        self._lock = threading.Lock()
        self._synchronous = synchronous
        self._thread: Optional[threading.Thread] = None
        self.results_path: Optional[Path] = None
        self.input_name: str = ""
        self.state: str = "idle"        # idle | running | done | error
        self.error_message: str = ""
        self.summary = None
        # A refusal by the runner's own preflight (balance, stale review, fee
        # buffer): nothing was sent. The report then shows Review again, with
        # ``review_form`` (the payout as reviewed; never a password) and why.
        self.preflight: Optional[PreflightError] = None
        self.review_form: Dict[str, List[str]] = {}
        # What the run is doing now (row index or None, text): display only.
        self.working: Tuple[Optional[int], str] = (None, "")
        # The payout being sent: shown (all pending) before the run writes its
        # results file, while it reads the balance. Display only.
        self.rows: List[PayoutRow] = []
        # The Stop button: the runner stops between rows (never mid-payment)
        # and ends a wait at once. A new one for every run, numbered, so a
        # Stop form left from an earlier run can never stop a later one.
        self._stop = threading.Event()
        self.run_no = 0
        self._ctl = threading.Lock()      # run_no / _stop / _checks: changed together
        # Held rows being checked with the wallet right now (results file,
        # row index). The wallet wait runs WITHOUT the run lock, so this is
        # what refuses a second check, or a mark, of that row meanwhile.
        self._checks: set = set()

    def _tell(self, idx: Optional[int], text: str) -> None:
        self.working = (idx, text)

    def is_running(self) -> bool:
        return self.state == "running"

    def request_stop(self, run_no: Optional[int] = None) -> bool:
        """Ask the run in flight to stop after the payment it is on. False
        (nothing stopped) when no run is in flight, or ``run_no`` (the Stop
        form's) is not that run's. Never sends."""
        with self._ctl:
            if not self.is_running() or (run_no is not None and run_no != self.run_no):
                return False
            self._stop.set()
            return True

    @property
    def stopping(self) -> bool:
        """A stop was asked for and the run has not ended yet."""
        return self.is_running() and self._stop.is_set()

    @staticmethod
    def _check_key(path: str | Path, index: int) -> Tuple[str, int]:
        return (os.path.normcase(os.path.abspath(str(path))), int(index))

    def begin_check(self, path: str | Path, index: int) -> bool:
        """Mark row ``index`` of ``path`` as being checked with the wallet.
        False when a check of that row is already in flight. Pair every True
        with ``end_check``."""
        key = self._check_key(path, index)
        with self._ctl:
            if key in self._checks:
                return False
            self._checks.add(key)
            return True

    def end_check(self, path: str | Path, index: int) -> None:
        with self._ctl:
            self._checks.discard(self._check_key(path, index))

    def checking(self, path: str | Path, index: Optional[int] = None) -> bool:
        """A check of row ``index`` of ``path`` (any row, for None) is
        waiting for the wallet."""
        with self._ctl:
            if index is not None:
                return self._check_key(path, index) in self._checks
            where = self._check_key(path, 0)[0]
            return any(p == where for p, _ in self._checks)

    def busy_words(self) -> str:
        """Why the run lock was refused, for a page: a run, or a short edit."""
        if self.is_running():
            return "A run is in progress. Try again when it ends. Nothing changed."
        return "Another change is in progress. Try again in a moment. Nothing changed."

    @contextmanager
    def exclusive(self, wait: float = 0.0):
        """Hold the run lock for a short edit of a results file (marking a held
        row), so no run can start meanwhile. Yields False, holding nothing, when
        a run is in flight (or another edit still has it after ``wait``
        seconds). Never sends."""
        got = (self._lock.acquire(timeout=wait) if wait > 0
               else self._lock.acquire(blocking=False))
        if not got:
            yield False
            return
        try:
            yield True
        finally:
            self._lock.release()

    def start(self, rows: List[PayoutRow], backend, results_path: str | Path,
              *, fee_buffer: int | FeeBuffer, input_name: str,
              expect_state: Optional[str] = None,
              exclude: Optional[Dict[str, str]] = None,
              review_form: Optional[Dict[str, List[str]]] = None,
              wait_seconds: int = 0,
              lookups: Optional[Dict[str, object]] = None) -> bool:
        """Begin a run, or return False if one is already in progress.

        On a refusal the passed-in backend is closed immediately (so its key is
        not left live). On success the backend is owned by the worker and closed
        when the run ends. ``expect_state`` (the Review fingerprint) is checked
        again by the runner under this lock, before anything is sent;
        ``exclude`` (rows Review showed as not to be sent) goes to the runner.
        ``review_form`` is kept only to show Review again after a preflight
        refusal; a password in it is dropped. ``wait_seconds`` (the setting) goes
        to the runner: its wait before each payment after the first.
        ``lookups``: the address check's fresh lookups, from this process's
        memory (``CheckedLookups``), for the runner to reuse.
        """
        if not self._lock.acquire(blocking=False):
            try:
                backend.close()
            except Exception:
                pass
            return False
        with self._ctl:
            # A stop asked of an earlier run never carries over: a new event.
            self.run_no += 1
            self._stop = stop = threading.Event()
        self.results_path = Path(results_path)
        self.input_name = input_name
        self.state = "running"
        self.error_message = ""
        self.summary = None
        self.preflight = None
        self.working = (None, "Starting…")
        self.rows = list(rows)
        self.review_form = _review_form_of(review_form or {})
        if self._synchronous:
            self._worker(rows, backend, results_path, fee_buffer, input_name,
                         expect_state, exclude, wait_seconds, stop, lookups)
        else:
            self._thread = threading.Thread(
                target=self._worker,
                args=(rows, backend, results_path, fee_buffer, input_name,
                      expect_state, exclude, wait_seconds, stop, lookups),
                daemon=True)
            self._thread.start()
        return True

    def shut(self) -> bool:
        """Take the run lock for good, so no run can start after this (the
        desktop window closing: a /send still in flight is then refused, its
        backend closed, nothing sent). False, holding nothing, while a run (or
        a short held-row edit) has the lock."""
        return self._lock.acquire(blocking=False)

    def unshut(self) -> None:
        """Give back the lock ``shut`` took (the window didn't close after all:
        a Windows shutdown or log-off that was cancelled)."""
        self._lock.release()

    def _worker(self, rows, backend, results_path, fee_buffer, input_name,
                expect_state=None, exclude=None, wait_seconds=0, stop=None,
                lookups=None):
        mutex = runlock.windows_mutex(runlock.RUN_MUTEX)
        mutex.__enter__()      # the installer won't touch Kesa while it sends
        awake = keep_awake()   # nor will the computer sleep (this thread sends)
        awake.__enter__()
        try:
            _plan, summary = run_batch(
                rows, backend, results_path,
                fee_buffer=fee_buffer, confirm=True, report=True,
                input_name=input_name, expect_state=expect_state, exclude=exclude,
                working=self._tell, wait_seconds=wait_seconds, stop=stop,
                lookups=lookups)
            self.summary = summary
            self.state = "done"
        except PreflightError as exc:
            # Balance could not be read, or is too low, or the payout changed
            # since Review, or another Kesa holds the file: nothing was sent.
            self.preflight = exc
            self.error_message = _preflight_message(exc)
            self.state = "error"
        except ResultsChangedError as exc:
            # Something without the lock changed the file mid-run. Say where
            # any unrecorded outcome went (its path), never "unexpectedly".
            self.error_message = str(exc)
            self.state = "error"
        except Exception:
            # Never leak internal detail (it could involve the key or backend).
            # The results CSV already holds every outcome recorded before the
            # stop; a 'sending' marker there is HELD on resume, never resent.
            self.error_message = ("The run stopped unexpectedly. Check your wallet "
                                  "before sending again.")
            self.state = "error"
        finally:
            self.working = (None, "")
            try:
                backend.close()
            except Exception:
                pass
            try:
                awake.__exit__(None, None, None)
            except Exception:
                pass
            mutex.__exit__(None, None, None)
            self._lock.release()


def _preflight_message(exc: PreflightError) -> str:
    """The runner's preflight refusal in the app's words (one line; the page
    adds "Nothing was sent.")."""
    kind = getattr(exc, "kind", "")
    need, have = getattr(exc, "need", None), getattr(exc, "have", None)
    if kind == PREFLIGHT_LOW_BALANCE and need is not None and have is not None:
        short = getattr(exc, "short", "wallet")
        if short == "budget":
            return f"Not enough left on this connection's budget: need {need:,}, {have:,} left."
        if not short:
            return f"Not enough to send: need {need:,}, your wallet allows {have:,}."
        return f"Not enough in your wallet: need {need:,}, you have {have:,}."
    if kind == PREFLIGHT_NO_BALANCE:
        why = (getattr(exc, "why", "") or "").strip()
        return "Couldn't read your wallet balance." + (f" {why}" if why else "")
    if kind == PREFLIGHT_STALE:
        return _STALE_ON_REVIEW
    if kind == PREFLIGHT_FEE:
        return _BAD_FEE_MESSAGE
    return str(exc).replace(" Nothing was sent.", "")


# Refusals shown on Review itself (the payout is right there to check again).
_STALE_ON_REVIEW = "This payout changed since you reviewed it. Check it again."
_BAD_FEE_MESSAGE = "A fee buffer value in your config isn't valid. Fix it in Settings."
_BAD_WAIT_MESSAGE = "The wait between payments in your config isn't valid. Fix it in Settings."


# --------------------------------------------------------------------------- #
# Non-secret config + preferences (persisted to kesa.toml).                   #
# --------------------------------------------------------------------------- #
# The API key is NEVER one of these: it lives encrypted in kesa.key.enc.
_PREF_DEFAULTS: Dict[str, object] = {
    "memo_template": "",
}
# Connection fields that setup writes (also non-secret).
_CONN_KEYS = ("wallet_id", "api_url")


def load_prefs(config_path: str | Path) -> Dict[str, object]:
    """The display/behaviour preferences, defaults filled in for anything absent."""
    flat = _read_flat_toml(config_path)
    prefs = dict(_PREF_DEFAULTS)
    for key, default in _PREF_DEFAULTS.items():
        if key not in flat:
            continue
        val = flat[key]
        if isinstance(default, bool):
            prefs[key] = bool(val) if not isinstance(val, str) else val.strip().lower() in ("1", "true", "yes", "on")
        elif isinstance(default, int):
            try:
                prefs[key] = int(val)
            except (TypeError, ValueError):
                prefs[key] = default
        else:
            prefs[key] = str(val)
    # Fee buffer: per payment + % of the total. ``fee_buffer`` is None unless an
    # old config holds only the flat key, which keeps working as a flat buffer
    # until Settings is saved (see fees.policy_from_config).
    # A malformed hand-edited value is flagged (``fee_error``): the pages still
    # open with defaults in its place, but a send is refused until it is fixed.
    prefs["fee_error"] = ""
    try:
        policy = policy_from_config(flat)
    except ValueError as exc:
        policy = _lenient_fee_policy(flat)
        prefs["fee_error"] = str(exc)
    prefs["fee_per_payment"] = policy.per_payment
    prefs["fee_percent"] = format_percent(policy.percent)
    prefs["fee_buffer"] = policy.flat
    # Wait between payments (seconds). A malformed hand-edited value is flagged
    # like a fee one: shown as the default, a send refused until it is fixed.
    prefs["wait_error"] = ""
    try:
        prefs[KEY_WAIT] = (DEFAULT_WAIT_SECONDS if flat.get(KEY_WAIT) in (None, "")
                           else parse_wait_seconds(flat[KEY_WAIT]))
    except ValueError as exc:
        prefs[KEY_WAIT] = DEFAULT_WAIT_SECONDS
        prefs["wait_error"] = str(exc)
    # How pages name the connected wallet ("Check with Blink" / "... your wallet").
    prefs["wallet"] = _wallet_title(str(flat.get("backend") or "blink"))
    return prefs


def _wallet_title(backend_name: str) -> str:
    return "your wallet" if str(backend_name).strip().lower() == "nwc" else "Blink"


def _lenient_fee_policy(flat: Dict[str, object]) -> FeeBuffer:
    """A malformed fee setting falls back to its default; the rest still apply
    (the app must still open). A bad old flat value gives way to the hybrid."""
    def safe(parse, key, default):
        try:
            return parse(flat[key]) if flat.get(key) not in (None, "") else default
        except ValueError:
            return default
    has_new = "fee_per_payment" in flat or "fee_percent" in flat
    if not has_new:
        legacy = safe(parse_flat, KEY_FLAT, None)
        if legacy is not None:
            return FeeBuffer(flat=legacy)
    return FeeBuffer(per_payment=safe(parse_per_payment, "fee_per_payment",
                                      DEFAULT_FEE_PER_PAYMENT),
                     percent=safe(parse_percent, "fee_percent", DEFAULT_FEE_PERCENT))


def _fee_policy(prefs: Optional[Dict[str, object]], *, strict: bool = False) -> FeeBuffer:
    """The fee buffer a payout uses, from the prefs ``load_prefs`` returned.

    A set ``fee_buffer`` is a flat buffer (an old config); otherwise the hybrid.
    Missing values take the defaults, never a 0 buffer. A malformed value takes
    the default for display; with ``strict`` (the send path) it raises
    ValueError instead, so a send never runs on a buffer the user didn't set.
    """
    p = prefs or {}
    if strict and p.get("fee_error"):
        raise ValueError(str(p["fee_error"]))
    try:
        if p.get("fee_buffer") is not None:
            return FeeBuffer(flat=parse_flat(p["fee_buffer"]))
        return FeeBuffer(
            per_payment=parse_per_payment(p.get("fee_per_payment", DEFAULT_FEE_PER_PAYMENT)),
            percent=parse_percent(p.get("fee_percent", DEFAULT_FEE_PERCENT)))
    except ValueError:
        if strict:
            raise
        return FeeBuffer()


def connection_info(config_path: str | Path, key_file: str | Path) -> Dict[str, object]:
    """Non-secret summary of the current wallet connection (never the key)."""
    flat = _read_flat_toml(config_path)
    wallet_id = str(flat.get("wallet_id") or "")
    api_url = str(flat.get("api_url") or DEFAULT_API_URL)
    backend = str(flat.get("backend") or "blink").strip().lower()
    if backend not in _BACKEND_CHOICES:
        backend = "blink"
    key_exists = Path(key_file).exists()
    # NWC: the relay's name is kept only to show it; the connection itself
    # (relay included) is read from the encrypted key file when unlocked.
    relay = str(flat.get("nwc_relay") or "") if backend == "nwc" else ""
    configured = key_exists and (backend == "nwc" or bool(wallet_id))
    return {
        "wallet_id": wallet_id,
        "api_url": api_url,
        "backend": backend,
        "relay": relay,
        "key_exists": key_exists,
        "configured": configured,
    }


def _nwc_uri_in_file(config_path: str | Path) -> bool:
    try:
        return nwc_uri_in(load_settings_file(config_path))
    except ConfigError:
        return False


def _wallet_words(conn: Dict[str, object]) -> str:
    """The connected wallet in a few words: "Blink wallet <code>…</code>" or
    "NWC wallet via <code>relay</code>" (trusted markup, values escaped)."""
    if conn["backend"] == "nwc":
        relay = str(conn.get("relay") or "")
        return "NWC wallet" + (f" via <code>{_esc(relay)}</code>" if relay else "")
    return f'Blink wallet <code>{_esc(_short_id(conn["wallet_id"]))}</code>'


_CONFIG_LOCK = threading.Lock()     # every read-modify-write of kesa.toml


def _write_config_values(config_path: str | Path, updates: Dict[str, object],
                         remove: Tuple[str, ...] = ()) -> None:
    """Merge ``updates`` onto the existing non-secret config and rewrite kesa.toml.

    Existing unknown scalar keys are preserved (except those in ``remove``); any
    ``api_key`` is dropped. One lock covers the read, merge and write, so two
    saves at once never lose either's values. A file that exists but can't be
    read raises ConfigError and is left as it is: merging onto nothing would
    drop the wallet settings (``backend``, ``wallet_id``, ``nwc_relay``).
    The write is atomic (temp file + os.replace).
    """
    with _CONFIG_LOCK:
        merged = flatten_settings(_read_settings_strict(config_path))
        merged.pop("api_key", None)
        for key in remove:
            merged.pop(key, None)
        merged.update(updates)
        merged.pop("api_key", None)
        write_file_atomic(config_path, dump_kesa_toml(merged).encode("utf-8"))


def _read_settings_strict(config_path: str | Path) -> dict:
    """kesa.toml as written ({} when absent); raises ConfigError when it can't
    be read. A file another program holds for a moment (antivirus, a sync
    client: an OSError, not bad TOML) is waited out briefly."""
    for attempt in range(5):
        try:
            return load_settings_file(config_path)
        except ConfigError as exc:
            if not isinstance(exc.__cause__, OSError) or attempt == 4:
                raise
            time.sleep(0.1 * (attempt + 1))
    return {}                                       # not reached


def _unreadable_message(exc: ConfigError) -> str:
    """What to say when a save is refused over a kesa.toml that can't be read:
    "fix or delete" only when its text is bad, never when it's just in use."""
    if isinstance(exc.__cause__, OSError):
        return f"{exc}. It may be open in another program: try again in a moment. Nothing changed."
    return f"{exc}. Fix or delete the file, then try again. Nothing changed."


def _config_unreadable(config_path: str | Path, updates: Dict[str, object]) -> str:
    """Why a connect can't save ``updates`` into kesa.toml (it exists but can't
    be read, or a value can't be written), or "" when it can. Asked before the
    key file is touched, so a refusal leaves both files as they were."""
    try:
        _read_settings_strict(config_path)
    except ConfigError as exc:
        return _unreadable_message(exc)
    try:
        dump_kesa_toml(updates).encode("utf-8")
    except UnicodeError:
        return "A setting has text that can't be saved. Nothing changed."
    return ""


# --------------------------------------------------------------------------- #
# Pure helpers (testable without a socket).                                   #
# --------------------------------------------------------------------------- #
def _records_for(results_path: str | Path) -> List[ResultRecord]:
    """Load a results CSV into ordered records (empty list if absent)."""
    return list(load_results(results_path).values())


def render_report_page(results_path: str | Path,
                       run_active: Optional[bool] = None,
                       held_run_id: Optional[str] = None, *,
                       app_actions: str = "", app_banner: str = "",
                       app_after: str = "",
                       working: Optional[Tuple[Optional[int], str]] = None,
                       wallet: str = "Blink",
                       stopped_unsent: Optional[int] = None) -> str:
    """Render the live report HTML for the given results CSV.

    Re-read on each request so the page reflects the latest on-disk state. If the
    file is absent or empty, an empty report is rendered (0 of 0).

    ``run_active`` is the in-process RunManager's verdict when this file IS its
    run: True keeps the page refreshing (e.g. a resume retrying ``failed`` rows,
    which the file alone reads as finished), False stops it (e.g. a held
    ``sending`` row after the run ended). ``None`` (a file from elsewhere, such
    as a CLI run passed with ``--results``) falls back to reading the file.

    ``held_run_id`` (the file is a run in runs/ and no run is in flight) adds the
    wallet-check links to each held row, keyed by the row's own line number.
    """
    records = _records_for(results_path)
    actions = None
    if held_run_id:
        actions = {j: _held_actions(held_run_id, r.row.line_no,
                                    check=bool(_HASH_RE.fullmatch(r.payment_hash or "")),
                                    wallet=wallet)
                   for j, r in enumerate(records, 1) if r.status in HELD_STATUSES}
        # A row you marked "It didn't go out": Give up is its other way out.
        actions.update({j: _give_up_action(held_run_id, r.row.line_no)
                        for j, r in enumerate(records, 1)
                        if r.status not in HELD_STATUSES
                        and held_mod.can_give_up(r.status, r.error)})
    rid = runs_mod.run_id_for(results_path)
    input_name = f"Payout {rid[:12]}" if rid else Path(results_path).name
    if run_active is not None:
        running = run_active
    else:
        # A results CSV is the live state; a row still pending or mid-flight
        # means the run is not finished, so keep refreshing until it is.
        running = (any((r.status or "") in ("", STATUS_SENDING) for r in records)
                   if records else False)
    return render_report(records, input_name=input_name, live=True,
                         running=running, auto_refresh=running,
                         row_actions=actions, app_nav=_nav("report"),
                         app_actions=app_actions, app_banner=app_banner,
                         app_after=app_after,
                         working=working, stopped_unsent=stopped_unsent)


def render_starting_page(rows: List[PayoutRow], results_path,
                         working: Optional[Tuple[Optional[int], str]] = None,
                         app_actions: str = "") -> str:
    """The report before a run's first write: every row pending, the run's
    current step (e.g. "Reading your wallet balance…"), refreshing. Nothing
    has been sent yet. Display only."""
    records = [ResultRecord(row=r) for r in rows]
    rid = runs_mod.run_id_for(results_path) if results_path else None
    input_name = f"Payout {rid[:12]}" if rid else Path(results_path or "payout").name
    step = working if (working and working[1]) else (None, "Starting…")
    return render_report(records, input_name=input_name, live=True, running=True,
                         auto_refresh=True, app_nav=_nav("report"), working=step,
                         starting=True, app_actions=app_actions)


# --------------------------------------------------------------------------- #
# Styling + shell.                                                            #
# --------------------------------------------------------------------------- #
_PAGE_CSS = STATUS_CSS + """
@font-face{font-family:"IBM Plex Sans";src:url(/static/fonts/IBMPlexSans-Regular-Latin1.woff2) format("woff2");font-weight:400;font-style:normal;font-display:swap;unicode-range:U+0020-007E,U+00A0-00FF,U+0131,U+0152-0153,U+02C6,U+02DA,U+02DC,U+2013-2014,U+2018-201A,U+201C-201E,U+2020-2022,U+2026,U+2030,U+2039-203A,U+2044,U+20AC,U+2122,U+2212,U+FB01-FB02}
@font-face{font-family:"IBM Plex Sans";src:url(/static/fonts/IBMPlexSans-Medium-Latin1.woff2) format("woff2");font-weight:500;font-style:normal;font-display:swap;unicode-range:U+0020-007E,U+00A0-00FF,U+0131,U+0152-0153,U+02C6,U+02DA,U+02DC,U+2013-2014,U+2018-201A,U+201C-201E,U+2020-2022,U+2026,U+2030,U+2039-203A,U+2044,U+20AC,U+2122,U+2212,U+FB01-FB02}
@font-face{font-family:"IBM Plex Sans";src:url(/static/fonts/IBMPlexSans-SemiBold-Latin1.woff2) format("woff2");font-weight:600;font-style:normal;font-display:swap;unicode-range:U+0020-007E,U+00A0-00FF,U+0131,U+0152-0153,U+02C6,U+02DA,U+02DC,U+2013-2014,U+2018-201A,U+201C-201E,U+2020-2022,U+2026,U+2030,U+2039-203A,U+2044,U+20AC,U+2122,U+2212,U+FB01-FB02}
@font-face{font-family:"IBM Plex Sans";src:url(/static/fonts/IBMPlexSans-Regular-Pi.woff2) format("woff2");font-weight:400;font-style:normal;font-display:swap;unicode-range:U+2000-200D,U+2010-2012,U+2015-2016,U+2032-2033,U+2070,U+2074-2079,U+2080-2089,U+2190-2199,U+2248,U+2260,U+2264-2265,U+2713}
@font-face{font-family:"IBM Plex Sans";src:url(/static/fonts/IBMPlexSans-SemiBold-Pi.woff2) format("woff2");font-weight:600;font-style:normal;font-display:swap;unicode-range:U+2000-200D,U+2010-2012,U+2015-2016,U+2032-2033,U+2070,U+2074-2079,U+2080-2089,U+2190-2199,U+2248,U+2260,U+2264-2265,U+2713}
@font-face{font-family:"IBM Plex Mono";src:url(/static/fonts/IBMPlexMono-Regular-Latin1.woff2) format("woff2");font-weight:400;font-style:normal;font-display:swap;unicode-range:U+0020-007E,U+00A0-00FF,U+0131,U+0152-0153,U+02C6,U+02DA,U+02DC,U+2013-2014,U+2018-201A,U+201C-201E,U+2020-2022,U+2026,U+2030,U+2039-203A,U+2044,U+20AC,U+2122,U+2212,U+FB01-FB02}
@font-face{font-family:"IBM Plex Mono";src:url(/static/fonts/IBMPlexMono-Medium-Latin1.woff2) format("woff2");font-weight:500;font-style:normal;font-display:swap;unicode-range:U+0020-007E,U+00A0-00FF,U+0131,U+0152-0153,U+02C6,U+02DA,U+02DC,U+2013-2014,U+2018-201A,U+201C-201E,U+2020-2022,U+2026,U+2030,U+2039-203A,U+2044,U+20AC,U+2122,U+2212,U+FB01-FB02}
:root{--bg:#0D1420;--panel:#121C2E;--panel-2:#18253A;--field:#0A101B;--line:#1C2A40;--line-2:#26354E;
 --ink:#EAF0F8;--dim:#93A4BE;--mut:#62738D;--green:#35C27A;--red:#EF5A50;--slate:#5E7CA8;--brand:#E0A42B;--amber:#E0A42B;
 --on-brand:#0E1726;
 --sans:"IBM Plex Sans",-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
 --mono:"IBM Plex Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
*{box-sizing:border-box}html,body{margin:0}
html{scrollbar-gutter:stable;color-scheme:dark}
body{background:var(--bg);color:var(--ink);-webkit-font-smoothing:antialiased;
 font:14px/1.55 var(--sans)}
.wrap{max-width:900px;margin:0 auto;padding:0 26px 80px}
.topbar{position:sticky;top:0;z-index:20;background:var(--bg);padding-top:34px}
.brand{display:flex;align-items:center;gap:12px;padding-bottom:18px;border-bottom:1px solid var(--line);margin-bottom:0}
.brand .logo{display:block;line-height:0}
.brand .logo img{height:20px;width:auto;display:block}
td.addr .who{font-family:var(--sans);font-weight:500;color:var(--ink);font-size:13.5px}
.brand .stage{margin-left:auto;font-family:var(--mono);font-size:10.5px;font-weight:500;
 letter-spacing:.08em;text-transform:uppercase;color:var(--brand);padding:3px 8px;
 border:1px solid color-mix(in srgb,var(--brand) 55%,transparent)}
.brand .stage:hover{text-decoration:none;background:color-mix(in srgb,var(--brand) 12%,transparent)}
.mode{font-family:var(--mono);font-size:10.5px;font-weight:500;letter-spacing:.08em;padding:3px 8px;margin-left:6px;
 border:1px solid var(--line-2);color:var(--dim)}
.nav{display:flex;gap:4px;flex-wrap:wrap;border-bottom:1px solid var(--line);margin-bottom:26px;padding:10px 0 0}
.nav a{color:var(--dim);text-decoration:none;font-size:14px;font-weight:500;padding:8px 13px;
 border-bottom:2px solid transparent;margin-bottom:-1px}
.nav a:hover{color:var(--ink);text-decoration:none}
.nav a.on{color:var(--ink);border-bottom-color:var(--brand)}
.nav .nb{display:inline-block;min-width:18px;margin-left:6px;padding:0 5px;text-align:center;
 font:600 11px/17px var(--mono);color:var(--on-brand);background:var(--brand);vertical-align:1px}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
h1{font-size:20px;font-weight:600;letter-spacing:-.01em;margin:0 0 6px}
h2{font-size:15px;font-weight:600;margin:28px 0 10px}
h3{font-size:13.5px;font-weight:600;margin:20px 0 6px;color:var(--ink)}
p{color:var(--dim)}
.lede{color:var(--dim);font-size:14.5px;margin:0 0 22px;max-width:62ch}
a{color:var(--brand);text-decoration:none}a:hover{text-decoration:underline}
code{font-family:var(--mono);font-size:12.5px;background:var(--panel);border:1px solid var(--line);
 padding:1px 6px;color:var(--ink)}
ul,ol{color:var(--dim);padding-left:20px}li{margin:5px 0}
.card{background:var(--panel);border:1px solid var(--line);padding:22px 24px;margin:16px 0}
.card h2{margin-top:0}
details.reconnect{margin-top:16px;border-top:1px solid var(--line);padding-top:12px}
details.reconnect>summary{cursor:pointer;color:var(--brand);font-size:13px;font-weight:600}
details.adv{margin-top:6px}
details.adv summary{cursor:pointer;color:var(--dim);font-size:12.5px;font-weight:500;padding:4px 0}
details.adv summary:hover{color:var(--ink)}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
@media(max-width:620px){.grid{grid-template-columns:1fr}}
.status{display:flex;align-items:center;gap:10px;font-size:13.5px;margin:0 0 6px}
.dot{width:9px;height:9px;flex:none;border-radius:50%}
.dot.on{background:var(--green)}
.dot.off{background:var(--mut)}
.dot.bad{background:var(--red)}
.field{margin:16px 0}
.field label{display:block;font-size:12.5px;font-weight:600;color:var(--ink);margin-bottom:6px}
.field input,.field select,.field textarea{width:100%;background:var(--field);border:1px solid var(--line-2);
 color:var(--ink);padding:10px 12px;font-size:14px;font-family:inherit}
.field input:focus,.field select:focus,.field textarea:focus{outline:none;border-color:var(--brand)}
.field select{-webkit-appearance:none;appearance:none;padding-right:34px;background-repeat:no-repeat;
 background-image:linear-gradient(45deg,transparent 50%,var(--dim) 50%),linear-gradient(135deg,var(--dim) 50%,transparent 50%);
 background-position:calc(100% - 18px) 50%,calc(100% - 13px) 50%;background-size:5px 5px}
.field select option{background:var(--field);color:var(--ink)}
.field input[type=checkbox]{-webkit-appearance:none;appearance:none;width:16px;height:16px;padding:0;
 margin:0 8px 0 0;vertical-align:-3px;background:var(--field);border:1.5px solid var(--dim);cursor:pointer}
.field input[type=checkbox]:checked{border-color:var(--brand);background:var(--brand) center/12px 12px no-repeat
 url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Cpath d='M3.5 8.5l3 3 6-7' fill='none' stroke='%230E1726' stroke-width='2.2'/%3E%3C/svg%3E")}
.field input[type=checkbox]:focus-visible{outline:2px solid var(--brand);outline-offset:2px}
@media(forced-colors:active){.field input[type=checkbox]{-webkit-appearance:auto;appearance:auto}}
.field input.secret{-webkit-text-security:disc;text-security:disc}
.hint{color:var(--dim);font-size:12.5px;margin-top:6px}
.hint a{font-size:12.5px}
.row2{display:grid;grid-template-columns:1fr 1fr;gap:14px}
@media(max-width:620px){.row2{grid-template-columns:1fr}}
input[type=file]{color:var(--dim);font-family:var(--sans);font-size:13px}
input[type=file]::file-selector-button{background:transparent;color:var(--ink);border:1px solid var(--line-2);
 padding:7px 14px;margin-right:12px;font:600 13px var(--sans);cursor:pointer}
input[type=file]::file-selector-button:hover{border-color:var(--brand)}
.btn{display:inline-block;margin-top:4px;background:var(--brand);color:var(--on-brand);font-weight:600;
 font-family:var(--sans);border:1px solid var(--brand);padding:10px 20px;font-size:14px;cursor:pointer;text-decoration:none}
.btn:hover{text-decoration:none}
.btn:hover{filter:brightness(1.07)}
.btn.ghost{background:transparent;color:var(--ink);border:1px solid var(--line-2)}
.btn.ghost:hover{border-color:var(--brand);filter:none}
.btn[disabled]{opacity:.5;cursor:not-allowed;filter:none}
.actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:22px}
pre{background:var(--panel);border:1px solid var(--line);padding:20px;overflow:auto;
 font-family:var(--mono);font-size:12.5px;color:var(--ink);line-height:1.55;white-space:pre}
table.kv{width:100%;border-collapse:collapse;font-size:13px}
table.kv td{padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:top}
table.kv td.k{color:var(--dim);width:34%}
table.kv td.v{color:var(--ink);font-family:var(--mono);font-size:12.5px;word-break:break-all}
.err{border:1px solid color-mix(in srgb,var(--red) 55%,transparent);
 background:color-mix(in srgb,var(--red) 8%,var(--panel));padding:16px 20px;color:var(--ink)}
.err b{color:var(--red)}
.ok{border:1px solid color-mix(in srgb,var(--green) 55%,transparent);
 background:color-mix(in srgb,var(--green) 8%,var(--panel));padding:16px 20px;color:var(--ink)}
.ok b{color:var(--green)}
.banner{padding:12px 16px;margin:0 0 18px;font-size:13px;border:1px solid var(--line-2);background:var(--panel)}
.banner.warn{border-color:color-mix(in srgb,var(--brand) 55%,transparent)}
.banner.warn p{margin:0;color:var(--ink)}.banner.warn p+p{margin-top:4px}
.rep{font-family:var(--mono);font-size:11px;color:var(--brand);margin-left:4px}
.banner.good{border-color:color-mix(in srgb,var(--green) 55%,transparent);color:var(--ink)}
.result{margin-top:16px;display:none}
.result.show{display:block}
.note{color:var(--dim);font-size:13px;margin-top:18px}
.docs{display:grid;grid-template-columns:190px 1fr;gap:28px}
.doc h1{margin-top:2px}.doc p,.doc li{max-width:68ch}
/* A link to a section lands it just below the pinned top bar, not under it
   (the bar's height is measured by the page script; 152px until then). */
.doc [id]{scroll-margin-top:calc(var(--topbar-h,152px) + 16px)}
.docnav{display:flex;flex-direction:column;gap:2px;position:sticky;top:152px;align-self:start}
.docnav a{padding:7px 12px;font-size:13px;border-left:2px solid transparent}
.docnav a.on{border-left-color:var(--brand);color:var(--ink);background:var(--panel)}
@media(max-width:700px){.docs{grid-template-columns:1fr}.docnav{flex-direction:row;flex-wrap:wrap;position:static}}
.muted{color:var(--dim)}
table.plan{width:100%;border-collapse:collapse;font-size:13px;margin:10px 0}
table.plan th{text-align:left;color:var(--mut);font-weight:600;font-size:11px;letter-spacing:.04em;
 text-transform:uppercase;padding:8px 10px;border-bottom:1px solid var(--line-2)}
table.plan td{padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
table.plan td.num{text-align:right;font-family:var(--mono);white-space:nowrap;font-variant-numeric:tabular-nums}
table.plan td.addr{font-family:var(--mono);font-size:12px;overflow-wrap:break-word}
table.plan td.memo{color:var(--dim)}
table.plan tr.bad td{background:color-mix(in srgb,var(--red) 7%,transparent)}
.tag{display:inline-block;font-family:var(--mono);font-size:10.5px;font-weight:500;letter-spacing:.04em;padding:2px 7px;
 border:1px solid var(--line-2);color:var(--dim)}
.tag.pay{border-color:var(--line-2);color:var(--ink)}
.tag.paid{border-color:color-mix(in srgb,var(--green) 55%,transparent);color:var(--green)}
.tag.bad{border-color:color-mix(in srgb,var(--red) 55%,transparent);color:var(--red)}
.tag.hold{border-color:color-mix(in srgb,var(--brand) 60%,transparent);color:var(--brand)}
.sum{display:grid;grid-template-columns:auto 1fr;gap:4px 18px;font-size:13px;margin:8px 0}
.sum .lab{color:var(--dim)}.sum .val{font-family:var(--mono);color:var(--ink);font-variant-numeric:tabular-nums}
.sum .val b{color:var(--brand)}
[hidden]{display:none!important}
.help{position:fixed;top:0;right:0;bottom:0;width:400px;max-width:100%;z-index:30;display:flex;
 flex-direction:column;background:var(--panel);border-left:1px solid var(--line-2)}
.help-bar{display:flex;justify-content:flex-end;padding:8px 10px;border-bottom:1px solid var(--line)}
.help-x{background:none;border:none;color:var(--dim);font-size:22px;line-height:1;cursor:pointer;padding:4px 8px}
.help-x:hover{color:var(--ink)}
.help-body{overflow:auto;padding:6px 24px 40px}
.help-body h1{font-size:18px;margin-top:14px}
@media(min-width:840px){body.helping{padding-right:400px}}
@media(max-width:600px){.help{width:100%}}
.opt{color:var(--mut);font-weight:400;font-size:11px;margin-left:6px}
.seg{display:inline-flex;border:1px solid var(--line-2);margin:0 0 18px}
.seg button{background:transparent;border:none;border-right:1px solid var(--line-2);color:var(--dim);
 font:500 13px var(--sans);padding:9px 16px;cursor:pointer}
.seg button:last-child{border-right:none}
.seg button:hover{color:var(--ink)}
.seg button.on{background:var(--brand);color:var(--on-brand);font-weight:600}
.potrow .field{margin:0 0 14px;max-width:220px}
.split-hint{color:var(--dim);font-size:12.5px;margin:-4px 0 14px}
table.rows{width:100%;border-collapse:collapse;margin:4px 0 10px}
table.rows th{text-align:left;color:var(--ink);font-weight:600;font-size:12.5px;padding:0 6px 6px 0}
table.rows th.c-name{width:22%}table.rows th.c-amt{width:20%}
table.rows td{padding:4px 6px 4px 0;vertical-align:top}
table.rows input{width:100%;background:var(--field);border:1px solid var(--line-2);color:var(--ink);
 padding:9px 10px;font:14px var(--sans);line-height:20px}
table.rows th.c-num{width:30px}
table.rows td.n{padding:14px 8px 0 0;line-height:20px;text-align:right;color:var(--dim);
 font:12px var(--mono);font-variant-numeric:tabular-nums}
table.rows input:focus{outline:none;border-color:var(--brand)}
table.rows input.mono{font-family:var(--mono);font-size:13px}
table.rows input.num,.potrow input.num{text-align:right;font-family:var(--mono);font-variant-numeric:tabular-nums}
table.rows input.bad,.potrow input.bad{border-color:var(--red)}
table.rows td.x{width:34px;text-align:center}
table.rows td.x button{background:none;border:none;color:var(--mut);font-size:16px;cursor:pointer;
 height:40px;line-height:40px;padding:0 6px}
table.rows td.x button:hover{color:var(--red)}
.btn.small{padding:7px 14px;font-size:13px}
.total{display:flex;justify-content:space-between;align-items:center;gap:16px;
 border-top:1px solid var(--line);margin-top:18px;padding-top:14px}
.total .sum{margin:0;font-family:var(--mono);font-variant-numeric:tabular-nums;color:var(--ink);font-size:13.5px}
.total .sum b{color:var(--brand);font-weight:500}
.meta{font-family:var(--mono);font-size:13px;color:var(--dim);margin:0 0 18px;
 font-variant-numeric:tabular-nums}
.meta code{background:none;border:none;padding:0;color:var(--ink)}
table.plan th.r{text-align:right}
.inline-err{color:var(--red);font-size:12.5px;margin:10px 0 0;min-height:0}
.act{display:block;margin-top:4px;color:var(--dim);font-size:12.5px}
.act a{font-weight:600;white-space:nowrap}.act .sep{color:var(--mut);margin:0 6px}
.act .ans{display:block;margin-top:2px}
.err .field label{color:var(--ink);font-weight:500}
.inline-err:empty{display:none}
.banner.draft{display:flex;align-items:center;justify-content:space-between;gap:10px 16px;flex-wrap:wrap;color:var(--ink)}
.banner.draft code{background:none;border:none;padding:0}
.banner.draft .acts{display:flex;gap:8px;align-items:center}
.banner.draft form{display:inline;margin:0}
.banner.draft .btn{margin-top:0}
table.plan td.when{white-space:nowrap;font-family:var(--mono);font-size:12px;font-variant-numeric:tabular-nums}
table.plan td.when.muted{color:var(--mut)}
table.plan td.nw{white-space:nowrap}
table.plan td.run{font-family:var(--mono);font-size:12px;white-space:nowrap}
.hscroll{overflow-x:auto}
.why{color:var(--red)}
.act details{display:inline;margin-left:12px}
.act details summary{display:inline;cursor:pointer;color:var(--dim);font-weight:500}
.act details summary:hover{color:var(--ink)}
.act details[open] summary{margin-right:8px}
.card .err{margin:0 0 6px}
.fe{color:var(--red);font-size:12px;line-height:1.35;margin-top:4px}
#build-msg{margin-top:14px;padding:12px 16px}
ul.probs{margin:8px 0 0;padding-left:18px;color:var(--ink)}ul.probs li{margin:3px 0}
.banner.ask,.banner.attn{display:flex;align-items:center;justify-content:space-between;
 gap:10px 16px;flex-wrap:wrap;color:var(--ink)}
.banner.ask .acts{display:flex;gap:8px;align-items:center}.banner.ask .btn{margin-top:0}
.banner.attn a{font-weight:600}
.tags{display:inline-flex;gap:6px;flex-wrap:wrap}
td.memo.muted{color:var(--mut)}
/* Narrow windows: tables become stacked rows (number, status and amount on
   top, the address on its own line), never wider than the window. */
@media(max-width:600px){
 .wrap{padding:0 16px 60px}.topbar{padding-top:38px}
 .nav a{padding:8px 9px}
 .card{padding:16px}
 table.plan thead{display:none}
 table.plan,table.plan tbody{display:block}
 table.plan tr{display:flex;flex-wrap:wrap;align-items:baseline;gap:3px 12px;
  padding:10px 0;border-bottom:1px solid var(--line)}
 table.plan td{display:block;padding:0;border:none}
 table.plan td.addr,table.plan td.memo,table.plan td.run{order:2;flex-basis:100%}
 table.plan td.memo{order:3}
 table.plan td.num:nth-child(3){margin-left:auto}
 table.plan tr.bad td{background:none}
 table.plan tr.bad{background:color-mix(in srgb,var(--red) 7%,transparent)}
 table.plan td[data-l]{order:4}
 table.plan td[data-l]::before{content:attr(data-l) " ";color:var(--dim);font-family:var(--sans)}
 table.plan.runs td.nw:last-child{order:5;margin-left:auto}
 .hscroll{overflow-x:visible}
 table.rows thead{display:none}
 table.rows,table.rows tbody{display:block}
 table.rows tr{display:flex;flex-wrap:wrap;gap:6px;padding:8px 0;border-bottom:1px solid var(--line)}
 table.rows td{display:block;padding:0}
 table.rows td.n{order:-3;flex:0 0 24px;padding:10px 0 0}
 table.rows td.ca{order:-2;flex:1 1 calc(100% - 70px)}
 table.rows td.x{order:-1}
 table.rows td.cn{flex:1 1 40%;margin-left:30px}
 table.rows td.c3{flex:0 0 132px}
 .total{flex-wrap:wrap}
}
"""

# All page behaviour lives here and is served same-origin at /static/app.js, so
# the strict CSP (script-src 'self') can forbid inline scripts. Feature-detects
# which page it is on by the elements present. Server-supplied strings (errors,
# balances) are inserted with textContent / text nodes only - NEVER innerHTML -
# so a value echoed back from a request body can never inject markup. The CSRF
# token is read from the <meta> tag and sent as a header on every fetch POST.
_APP_JS = r"""(function(){
  "use strict";
  function $(id){ return document.getElementById(id); }
  function token(){
    var m = document.querySelector('meta[name="csrf-token"]');
    return m ? m.getAttribute('content') : '';
  }
  function post(url, payload){
    return fetch(url, {
      method: 'POST',
      headers: {'Content-Type':'application/json', 'X-Kesa-Token': token()},
      body: JSON.stringify(payload)
    }).then(function(r){ return r.json(); });
  }
  function clear(box){ while(box.firstChild) box.removeChild(box.firstChild); }
  function strong(text){ var b=document.createElement('b'); b.textContent=text; return b; }
  function textNode(text){ return document.createTextNode(text); }
  function link(href, text){ var a=document.createElement('a'); a.setAttribute('href', href); a.textContent=text; return a; }
  function show(box, cls, nodes){
    box.className = 'result show ' + cls;
    clear(box);
    for (var i=0;i<nodes.length;i++) box.appendChild(nodes[i]);
  }

  // Change the password: the saved key is re-encrypted in Kesa itself; only the
  // two passwords are sent, never the key.
  function wireChangePassword(){
    var btn=$('btn-cp'); if(!btn) return;
    function say(cls, nodes){ show($('cp-result'), cls, nodes); $('cp-msg').textContent=''; }
    btn.addEventListener('click', function(){
      var cur=$('cp_current').value, p=$('cp_new').value, p2=$('cp_new2').value;
      if(!cur){ return say('err',[textNode('Enter your current password.')]); }
      if(p.length<__MIN_PW__){ return say('err',[textNode('Use at least __MIN_PW__ characters.')]); }
      if(p!==p2){ return say('err',[textNode('The two new passwords do not match.')]); }
      $('cp-result').className='result'; clear($('cp-result'));
      $('cp-msg').textContent='Changing…'; btn.disabled=true;
      post('/api/change-password', {current_password:cur, password:p, password2:p2}).then(function(res){
        if(res.ok){
          $('cp_current').value=''; $('cp_new').value=''; $('cp_new2').value='';
          say('ok',[strong('Password changed.'), textNode(' Use the new one when you send.'
                                                           +(res.warning ? ' '+res.warning : ''))]);
        } else {
          say('err',[textNode(res.error||'Not changed. Please try again.')]);
        }
      }).catch(function(){
        say('err',[strong('Request failed.'), textNode(' Is the app still running?')]);
      }).then(function(){ btn.disabled=false; });
    });
  }

  // Remove this wallet: only the password is sent; the page reloads to Not connected.
  function wireRemoveWallet(){
    var btn=$('btn-rw'); if(!btn) return;
    function say(cls, nodes){ show($('rw-result'), cls, nodes); $('rw-msg').textContent=''; }
    btn.addEventListener('click', function(){
      var cur=$('rw_current').value;
      if(!cur){ return say('err',[textNode('Enter your current password.')]); }
      $('rw-result').className='result'; clear($('rw-result'));
      $('rw-msg').textContent='Removing…'; btn.disabled=true;
      post('/api/remove-wallet', {current_password:cur}).then(function(res){
        if(res.ok){
          $('rw_current').value='';
          window.location='/settings';
        } else {
          say('err',[textNode(res.error||'Not removed. Please try again.')]);
        }
      }).catch(function(){
        say('err',[strong('Request failed.'), textNode(' Is the app still running?')]);
      }).then(function(){ btn.disabled=false; });
    });
  }

  function wireSetup(){
    if(!$('btn-save')) return;
    function nwc(){ return $('backend').value==='nwc'; }
    function toggle(){ $('nwc-fields').hidden=!nwc(); $('blink-fields').hidden=nwc(); }
    $('backend').addEventListener('change', toggle);
    function creds(){
      // Only the chosen wallet's secret is sent.
      if(nwc()){ return { backend:'nwc', nwc_uri:$('nwc_uri').value.trim() }; }
      return { backend:$('backend').value, api_key:$('api_key').value,
               wallet_id:$('wallet_id').value.trim(), api_url:$('api_url').value.trim() };
    }
    // A check before sending shows in the same red box as the server's answer.
    function bad(text){ show($('save-result'),'err',[textNode(text)]); $('save-msg').textContent=''; }
    $('btn-save').addEventListener('click', function(){
      var c=creds(), p=$('password').value, p2=$('password2').value;
      if(nwc()){ if(!c.nwc_uri){ return bad('Paste the connection string.'); } }
      else if(!c.api_key||!c.wallet_id){ return bad('Enter the API key and wallet ID.'); }
      if(!p){ return bad('Set a password to protect the key.'); }
      if(p.length<__MIN_PW__){ return bad('Use at least __MIN_PW__ characters.'); }
      if(p!==p2){ return bad('The two passwords do not match.'); }
      $('save-result').className='result'; clear($('save-result'));
      $('save-msg').textContent='Connecting…'; $('btn-save').disabled=true;
      var cur=$('current_password');
      post('/api/setup', Object.assign({}, c, {password:p,
           current_password: cur ? cur.value : ''})).then(function(res){
        if(res.ok){
          $('api_key').value=''; $('nwc_uri').value='';
          $('password').value=''; $('password2').value='';
          if(cur){ cur.value=''; }
          // The reloaded page shows the balance (and any warning) until you leave it.
          window.location='/settings?connected=1';
        } else {
          show($('save-result'),'err',[strong('Not saved.'), textNode(' '+(res.error||'Please try again.'))]);
          $('save-msg').textContent='';
        }
      }).catch(function(){
        show($('save-result'),'err',[strong('Request failed.'), textNode(' Is the app still running?')]);
      }).then(function(){ $('btn-save').disabled=false; });
    });
  }

  function wireBuilder(){
    var form=$('builder'); if(!form) return;
    var KEYS=__ROSTER_KEYS__;
    // The same name@domain.tld check the server runs on Build (split.py).
    var ADDR=new RegExp('^(?:'+__ADDRESS_RE__+')$');
    // Whole sats: 1500 or 1,500 (thousands only, so 1,5 is never read as 15).
    var WHOLE=/^(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)$/;
    var SHARES=/^(?:[0-9]+\.?[0-9]*|\.[0-9]+)$/;
    var tbody=$('rows'), modeIn=$('mode'), roster=$('roster'), pot=$('pot'), msg=$('build-msg');
    var memoIn=$('memo_template'), draftIn=$('draft_id'), fromRun=$('from_run');
    var tried=false;
    function mode(){ return modeIn.value; }
    function norm(h){ return String(h||'').trim().toLowerCase().replace(/ /g,'_'); }
    function parseCSV(t, d){
      var out=[], row=[], f='', q=false, i, c;
      t=String(t||'').replace(/^\uFEFF/,'');
      for(i=0;i<t.length;i++){
        c=t.charAt(i);
        if(q){
          if(c==='"'){ if(t.charAt(i+1)==='"'){ f+='"'; i++; } else { q=false; } }
          else { f+=c; }
        } else if(c==='"'){ q=true; }
        else if(c===d){ row.push(f); f=''; }
        else if(c==='\n'||c==='\r'){ if(c==='\r'&&t.charAt(i+1)==='\n'){ i++; } row.push(f); out.push(row); row=[]; f=''; }
        else { f+=c; }
      }
      if(f!==''||row.length){ row.push(f); out.push(row); }
      return out.filter(function(r){ return r.some(function(x){ return String(x).trim()!==''; }); });
    }
    function pick(hdr, keys){
      for(var k=0;k<keys.length;k++){ var i=hdr.indexOf(keys[k]); if(i>=0) return i; }
      return -1;
    }
    // Excel writes ;-separated files where the decimal mark is a comma (South
    // Africa among them): read ; when only that split finds an address column.
    function delimiter(t){
      // A range copied from a spreadsheet arrives tab-separated.
      if(String(t||'').split(/\r?\n/)[0].indexOf('\t')>=0) return '\t';
      var first=(parseCSV(String(t||'').split(/\r?\n/)[0], ',')[0]||[]).map(norm);
      var semi=(parseCSV(String(t||'').split(/\r?\n/)[0], ';')[0]||[]).map(norm);
      return (pick(first, KEYS.address)<0 && pick(semi, KEYS.address)>=0) ? ';' : ',';
    }
    function cell(r,i){ return i>=0 && i<r.length ? String(r[i]).trim() : ''; }
    function el(tag, cls){ var e=document.createElement(tag); if(cls) e.className=cls; return e; }
    function input(cls, ph, label){ var i=el('input', cls); i.type='text'; i.autocomplete='off'; i.spellcheck=false; if(ph) i.placeholder=ph; i.setAttribute('aria-label', label); return i; }
    function addRow(d){
      d=d||{};
      var tr=el('tr'), tdI=el('td','n'), tdN=el('td','cn'), tdA=el('td','ca'), tdV=el('td','c3'), tdX=el('td','x');
      tdI.setAttribute('aria-hidden','true');   // the fields' labels already say the number
      var n=input('', 'Name', 'Name'), a=input('mono', 'name@example.com', 'Lightning address'), v=input('num', '', 'Amount');
      v.inputMode='decimal';
      n.value=d.name||''; a.value=d.address||'';
      v.setAttribute('data-amount', d.amount||''); v.setAttribute('data-shares', d.shares||'');
      tr.setAttribute('data-memo', d.memo||''); tr.setAttribute('data-rid', d.id||'');
      var x=el('button'); x.type='button'; x.title='Remove'; x.setAttribute('aria-label','Remove'); x.textContent='×';
      x.addEventListener('click', function(){ tr.parentNode.removeChild(tr); if(!rows().length) addRow(); changed(); });
      tdN.appendChild(n); tdA.appendChild(a); tdV.appendChild(v); tdX.appendChild(x);
      tr.appendChild(tdI); tr.appendChild(tdN); tr.appendChild(tdA); tr.appendChild(tdV); tr.appendChild(tdX);
      tbody.appendChild(tr);
      return tr;
    }
    function rows(){ return Array.prototype.slice.call(tbody.querySelectorAll('tr')); }
    function parts(tr){ var i=tr.querySelectorAll('input'); return {name:i[0], addr:i[1], val:i[2]}; }
    function val(tr, key){ return (parts(tr).val.getAttribute('data-'+key)||'').trim(); }
    function used(tr){
      var p=parts(tr);
      return !!(p.name.value.trim()||p.addr.value.trim()||val(tr,'amount')||val(tr,'shares'));
    }
    // One field's problem, said right under it ("Whole sats only"); '' clears.
    function mark(inp, text){
      var box=inp.parentNode, fe=box.querySelector('.fe');
      inp.classList.toggle('bad', !!text);
      if(text){ inp.setAttribute('aria-invalid','true'); } else { inp.removeAttribute('aria-invalid'); }
      if(!text){ if(fe) box.removeChild(fe); return; }
      if(!fe){ fe=el('div','fe'); box.appendChild(fe); }
      fe.textContent=text;
    }
    function addrProblem(v){ v=v.trim(); return !v ? 'Add an address' : (ADDR.test(v) ? '' : 'Not a Lightning address'); }
    function sats(v){ return parseInt(String(v).replace(/,/g,''),10); }
    function amountProblem(v){
      if(!v) return 'Add an amount';
      if(!WHOLE.test(v)) return 'Whole sats only';
      return sats(v)>0 ? '' : 'More than 0';
    }
    function sharesProblem(v){
      if(!v) return 'Add shares';
      return (SHARES.test(v) && parseFloat(v)>0) ? '' : 'A number above 0';
    }
    function valProblem(tr){
      var m=mode();
      if(m==='payroll') return amountProblem(val(tr,'amount'));
      if(m==='weighted') return sharesProblem(val(tr,'shares'));
      return '';
    }
    function potProblem(){
      var v=String(pot.value).trim();
      if(!v) return 'Add the pot';
      if(!WHOLE.test(v)) return 'Whole sats only';
      return sats(v)>0 ? '' : 'More than 0';
    }
    function setMsg(text){ msg.textContent=text||''; msg.hidden=!text; }
    function paint(){
      var m=mode(), n=0, total=0, unsure=false, k=0;
      $('potrow').hidden=(m==='payroll');
      $('hint-shares').hidden=(m!=='weighted');
      $('hint-even').hidden=(m!=='even');
      $('col3').textContent=(m==='weighted')?'Shares':'Amount (sats)';
      form.querySelector('th.c-amt').hidden=(m==='even');
      document.querySelectorAll('#seg button').forEach(function(b){
        var is=b.getAttribute('data-mode')===m; b.classList.toggle('on', is); b.setAttribute('aria-pressed', is?'true':'false');
      });
      rows().forEach(function(tr, i){
        // Only filled rows are numbered (a blank row is dropped on Build), so
        // the number is the one Review and the report will show.
        var num=used(tr) ? ++k : 0;
        var p=parts(tr), who=num ? 'Recipient '+num+' ' : 'New recipient ';
        tr.querySelector('.c3').hidden=(m==='even');
        p.val.value=(m==='weighted')?val(tr,'shares'):val(tr,'amount');
        // The visible number follows at once (screen readers skip it). Each
        // field's label says whose it is, renumbered as rows come and go; a row
        // being typed into keeps its labels until you leave the row (so a
        // screen reader isn't told mid-word that the field was renamed).
        var was=tr.getAttribute('data-num')||'', now=num ? String(num) : '';
        tr.querySelector('td.n').textContent=now;
        var hold=tr.contains(document.activeElement) && (!was)!==(!now);
        if(!hold){
          tr.setAttribute('data-num', now);
          p.name.setAttribute('aria-label', who+'name');
          p.addr.setAttribute('aria-label', who+'address');
          p.val.setAttribute('aria-label', who+(m==='weighted'?'shares':'amount (sats)'));
          tr.querySelector('td.x button').setAttribute('aria-label',
            num ? 'Remove recipient '+num : 'Remove this empty row');
        }
        p.val.placeholder=(m==='weighted')?'Shares':'Sats';
        if(p.addr.value.trim()){
          n++;
          if(m==='payroll'){
            // Never round a typo into the total: 250.5 makes it unknown.
            var a=val(tr,'amount');
            if(WHOLE.test(a)) total+=sats(a); else if(a) unsure=true;
          }
        }
      });
      if(m!=='payroll'){
        var pv=String(pot.value).trim();
        if(pv && !WHOLE.test(pv)) unsure=true; else total=sats(pv)||0;
      }
      var sum=$('sum'); clear(sum);
      sum.appendChild(textNode(n+' recipient'+(n===1?'':'s')+' · '));
      sum.appendChild(strong(unsure ? '– sats' : total.toLocaleString()+' sats'));
    }
    // Every problem at once, each said under its field; the red box says what
    // to do. Run on Build, and again on every change after a refused Build so
    // a fixed field (or the whole box) clears at once.
    function validate(){
      var m=mode(), ok=true, any=false;
      rows().forEach(function(tr){
        var p=parts(tr);
        if(!used(tr)){ mark(p.addr,''); mark(p.val,''); return; }
        any=true;
        var a=addrProblem(p.addr.value), v=valProblem(tr);
        mark(p.addr, a); mark(p.val, v);
        if(a||v) ok=false;
      });
      var pp=(m==='payroll') ? '' : potProblem();
      mark(pot, pp); if(pp) ok=false;
      if(!any){ setMsg('Add at least one recipient.'); return false; }
      setMsg(ok ? '' : 'Fix the marked fields.');
      return ok;
    }
    function loadText(text, keepMode){
      var d=delimiter(text), data=parseCSV(text, d); if(!data.length) return 0;
      var hdr=data[0].map(norm), iA=pick(hdr, KEYS.address), body=data, map;
      // In a ; file a comma is the decimal mark: 1,5 stays a decimal (and is
      // refused as an amount), never 15.
      // A dot there is a thousands mark (1.000): shown as a space, so the field
      // is marked and the user decides, never read as 1.
      function num(v){ return d===';' ? String(v).replace(/[.]/g,' ').replace(/,/g,'.') : v; }
      if(iA>=0){
        body=data.slice(1);
        map={name:pick(hdr,KEYS.name), address:iA, amount:pick(hdr,KEYS.amount),
             shares:pick(hdr,KEYS.shares), memo:pick(hdr,KEYS.memo), id:pick(hdr,KEYS.id)};
      } else {
        // No header line: a plain list, or a range pasted from a spreadsheet.
        // The columns are picked once for all rows, so a bad cell stays in its
        // column and is marked: the address column is the one most often with
        // an @, the amount the first other one mostly holding numbers, and the
        // name a text column before the address.
        map=null;
        var width=Math.max.apply(null, data.map(function(r){ return r.length; }));
        function share(i, re){
          var n=0; data.forEach(function(r){ if(re.test(cell(r,i))) n++; });
          return n/data.length;
        }
        var cols={address:0, amount:-1, name:-1}, best=-1, c;
        for(c=0;c<width;c++){ var at=share(c, /@/); if(at>best){ best=at; cols.address=c; } }
        for(c=0;c<width;c++){
          if(c!==cols.address && share(c, /^[0-9][0-9.,_ ]*$/)>=0.5){ cols.amount=c; break; }
        }
        for(c=0;c<cols.address;c++){ if(c!==cols.amount){ cols.name=c; break; } }
      }
      // New rows follow the filled ones; blank rows go.
      rows().forEach(function(tr){ if(!used(tr)) tbody.removeChild(tr); });
      var added=0;
      body.forEach(function(r){
        var dd;
        if(map){
          dd={name:cell(r,map.name), address:cell(r,map.address), amount:num(cell(r,map.amount)),
             shares:num(cell(r,map.shares)), memo:cell(r,map.memo), id:cell(r,map.id)};
        } else {
          dd={name:cell(r,cols.name), address:cell(r,cols.address),
              amount:num(cell(r,cols.amount))};
        }
        if(dd.address||dd.name||dd.amount||dd.shares){ addRow(dd); added++; }
      });
      if(!keepMode && map){
        if(map.amount>=0 && map.shares<0) modeIn.value='payroll';
        else if(map.shares>=0 && map.amount<0) modeIn.value='weighted';
      }
      if(!rows().length) addRow();
      paint();
      return added;
    }
    function esc(v){ v=String(v==null?'':v); return /[",\r\n]/.test(v) ? '"'+v.replace(/"/g,'""')+'"' : v; }
    function serialise(){
      var m=mode(), cols=['name','address'];
      if(m==='payroll') cols.push('amount_sats');
      if(m==='weighted') cols.push('shares');
      cols.push('memo','id');
      var lines=[cols.join(',')];
      rows().filter(used).forEach(function(tr){
        var p=parts(tr), out=[p.name.value.trim(), p.addr.value.trim()];
        if(m==='payroll') out.push(val(tr,'amount'));
        if(m==='weighted') out.push(val(tr,'shares'));
        out.push(tr.getAttribute('data-memo')||'', tr.getAttribute('data-rid')||'');
        lines.push(out.map(esc).join(','));
      });
      return lines.join('\n')+'\n';
    }

    // --- The rows are kept as the draft while you type (POST /api/draft), so a
    // help link or a nav tab loses nothing. Saving builds nothing and can never
    // send. A DIFFERENT saved payout is never replaced without asking.
    var ask=$('replace-ask'), timer=null, chain=Promise.all([]), paused=false, gone=false,
        leaving=false, building=false, last='';
    function draftState(){
      return {draft_id:draftIn.value, roster:rows().some(used)?serialise():'',
              mode:mode(), pot:String(pot.value), memo_template:memoIn.value,
              from_run:fromRun?fromRun.value:'',
              payout_id:(form.querySelector('input[name="payout_id"]')||{}).value||''};
    }
    function showAsk(text, then){
      $('replace-q').textContent=text;
      if(then){ ask.setAttribute('data-then', then); } else { ask.removeAttribute('data-then'); }
      ask.hidden=false;
    }
    function owned(id){
      draftIn.value=id||'';
      $('start-over-draft').value=id||'';
      $('start-over').hidden=!id;
    }
    function dropOtherLine(){
      var b=document.querySelector('.banner.draft'); if(b) b.parentNode.removeChild(b);
    }
    function post(st, keep){
      return fetch('/api/draft', {method:'POST', keepalive:!!keep,
          headers:{'Content-Type':'application/json','X-Kesa-Token':token()},
          body:JSON.stringify(st)}).then(function(r){ return r.json(); });
    }
    // Saves run one after another (each sees the last one's answer), so Build
    // and Start over can wait for ALL of them before they go.
    function save(opts){
      opts=opts||{};
      chain=chain.then(function(){
        if(gone) return;
        var st=draftState(), key=JSON.stringify(st);
        if(!opts.replace && (paused || key===last)) return;
        st.replace=!!opts.replace;
        return post(st).then(function(res){
          if(res.ok){
            owned(res.draft_id); last=JSON.stringify(draftState());
            if(opts.replace){ paused=false; ask.hidden=true; dropOtherLine(); }
          } else if(res.gone){
            // This page's draft was built, discarded or its payout sent: never
            // bring it back. Build still works; the rows are no longer saved.
            gone=true; owned('');
          } else if(res.ask){
            paused=true; if(!leaving) showAsk(res.ask, '');
          }
        });
      }).catch(function(){});
      return chain;
    }
    function schedule(){
      if(paused||leaving||gone) return;
      clearTimeout(timer); timer=setTimeout(function(){ timer=null; save(); }, 700);
    }
    function changed(){
      paint(); if(tried) validate(); schedule();
      // The server's "Could not build that." is about the rows as they were.
      var se=$('build-err'); if(se) se.hidden=true;
    }
    // Wait for every save on its way (at most 3 s), then go - once.
    function afterSaves(go){
      var done=false; function once(){ if(!done){ done=true; go(); } }
      chain.then(once); setTimeout(once, 3000);
    }
    window.addEventListener('pagehide', function(){
      if(leaving) return;
      clearTimeout(timer); timer=null; leaving=true;
      if(paused||gone) return;
      var st=draftState();
      if(JSON.stringify(st)===last) return;
      st.replace=false;
      post(st, true).catch(function(){});
    });
    // A page restored by Back is stale (its draft may be built or sent since):
    // load the builder afresh instead.
    window.addEventListener('pageshow', function(e){ if(e.persisted) location.replace('/build'); });
    // Start over drops this draft. Nothing may save it again on the way out.
    $('start-over').addEventListener('click', function(e){
      e.preventDefault();
      if(!window.confirm('Start over? This clears your rows.')) return;
      clearTimeout(timer); timer=null; leaving=true;
      afterSaves(function(){ $('start-over-draft').value=draftIn.value; $('start-over-form').submit(); });
    });
    // Discarding the OTHER saved payout keeps what you typed here.
    var otherDiscard=document.querySelector('.banner.draft form');
    if(otherDiscard) otherDiscard.addEventListener('submit', function(e){
      if(!rows().some(used)) return;
      e.preventDefault();
      fetch(otherDiscard.action, {method:'POST',
          headers:{'Content-Type':'application/x-www-form-urlencoded'},
          body:new URLSearchParams(new FormData(otherDiscard))}).then(function(){
        dropOtherLine(); paused=false; ask.hidden=true; last=''; save();
      }).catch(function(){});
    });
    $('replace-yes').addEventListener('click', function(){
      if(ask.getAttribute('data-then')==='build'){
        $('replace').value='1'; ask.hidden=true;
        if(form.requestSubmit){ form.requestSubmit(); } else { form.submit(); }
        return;
      }
      save({replace:true});
    });
    $('replace-no').addEventListener('click', function(){ ask.hidden=true; });

    // Paste a range (several rows or cells, e.g. copied from a spreadsheet):
    // it becomes rows, read like a loaded file and checked like typed ones.
    // One plain value pastes into the field as usual.
    tbody.addEventListener('paste', function(e){
      var t=(e.clipboardData||window.clipboardData);
      t=t ? t.getData('text') : '';
      if(!/[\t\n]/.test(String(t).replace(/\r?\n$/,''))) return;
      e.preventDefault();
      if(loadText(t, false)){ changed(); if(tried) validate(); }
    });
    tbody.addEventListener('input', function(e){
      var t=e.target, tr=t.closest('tr');
      if(t.classList.contains('num')){
        t.setAttribute(mode()==='weighted'?'data-shares':'data-amount', t.value);
        // Said as you type: a decimal amount can never be built.
        mark(t, (tried||t.value.trim()) ? valProblem(tr) : '');
      } else if(t===parts(tr).addr && t.classList.contains('bad') && !addrProblem(t.value)){
        mark(t,'');
      }
      changed();
    });
    // Leaving a row gives it its number (held while you typed in it).
    tbody.addEventListener('focusout', function(e){
      var from=e.target.closest && e.target.closest('tr'), to=e.relatedTarget;
      if(from && !(to && to.closest && to.closest('tr')===from)) paint();
    });
    // An address is checked when you leave the field (not mid-word).
    tbody.addEventListener('focusout', function(e){
      var t=e.target, tr=t.closest && t.closest('tr');
      if(!tr || t!==parts(tr).addr) return;
      mark(t, t.value.trim() ? addrProblem(t.value) : (tried && used(tr) ? addrProblem('') : ''));
    });
    pot.addEventListener('input', function(){
      var v=String(pot.value).trim();
      mark(pot, (v && !WHOLE.test(v)) || tried ? potProblem() : '');
      changed();
    });
    memoIn.addEventListener('input', schedule);
    $('add-row').addEventListener('click', function(){ var tr=addRow(); changed(); parts(tr).name.focus(); });
    document.querySelectorAll('#seg button').forEach(function(b){
      b.addEventListener('click', function(){
        modeIn.value=b.getAttribute('data-mode');
        // The amount column now means something else: re-check it fresh.
        rows().forEach(function(tr){ mark(parts(tr).val,''); }); mark(pot,'');
        if(!tried) setMsg('');
        changed();
      });
    });
    // Import CSV: a payout Kesa built (its ids carry a payout id) opens as
    // that payout - Review, which resumes one already sent and never
    // pays it again. Any other file fills the rows, to build as a new payout.
    var rf=$('roster-file');
    $('load-file').addEventListener('click', function(){ rf.click(); });
    rf.addEventListener('change', function(){
      var f=rf.files && rf.files[0]; if(!f) return;
      var reader=new FileReader();
      reader.onload=function(){
        var text=reader.result;
        function open(){
          // The rows typed here are saved first (as on Build), then it goes.
          clearTimeout(timer); timer=null; save(); leaving=true;
          afterSaves(function(){ $('import-form').submit(); });
        }
        // The server decides (it knows the runs): if it can't be asked, the
        // file opens as its own payout - the side that never pays twice.
        fetch('/api/import-kind', {method:'POST',
            headers:{'Content-Type':'application/json','X-Kesa-Token':token()},
            body:JSON.stringify({csv:text})}).then(function(r){ return r.json(); })
          .then(function(res){
            if(!res || !res.ok || res.open){ open(); return; }
            loadText(text, false); rf.value=''; changed();
          }).catch(open);
      };
      reader.readAsText(f);
    });
    // Enter never submits: in the rows it means next recipient (see below).
    // Building is the button only.
    form.addEventListener('keydown', function(e){
      if(e.key!=='Enter' || e.target.tagName!=='INPUT') return;
      e.preventDefault();
      var t=e.target;
      if(t===pot){ var first=tbody.querySelector('input'); if(first) first.focus(); return; }
      if(!tbody.contains(t)) return;
      // Enter = next recipient (Tab still moves field to field). Go to the next
      // row; past the last row reuse a blank row, else add one - but never add a
      // row from a row that is itself still blank.
      var here=t.closest('tr'), all=rows(), next=all[all.indexOf(here)+1];
      if(next){ parts(next).name.focus(); return; }
      if(!used(here)) return;
      var blank=all.filter(function(r){ return !used(r); })[0];
      if(blank){ parts(blank).name.focus(); return; }
      var tr=addRow(); paint(); parts(tr).name.focus();
    });
    form.addEventListener('submit', function(e){
      e.preventDefault();
      if(building) return;                      // one build per click
      tried=true;
      if(!validate()){
        $('replace').value='';
        var b=form.querySelector('.bad'); if(b) b.focus();
        return;
      }
      // Building replaces the saved payout: ask first (the server asks too).
      if(paused && $('replace').value!=='1'){
        showAsk($('replace-q').textContent, 'build');
        ask.scrollIntoView({block:'center'});
        return;
      }
      roster.value=serialise();
      clearTimeout(timer); timer=null; leaving=true; building=true;
      // Draft saves still on their way land BEFORE the build saves the built
      // payout (the server also refuses a late one: it may not replace it).
      afterSaves(function(){ form.submit(); });
    });
    if(roster.value.trim()){ loadText(roster.value, true); }
    if(!rows().length){ addRow(); addRow(); addRow(); }
    paint();
    last=JSON.stringify(draftState());
  }

  // Help beside the work: a docs link inside a task (data-help) opens that
  // page in a side panel, so the rows, key or password being typed stay put.
  // The panel shows only this app's own /docs pages - fixed app text, never
  // anything from a request - parsed apart from this page (DOMParser runs no
  // script; the CSP still applies). If it can't load, the link just opens.
  function wireHelp(){
    if(!document.querySelector('a[data-help]')) return;
    var panel=null, body=null, closeBtn=null, from=null;
    function isDoc(href){ return /^\/docs(?:\/[a-z]+)?(?:#[a-z-]*)?$/.test(href||''); }
    function close(){
      if(!panel || panel.hidden) return;
      panel.hidden=true; document.body.classList.remove('helping');
      if(from && from.focus) from.focus();
    }
    function make(){
      if(panel) return;
      panel=document.createElement('aside'); panel.id='help'; panel.className='help';
      panel.setAttribute('aria-label','Help'); panel.hidden=true;
      var bar=document.createElement('div'); bar.className='help-bar';
      closeBtn=document.createElement('button'); closeBtn.type='button'; closeBtn.className='help-x';
      closeBtn.setAttribute('aria-label','Close help'); closeBtn.textContent='×';
      closeBtn.addEventListener('click', close);
      bar.appendChild(closeBtn);
      body=document.createElement('div'); body.className='help-body doc';
      panel.appendChild(bar); panel.appendChild(body);
      document.body.appendChild(panel);
      // A docs link inside the panel stays in the panel; any other link
      // (Settings, say) goes there as usual.
      body.addEventListener('click', function(e){
        var a=e.target.closest && e.target.closest('a'); if(!a) return;
        var href=a.getAttribute('href')||'';
        if(href.charAt(0)==='#'){ e.preventDefault(); jump(href.slice(1)); }
        else if(isDoc(href)){ e.preventDefault(); open(href).catch(function(){ window.location.href=href; }); }
      });
    }
    function jump(id){
      var t=id ? body.querySelector('[id="'+id.replace(/[^a-z-]/g,'')+'"]') : null;
      body.scrollTop = t ? t.offsetTop - body.offsetTop - 8 : 0;
    }
    function open(href){
      var parts=href.split('#');
      return fetch(parts[0], {credentials:'same-origin', cache:'no-store'}).then(function(r){
        if(!r.ok) throw new Error('status');
        return r.text();
      }).then(function(text){
        var doc=new DOMParser().parseFromString(text, 'text/html'), c=doc.querySelector('.doc');
        if(!c) throw new Error('not a docs page');
        make(); clear(body);
        Array.prototype.forEach.call(c.childNodes, function(n){ body.appendChild(document.importNode(n, true)); });
        panel.hidden=false; document.body.classList.add('helping');
        jump(parts[1]||''); closeBtn.focus();
      });
    }
    document.addEventListener('click', function(e){
      var a=e.target.closest && e.target.closest('a[data-help]');
      if(!a || e.ctrlKey || e.metaKey || e.shiftKey || e.button) return;
      var href=a.getAttribute('href'); if(!isDoc(href)) return;
      e.preventDefault(); from=a;
      open(href).catch(function(){ window.location.href=href; });
    });
    document.addEventListener('keydown', function(e){ if(e.key==='Escape') close(); });
  }

  // Sections linked by #id land below the pinned top bar: measure the bar
  // (its height changes when the nav wraps), then re-land on the section.
  function wireAnchors(){
    var bar=document.querySelector('.topbar'); if(!bar) return;
    function measure(){ document.documentElement.style.setProperty('--topbar-h',
      Math.ceil(bar.getBoundingClientRect().height)+'px'); }
    measure(); window.addEventListener('resize', measure);
    var id=''; try{ id=decodeURIComponent((location.hash||'').slice(1)); }catch(e){}  // a malformed #%E0 just doesn't jump
    var t=id && document.getElementById(id);
    if(t && t.closest('.doc')) t.scrollIntoView();
  }

  // A form that waits on the wallet (data-busy): one submit per click, and
  // its button says what is happening until the answer comes.
  // (Check addresses has its own, below, wherever the browser can run it.)
  function wireBusy(){
    Array.prototype.forEach.call(document.querySelectorAll('form[data-busy]'), function(form){
      if(form.hasAttribute('data-check') && canCheck(form)) return;
      var btn=form.querySelector('button[type="submit"]'), label=btn ? btn.textContent : '';
      var sent=false;
      form.addEventListener('submit', function(e){
        if(sent){ e.preventDefault(); return; }
        sent=true;
        if(btn){ btn.textContent=form.getAttribute('data-busy'); btn.disabled=true; }
      });
      window.addEventListener('pageshow', function(e){     // back to a kept page
        if(e.persisted){ sent=false; if(btn){ btn.textContent=label; btn.disabled=false; } }
      });
    });
  }

  // Check addresses (data-check): the page sends the check itself and asks
  // how far it has got while it waits, so the button counts the lookups up
  // ("Checking 37 of 210…"). A page that is loading the next page may ask
  // nothing more in WebKit, hence no plain form post here. The answer is the
  // same Review page, put in place of this one. No count (a failed ask) just
  // leaves the busy text, and ten asks in a row without one stop the asking.
  // A browser without what this needs gets the plain form post (data-busy
  // above). A check that fails is never sent again by itself (the server may
  // be checking already): the button comes back with the usual line.
  function canCheck(form){
    return !!(form.querySelector('button[type="submit"]') && form.querySelector('input[name="check_id"]')
              && window.fetch && window.FormData && window.URLSearchParams
              && window.crypto && crypto.getRandomValues);
  }
  function wireCheck(){
    Array.prototype.forEach.call(document.querySelectorAll('form[data-check]'), function(form){
      if(!canCheck(form)) return;
      var btn=form.querySelector('button[type="submit"]'), field=form.querySelector('input[name="check_id"]');
      var label=btn.textContent, sent=false;
      function failed(){
        // The answer came but couldn't be put in place (this page is gone):
        // show it again as it was, never a blank page.
        if(!form.isConnected){ window.location.reload(); return; }
        sent=false; field.value=''; btn.textContent=label; btn.disabled=false;
        var row=form.parentNode, box=row.parentNode;          // the actions row, its card
        if(box.querySelector('p[data-check-failed]')) return;
        var p=document.createElement('p'); p.className='status'; p.setAttribute('data-check-failed','');
        var dot=document.createElement('span'); dot.className='dot bad'; p.appendChild(dot);
        p.appendChild(textNode('Couldn’t check the addresses right now. Sending checks them too.'));
        box.insertBefore(p, row.nextSibling);
      }
      form.addEventListener('submit', function(e){
        e.preventDefault();
        if(sent) return;
        sent=true;
        btn.textContent=form.getAttribute('data-busy'); btn.disabled=true;
        var b=new Uint8Array(16); crypto.getRandomValues(b);
        var id=Array.prototype.map.call(b, function(x){ return ('0'+x.toString(16)).slice(-2); }).join('');
        field.value=id;
        var body=new URLSearchParams(new FormData(form)), done=false, timer=null, misses=0;
        function ask(){
          if(done) return;
          fetch('/api/check-progress?id='+id, {credentials:'same-origin', cache:'no-store'})
            .then(function(r){ return r.ok ? r.json() : {}; })
            .then(function(d){
              if(done) return;
              if(d && d.total > 0){
                misses=0;
                var n=Math.min(d.done+1, d.total);
                btn.textContent='Checking '+n.toLocaleString('en-US')+' of '+d.total.toLocaleString('en-US')+'…';
              } else misses++;
            }, function(){ misses++; })
            .then(function(){ if(!done && misses < 10) timer=setTimeout(ask, 1000); });
        }
        function finish(){ done=true; clearTimeout(timer); }
        timer=setTimeout(ask, 500);
        fetch(form.getAttribute('action'), {method:'POST', body:body, credentials:'same-origin',
                                            cache:'no-store'})
          .then(function(r){
            if(r.redirected){ finish(); window.location.href=r.url; return; }
            return r.text().then(function(html){
              finish();
              document.open(); document.write(html); document.close();
              window.scrollTo(0, 0);           // the answer's line is at the top, as on a load
            });
          })
          .catch(function(){ finish(); failed(); });
      });
      window.addEventListener('pageshow', function(e){     // back to a kept page
        if(e.persisted){ sent=false; btn.textContent=label; btn.disabled=false; }
      });
    });
  }

  wireSetup(); wireChangePassword(); wireRemoveWallet(); wireBuilder(); wireHelp(); wireAnchors(); wireBusy(); wireCheck();
})();
"""

# The builder JS maps a loaded file's headers with the SAME aliases the server's
# roster reader accepts (csv_io + split), injected here so they cannot drift.
_APP_JS = _APP_JS.replace("__MIN_PW__", str(MIN_PASSWORD_LENGTH))
_APP_JS = _APP_JS.replace("__ADDRESS_RE__", json.dumps(ADDRESS_PATTERN))
_APP_JS = _APP_JS.replace("__ROSTER_KEYS__", json.dumps({
    "address": list(_ADDRESS_KEYS), "amount": list(_AMOUNT_KEYS),
    "memo": list(_MEMO_KEYS), "id": list(_ID_KEYS),
    "name": list(_SPLIT_NAME_KEYS), "shares": list(_SPLIT_WEIGHT_KEYS)}))

_NAV = (
    ("/", "Home", "home"),
    ("/build", "Build payout", "build"),
    ("/settings", "Settings", "settings"),
    ("/docs", "Docs", "docs"),
    # Every run, newest first; a single run's report marks this tab too.
    ("/runs", "Runs", "report"),
)


def _esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


# Outside the f-strings: Python 3.11 allows no backslash inside {...}.
_ON_CLASS = ' class="on"'


def _nav(active: str) -> str:
    items = "".join(
        f'<a href="{href}"{_ON_CLASS if key == active else ""}>{_esc(label)}</a>'
        for href, label, key in _NAV
    )
    return f'<nav class="nav">{items}</nav>'


def _shell(title: str, body: str, *, active: str = "",
           prefs: Optional[Dict[str, object]] = None) -> str:
    """Wrap page `body` in the app shell: brand, navigation, and layout.

    """
    # Styles and behaviour are external, same-origin files so the strict CSP can
    # forbid inline/remote scripts. The CSRF <meta> is injected at send time.
    return (f"<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<link rel=\"icon\" type=\"image/svg+xml\" href=\"/static/icon.svg\">"
            f"<link rel=\"stylesheet\" href=\"/static/app.css\">"
            f"<script src=\"/static/app.js\" defer></script>"
            f"<title>Kesa – {_esc(title)}</title></head>"
            f"<body><div class=\"wrap\">"
            # The logo, stage tag and menu stay at the top while a long page
            # (Review, a report) scrolls - the desktop app has no browser bar.
            f"<div class=\"topbar\"><div class=\"brand\"><a class=\"logo\" href=\"/\">"
            f"<img src=\"/static/wordmark.svg\" alt=\"Kesa\" width=\"70\" height=\"20\"></a>"
            f"{STAGE_TAG}</div>"
            f"{_nav(active)}</div>"
            f"{body}</div></body></html>")


# --------------------------------------------------------------------------- #
# Home / dashboard.                                                           #
# --------------------------------------------------------------------------- #
def _short_id(value: object) -> str:
    """A wallet id shortened for display: first 4 and last 4 (4f2a…4a5b).

    Not a security control (a wallet id cannot move funds); it keeps screens tidy
    and screenshots from showing the whole id. Settings shows it whole.
    """
    v = str(value or "")
    return f"{v[:4]}…{v[-4:]}" if len(v) > 10 else v


def render_home_page(config_path: str | Path, key_file: str | Path,
                     results_path: Optional[str | Path],
                     prefs: Dict[str, object], *, notice: str = "",
                     attention: str = "") -> str:
    """``notice`` (the draft line) and ``attention`` (runs needing attention)
    are trusted app markup shown first."""
    conn = connection_info(config_path, key_file)

    if conn["configured"]:
        status = ('<div class="status"><span class="dot on"></span>'
                  '<b>Wallet connected</b></div>'
                  f'<p class="muted">{_wallet_words(conn)} &middot; key locked</p>')
        setup_btn = ""
    else:
        status = ('<div class="status"><span class="dot off"></span>'
                  '<b>Not connected</b></div>')
        setup_btn = '<a class="btn" href="/settings">Connect a wallet</a>'

    report_card = ""
    if results_path and Path(results_path).exists():
        report_card = (
            '<div class="card"><h2>Latest run</h2>'
            f'<p>Showing <code>{_esc(Path(results_path).name)}</code>.</p>'
            '<a class="btn ghost" href="/report">Open the report</a></div>')

    new_btn_cls = "btn ghost" if setup_btn else "btn"
    body = (
        f'{attention}{notice}'
        f'<div class="card">{status}'
        f'<div class="actions">{setup_btn}'
        f'<a class="{new_btn_cls}" href="/build">New payout</a>'
        '<a class="btn ghost" href="/docs">Read the docs</a></div></div>'
        f'{report_card}'
    )
    return _shell("Home", body, active="home", prefs=prefs)


# --------------------------------------------------------------------------- #
# Setup wizard.                                                               #
# --------------------------------------------------------------------------- #
def render_settings_page(config_path: str | Path, key_file: str | Path,
                         prefs: Dict[str, object], *, saved: bool = False,
                         error: str = "",
                         just_connected: Optional[Dict[str, object]] = None) -> str:
    """Settings: the wallet (status + connect form) and the payout defaults.

    Two separate forms: connecting (key + password, via /api/setup) never touches
    the defaults, and saving the defaults (POST /settings) never asks for the
    password or touches the key.
    """
    conn = connection_info(config_path, key_file)
    connected = bool(conn["configured"])

    backend_opts = "".join(
        f'<option value="{_esc(b)}"{" selected" if b == conn["backend"] else ""}>'
        f'{_esc(backends.BACKEND_TITLES.get(b, b.capitalize()))}</option>'
        for b in _BACKEND_CHOICES)
    is_nwc = conn["backend"] == "nwc"

    banner = ""
    if saved:
        banner = '<p class="status"><span class="dot on"></span>Saved</p>'
    elif error:
        banner = f'<div class="err">{_esc(error)}</div>'
    if plaintext_key_in_file(config_path):
        # Never used (the key only comes from the encrypted file), but it is
        # sitting in plain text: say so. Any save rewrites the file without it.
        banner += ('<div class="err">Your config file has an API key in plain text. '
                   'Save to remove it.</div>')
    if _nwc_uri_in_file(config_path):
        banner += ('<div class="err">Your config file has an NWC connection string in '
                   'plain text. Save to remove it.</div>')

    if connected and is_nwc:
        status = ('<div class="status"><span class="dot on"></span><b>Connected</b></div>'
                  '<table class="kv"><tr><td class="k">Backend</td><td class="v">NWC</td></tr>'
                  f'<tr><td class="k">Relay</td><td class="v">{_esc(conn["relay"])}</td></tr>'
                  '</table>')
    elif connected:
        status = ('<div class="status"><span class="dot on"></span><b>Connected</b></div>'
                  f'<table class="kv"><tr><td class="k">Backend</td><td class="v">{_esc(conn["backend"])}</td></tr>'
                  f'<tr><td class="k">Wallet ID</td><td class="v">{_esc(conn["wallet_id"])}</td></tr>'
                  f'<tr><td class="k">API URL</td><td class="v">{_esc(conn["api_url"])}</td></tr>'
                  '</table>')
    else:
        status = '<div class="status"><span class="dot off"></span><b>Not connected</b></div>'
    if Path(key_file).exists():
        # Where the key is saved, out of the way until it's needed (to delete
        # it after a forgotten password: docs/questions).
        status += ('<details class="adv" id="key-file"><summary>Key file</summary>'
                   f'<p class="hint"><code>{_esc(str(key_file))}</code></p></details>')
    if connected and just_connected:
        # Save & connect's answer, kept until you leave the page.
        parts = []
        if just_connected.get("balance") is not None:
            parts.append(f'Balance {int(just_connected["balance"]):,} sats.')
        if just_connected.get("budget") is not None:
            parts.append(f'Budget left {int(just_connected["budget"]):,} sats.')
        warns = "".join(f'<br>{_esc(str(w))}'
                        for w in (just_connected.get("warnings") or []))
        status += (f'<div class="result show ok" id="connect-result">'
                   f'<b>Connected.</b> {_esc(" ".join(parts))}{warns}</div>')

    pw_hint = 'Use a strong, unique password. You type it each time you send.'
    # Change the password: the saved key re-encrypted under a new one (what
    # ``kesa key rotate`` does); the key itself is never entered or shown.
    change_pw = (f"""<details class="reconnect" id="change-password">
  <summary>Change the password</summary>
  <div class="field">
    <label for="cp_current">Current password</label>
    <input type="password" id="cp_current" autocomplete="current-password">
  </div>
  <div class="row2">
    <div class="field">
      <label for="cp_new">New password</label>
      <input type="password" id="cp_new" autocomplete="new-password">
    </div>
    <div class="field">
      <label for="cp_new2">Confirm password</label>
      <input type="password" id="cp_new2" autocomplete="new-password">
    </div>
  </div>
  <p class="hint">At least {MIN_PASSWORD_LENGTH} characters. Forgot it?
    <a href="/docs/questions#forgot" data-help>How to start again</a>.</p>
  <div class="actions">
    <button class="btn" type="button" id="btn-cp">Change password</button>
    <span id="cp-msg" class="muted"></span>
  </div>
  <div id="cp-result" class="result"></div>
</details>""" if Path(key_file).exists() else "")
    # Replacing a saved wallet needs the password that protects it now.
    current_pw = ("""<div class="field">
    <label for="current_password">Current password</label>
    <input type="password" id="current_password" autocomplete="current-password">
  </div>""" if Path(key_file).exists() else "")
    form = f"""
  <div class="field">
    <label for="backend">Backend</label>
    <select id="backend" name="backend">{backend_opts}</select>
  </div>
  <div id="nwc-fields"{"" if is_nwc else " hidden"}>
  <div class="field">
    <label for="nwc_uri">Connection string</label>
    <input type="text" class="secret" id="nwc_uri" name="nwc_uri" autocomplete="off"
           spellcheck="false" autocapitalize="off" data-lpignore="true" data-1p-ignore
           data-form-type="other" placeholder="nostr+walletconnect://...">
    <p class="hint">From your wallet&rsquo;s NWC connections. Give it a budget.
      <a href="/docs/nwc" data-help>How?</a></p>
  </div>
  </div>
  <div id="blink-fields"{" hidden" if is_nwc else ""}>
  <div class="field">
    <label for="api_key">API key</label>
    <input type="password" id="api_key" name="api_key" autocomplete="off"
           spellcheck="false" placeholder="blink_...">
    <p class="hint">Blink &rarr; API keys, with Read and Write.
      <a href="/docs/blink" data-help>How?</a></p>
  </div>
  <div class="field">
    <label for="wallet_id">Wallet ID</label>
    <input type="text" id="wallet_id" name="wallet_id" autocomplete="off"
           spellcheck="false" value="{_esc(conn['wallet_id'])}">
    <p class="hint">Your BTC wallet&rsquo;s ID, not your username.</p>
  </div>
  <details class="adv">
    <summary>Advanced</summary>
    <div class="field">
      <label for="api_url">API URL</label>
      <input type="text" id="api_url" name="api_url" autocomplete="off"
             spellcheck="false" value="{_esc(conn['api_url'])}">
    </div>
  </details>
  </div>
  {current_pw}
  <div class="row2">
    <div class="field">
      <label for="password">{"New password" if connected else "Password"}</label>
      <input type="password" id="password" name="password" autocomplete="new-password">
    </div>
    <div class="field">
      <label for="password2">Confirm password</label>
      <input type="password" id="password2" name="password2" autocomplete="new-password">
    </div>
  </div>
  <p class="hint">{pw_hint}</p>
  <div class="actions">
    <button class="btn" type="button" id="btn-save">Save &amp; connect</button>
    <span id="save-msg" class="muted"></span>
  </div>
  <div id="save-result" class="result"></div>
"""
    # Remove this wallet: the saved key file deleted (what ``kesa key remove``
    # does), behind its password. Not a revoke: the hint says so.
    remove = ("""<details class="reconnect" id="remove-wallet">
  <summary>Remove this wallet</summary>
  <p class="hint">Deletes the saved connection from this computer. It keeps working until
    you revoke it in your wallet.</p>
  <div class="field">
    <label for="rw_current">Current password</label>
    <input type="password" id="rw_current" autocomplete="current-password">
  </div>
  <div class="actions">
    <button class="btn" type="button" id="btn-rw">Remove</button>
    <span id="rw-msg" class="muted"></span>
  </div>
  <div id="rw-result" class="result"></div>
</details>""" if Path(key_file).exists() else "")
    connect = change_pw + (f'<details class="reconnect"><summary>Connect a different '
                           f'wallet</summary>{form}</details>' if connected else form) + remove

    legacy_fee = ""
    if prefs.get("fee_error"):
        legacy_fee = ('\n    <p class="hint">A fee buffer value in your config file isn&rsquo;t '
                      'valid. Save to fix it.</p>')
    elif prefs.get(KEY_FLAT) is not None:
        legacy_fee = (f'\n    <p class="hint">Now a flat {int(prefs[KEY_FLAT]):,} sats. '
                      'Save to use these instead.</p>')
    legacy_wait = ""
    if prefs.get("wait_error"):
        legacy_wait = ('\n      <p class="hint">The wait in your config file isn&rsquo;t '
                       'valid. Save to fix it.</p>')
    body = f"""
<h1>Settings</h1>
{banner}
<div class="card" id="wallet">
  <h2>Wallet</h2>
  {status}
  {connect}
</div>
<form method="post" action="/settings">
  <div class="card">
    <h2>Payout defaults</h2>
    <div class="field">
      <label for="fee_per_payment">Fee buffer per payment (sats)</label>
      <input type="number" id="fee_per_payment" name="fee_per_payment" min="0" step="1"
             value="{_esc(prefs['fee_per_payment'])}">
      <p class="hint">Covers the fixed fee on each payment.</p>
    </div>
    <div class="field">
      <label for="fee_percent">Fee buffer (% of total)</label>
      <input type="number" id="fee_percent" name="fee_percent" min="0" max="100" step="any"
             value="{_esc(prefs['fee_percent'])}">
      <p class="hint">Covers fees that grow with the amount.</p>
    </div>{legacy_fee}
    <div class="field">
      <label for="wait_seconds">Wait between payments (seconds)</label>
      <input type="number" id="wait_seconds" name="wait_seconds" min="0" step="1"
             max="{MAX_WAIT_SECONDS}" value="{_esc(prefs[KEY_WAIT])}">
      <p class="hint">0 for none. For a very big payout, a minute or two, run overnight.
        <a href="/docs/safety#big" data-help>Why?</a></p>{legacy_wait}
    </div>
    <div class="field">
      <label for="memo_template">Default memo</label>
      <input type="text" id="memo_template" name="memo_template"
             value="{_esc(prefs['memo_template'])}" placeholder="e.g. Thanks {{name}}">
      <p class="hint"><code>{{name}}</code> and <code>{{date}}</code> fill in per person.</p>
    </div>
    <div class="actions"><button class="btn" type="submit">Save</button></div>
  </div>
</form>
"""
    return _shell("Settings", body, active="settings", prefs=prefs)


def handle_test_connection(payload: Dict[str, object]) -> Tuple[int, dict]:
    """Read-only balance() check for entered credentials. THE one network call.

    Builds the chosen backend and calls ``balance()`` only – never resolve, never
    pay. Returns (200, {ok, balance}) on success or (200, {ok:false, error}). The
    API key is used in memory only and is never logged or echoed back.
    """
    api_key = str(payload.get("api_key") or "").strip()
    wallet_id = str(payload.get("wallet_id") or "").strip()
    api_url = str(payload.get("api_url") or "").strip() or DEFAULT_API_URL
    backend_name = str(payload.get("backend") or "blink").strip().lower()

    if backend_name not in _BACKEND_CHOICES:
        return 200, {"ok": False, "error": f"Unknown backend {backend_name!r}."}
    if backend_name == "nwc":
        return _check_nwc(payload)
    if not api_key or not wallet_id:
        return 200, {"ok": False, "error": "Enter both an API key and a wallet ID."}
    if not blink_key_ok(api_key):            # never sent to Blink
        return 200, {"ok": False, "error": NWC_AS_BLINK_KEY}
    if not backends.api_url_ok(api_url):
        # SSRF guard: never make an outbound call to a non-allowlisted host.
        return 200, {"ok": False,
                     "error": "The API URL must be https and point to an approved "
                              "backend host (api.blink.sv)."}

    cfg = Config(api_key=api_key, wallet_id=wallet_id, api_url=api_url,
                 backend=backend_name)
    try:
        backend = backends.build_backend(cfg)
    except Exception:  # never surface anything that might echo the key
        return 200, {"ok": False, "error": "Could not initialise the backend."}
    try:
        bal = backend.balance()
    except Exception:
        bal = None
    finally:
        try:
            backend.close()
        except Exception:
            pass

    if bal is None:
        return 200, {"ok": False,
                     "error": "Could not read a balance. Check the API key, wallet ID "
                              "and API URL, and that the key has read access."}
    return 200, {"ok": True, "balance": int(bal)}


def _check_nwc(payload: Dict[str, object]) -> Tuple[int, dict]:
    """Read-only check of a pasted NWC connection string: what the wallet
    offers (its info, get_info) and its balance (and budget). Nothing is sent.
    The string is used in memory only and never echoed back or logged."""
    uri = str(payload.get("nwc_uri") or "").strip()
    if not uri:
        return 200, {"ok": False, "error": "Paste the connection string from your wallet."}
    name = nwc_uri_in_environment()
    if name:
        return 200, {"ok": False, "error": nwc_in_env_message(name).replace(
            " Nothing was sent.", "")}
    try:
        backend = backends.build_backend(Config(backend="nwc", nwc_uri=uri))
    except ConfigError as exc:                   # parse_nwc_uri's plain reason
        return 200, {"ok": False, "error": str(exc)}
    except Exception:
        return 200, {"ok": False, "error": "Could not initialise the backend."}
    try:
        info = backend.check_connection()
    except Exception as exc:
        from .backends.nwc import NwcError
        return 200, {"ok": False, "error": str(exc) if isinstance(exc, NwcError)
                     else "Couldn't check the connection."}
    finally:
        try:
            backend.close()
        except Exception:
            pass
    warnings = list(info.get("warnings") or [])
    network = str(info.get("network") or "")
    if network and network != "mainnet":
        warnings.append(f"This wallet is on {network}, not mainnet.")
    return 200, {"ok": True, "balance": int(info["balance"]), "budget": info.get("budget"),
                 "warnings": warnings, "relay": str(info.get("relay") or "")}


_SHORT_PASSWORD = f"Use a password of at least {MIN_PASSWORD_LENGTH} characters."


def handle_setup(payload: Dict[str, object], config_path: str | Path,
                 key_file: str | Path) -> Tuple[int, dict]:
    """Encrypt the API key under the password and save the non-secret config.

    NEVER writes the plaintext key to kesa.toml, and never logs the key or the
    password. No network call is made here (connectivity is tested separately).
    """
    api_key = str(payload.get("api_key") or "").strip()
    wallet_id = str(payload.get("wallet_id") or "").strip()
    api_url = str(payload.get("api_url") or "").strip() or DEFAULT_API_URL
    backend_name = str(payload.get("backend") or "blink").strip().lower()
    password = str(payload.get("password") or "")

    if backend_name not in _BACKEND_CHOICES:
        return 200, {"ok": False, "error": f"Unknown backend {backend_name!r}."}
    if backend_name == "nwc":
        return _save_nwc(payload, config_path, key_file, password)
    if not api_key or not wallet_id:
        return 200, {"ok": False, "error": "API key and wallet ID are required."}
    if not blink_key_ok(api_key):
        return 200, {"ok": False, "error": NWC_AS_BLINK_KEY}
    if not backends.api_url_ok(api_url):
        # Never persist a URL we would not be allowed to call (SSRF guard).
        return 200, {"ok": False,
                     "error": "The API URL must be https and point to an approved "
                              "backend host (api.blink.sv)."}
    if not password:
        return 200, {"ok": False, "error": "Set a password to protect the key."}
    updates = {"wallet_id": wallet_id, "api_url": api_url, "backend": backend_name}
    unreadable = _config_unreadable(config_path, updates)
    if unreadable:                       # checked before the key file is touched
        return 200, {"ok": False, "error": unreadable}

    try:
        write_credential(Path(key_file), "blink", api_key, password)
    except KeystoreError as exc:
        return 200, {"ok": False, "error": str(exc)}
    except OSError:
        return 200, {"ok": False, "error": "Could not write the encrypted key file."}

    try:
        _write_config_values(config_path, updates, remove=("nwc_relay",))
    except (OSError, ConfigError, UnicodeError):
        return 200, {"ok": False,
                     "error": "The key was encrypted, but the config file could not be written."}
    return 200, {"ok": True}


def _save_nwc(payload: Dict[str, object], config_path: str | Path, key_file: str | Path,
              password: str) -> Tuple[int, dict]:
    """Encrypt the NWC connection string under the password (the key file is
    the ONLY place it is kept) and save the non-secret settings: the backend,
    and the relay's name to show. No network call."""
    from .backends.nostr import NostrError, parse_nwc_uri
    from urllib.parse import urlsplit
    uri = str(payload.get("nwc_uri") or "").strip()
    try:
        relay = urlsplit(parse_nwc_uri(uri).relay).hostname or ""
    except NostrError as exc:
        return 200, {"ok": False, "error": str(exc)}
    if not password:
        return 200, {"ok": False, "error": "Set a password to protect the key."}
    unreadable = _config_unreadable(config_path, {"backend": "nwc", "nwc_relay": relay})
    if unreadable:                       # checked before the key file is touched
        return 200, {"ok": False, "error": unreadable}
    try:
        write_credential(Path(key_file), "nwc", uri, password)
    except KeystoreError as exc:
        return 200, {"ok": False, "error": str(exc)}
    except OSError:
        return 200, {"ok": False, "error": "Could not write the encrypted key file."}
    finally:
        uri = None
    try:
        _write_config_values(config_path, {"backend": "nwc", "nwc_relay": relay},
                             remove=("wallet_id", "api_url"))
    except (OSError, ConfigError, UnicodeError):
        return 200, {"ok": False,
                     "error": "The key was encrypted, but the config file could not be written."}
    return 200, {"ok": True}


def handle_change_password(payload: Dict[str, object], key_file: str | Path,
                           run_manager: Optional["RunManager"] = None) -> Tuple[int, dict]:
    """Settings' Change the password: the saved key re-encrypted under a new
    password, in place - what ``kesa key rotate`` does. The key itself is never
    entered, sent to the page or returned: it is decrypted once (through the
    gate below) and written straight back encrypted. Needs the CURRENT password (through
    ``_unlock_key``, so the wrong-password pause and lockout count) and never
    happens while a run is sending (the run holds the key's password)."""
    if run_manager is None:
        return _key_locked(key_file, lambda: _change_password(payload, key_file))
    with run_manager.exclusive() as free:
        if not free:
            return 200, {"ok": False, "error": "Kesa is busy: a payout may be sending, or "
                                               "another change is in progress. Try again in "
                                               "a moment. Nothing changed."}
        return _key_locked(key_file, lambda: _change_password(payload, key_file))


def _key_locked(key_file: str | Path, change) -> Tuple[int, dict]:
    """``change()`` holding the key file's lock, so ``kesa key rotate`` (or
    ``set``, or ``remove``) in another window can't interleave its read and
    write with this one's."""
    lock = key_file_lock(Path(key_file))
    try:
        lock.__enter__()
    except KeystoreError:
        return 200, {"ok": False, "error": KEY_FILE_BUSY + " Nothing changed."}
    except OSError:
        return 200, {"ok": False, "error": "The key file couldn't be saved. Nothing "
                                           "changed."}
    try:
        return change()
    finally:
        lock.__exit__(None, None, None)


def _change_password(payload: Dict[str, object], key_file: str | Path) -> Tuple[int, dict]:
    if not Path(key_file).exists():
        return 200, {"ok": False, "error": "No wallet is saved yet. Connect one first."}
    current = str(payload.get("current_password") or "")
    new = str(payload.get("password") or "")
    confirm = str(payload.get("password2") or "")
    if not current:
        return 200, {"ok": False, "error": "Enter your current password."}
    if len(new) < MIN_PASSWORD_LENGTH:
        return 200, {"ok": False, "error": _SHORT_PASSWORD}
    if new != confirm:
        return 200, {"ok": False, "error": "The two new passwords do not match. "
                                           "Nothing changed."}
    if new == current:
        return 200, {"ok": False, "error": "The new password is the same as the current "
                                           "one. Nothing changed."}
    try:
        # One decrypt, through the app's wrong-password gate; the same key is then
        # written back under the new password (what ``rotate_keyfile`` does, but
        # without a second read another process could change in between).
        cred = _unlock_key(key_file, current)
    except KeystoreError as exc:
        return 200, {"ok": False, "error": _unlock_refusal(exc, key_file)}
    try:
        private = write_credential(Path(key_file), cred.backend, cred.secret, new)
    except (KeystoreError, OSError):
        # The write is atomic (a temp file, then a replace): on failure the old
        # file is untouched, so the old password still opens it.
        return 200, {"ok": False, "error": "The key file couldn't be saved. Nothing "
                                           "changed: the current password still works."}
    finally:
        cred = None                                  # drop the plaintext reference
    res: Dict[str, object] = {"ok": True}
    if not private:
        res["warning"] = ("Kesa couldn't confirm that only your account can read the key "
                          "file. Check its permissions.")
    return 200, res


def handle_remove_wallet(payload: Dict[str, object], key_file: str | Path,
                         run_manager: Optional["RunManager"] = None) -> Tuple[int, dict]:
    """Settings' Remove this wallet: the saved key file deleted - what ``kesa key
    remove`` does. Needs its password (through ``_unlock_key``, so the
    wrong-password pause and lockout count), holds the key file's lock for the
    check and the delete, and never happens while a run is sending. Only the
    saved copy goes: the connection works until it is revoked in the wallet."""
    if not Path(key_file).exists():        # before the lock: its folder may be gone too
        return 200, {"ok": False, "error": "No wallet is saved."}
    if runlock.run_live_on_this_machine():
        # A run in another copy of Kesa (the desktop app beside kesa serve, or
        # kesa pay): this app's own lock below can't see it. One that starts
        # after this check has unlocked its key already, so it still finishes.
        return 200, {"ok": False, "error": runlock.REMOVE_WHILE_SENDING}
    if run_manager is None:
        return _key_locked(key_file, lambda: _remove_wallet(payload, key_file))
    with run_manager.exclusive() as free:
        if not free:
            return 200, {"ok": False, "error": "Kesa is busy: a payout may be sending, or "
                                               "another change is in progress. Try again in "
                                               "a moment. Nothing changed."}
        return _key_locked(key_file, lambda: _remove_wallet(payload, key_file))


def _remove_wallet(payload: Dict[str, object], key_file: str | Path) -> Tuple[int, dict]:
    if not Path(key_file).exists():
        return 200, {"ok": False, "error": "No wallet is saved."}
    current = str(payload.get("current_password") or "")
    if not current:
        return 200, {"ok": False, "error": "Enter your current password."}
    try:
        _unlock_key(key_file, current)               # the result is dropped at once
    except KeystoreError as exc:
        return 200, {"ok": False, "error": _unlock_refusal(exc, key_file)}
    try:
        Path(key_file).unlink()
    except OSError:
        return 200, {"ok": False, "error": "The key file couldn't be deleted. Nothing "
                                           "changed."}
    return 200, {"ok": True}


def handle_connect(payload: Dict[str, object], config_path: str | Path,
                   key_file: str | Path,
                   run_manager: Optional["RunManager"] = None) -> Tuple[int, dict]:
    """Setup's Save & connect: prove the credentials work, THEN encrypt and save.

    Runs the same read-only ``balance()`` check as ``handle_test_connection``
    first, so a wrong key or wallet id is caught here rather than at send time.
    Nothing is written unless that check succeeds. No send path is touched.

    Replacing a saved wallet needs the CURRENT password (through
    ``_unlock_key``, so the wrong-password pause and lockout count), and never
    happens while a run is sending: whoever has the app's session must not be
    able to swap the wallet out from under you.
    """
    if run_manager is None:
        return _key_locked(key_file, lambda: _connect(payload, config_path, key_file))
    with run_manager.exclusive() as free:
        if not free:
            return 200, {"ok": False, "error": "Kesa is busy: a payout may be sending, or "
                                               "another change is in progress. Try again in "
                                               "a moment. Nothing changed."}
        return _key_locked(key_file, lambda: _connect(payload, config_path, key_file))


def _unlock_refusal(exc: KeystoreError, key_file: str | Path) -> str:
    """What to say when the current password didn't open the saved key."""
    if str(exc) == TOO_MANY_WRONG:
        return TOO_MANY_WRONG
    where = f"{Path(key_file).name} (Key file, above)"
    if str(exc) != WRONG_PASSWORD:
        # The file itself can't be used (damaged, odd, another version): say
        # so, not "wrong password".
        return (f"The saved key file can't be opened: {str(exc).split('. ')[0]}. "
                f"Nothing changed. Delete {where} and connect again.")
    return ("The current password is wrong. Nothing changed. Forgot it? Delete "
            f"{where} and connect again.")


def _connect(payload: Dict[str, object], config_path: str | Path,
             key_file: str | Path) -> Tuple[int, dict]:
    if Path(key_file).exists():
        current = str(payload.get("current_password") or "")
        if not current:
            return 200, {"ok": False, "error": "Enter your current password to replace the "
                                               "saved wallet."}
        try:
            _unlock_key(key_file, current)           # the result is dropped at once
        except KeystoreError as exc:
            return 200, {"ok": False, "error": _unlock_refusal(exc, key_file)}
    if not str(payload.get("password") or ""):
        return 200, {"ok": False, "error": "Set a password to protect the key."}
    if len(str(payload.get("password") or "")) < MIN_PASSWORD_LENGTH:
        # Only a NEW key is held to it: a key saved under a shorter password
        # still unlocks (send, Check with Blink), it is never re-checked.
        return 200, {"ok": False, "error": _SHORT_PASSWORD}
    status, checked = handle_test_connection(payload)
    if not checked.get("ok"):
        return status, checked
    status, saved = handle_setup(payload, config_path, key_file)
    if saved.get("ok"):
        saved["balance"] = checked["balance"]
        for extra in ("budget", "warnings"):
            if checked.get(extra) is not None:
                saved[extra] = checked[extra]
    return status, saved


# --------------------------------------------------------------------------- #
# Payout defaults (saved from Settings).                                      #
# --------------------------------------------------------------------------- #
def handle_save_preferences(form: Dict[str, List[str]], config_path: str | Path
                            ) -> Tuple[bool, str]:
    """Validate and persist preferences from a urlencoded form. No secrets.

    Returns (ok, error_message). On success the config file has been updated.
    """
    def first(key: str, default: str = "") -> str:
        vals = form.get(key)
        return vals[0] if vals else default

    try:
        per_payment = parse_per_payment(first("fee_per_payment", str(DEFAULT_FEE_PER_PAYMENT)))
    except ValueError:
        return False, "Fee buffer per payment must be a whole number of sats, 0 or more."
    try:
        percent = parse_percent(first("fee_percent", str(DEFAULT_FEE_PERCENT)))
    except ValueError:
        return False, "Fee buffer % must be a number from 0 to 100, up to 4 decimals."
    try:
        wait_seconds = parse_wait_seconds(first(KEY_WAIT, str(DEFAULT_WAIT_SECONDS)))
    except ValueError:
        return False, ("Wait between payments must be a whole number of seconds, "
                       f"0 to {MAX_WAIT_SECONDS:,}.")

    memo_template = first("memo_template", "")[:200]
    bad = next((c for c in memo_template if _hidden(c, strict=False)), None)
    if bad is not None:
        # The rule a payout's own memo follows: a new payout built with it
        # would be refused anyway, far from where it was typed. Named, as it
        # can't be seen (an old saved memo may hold one).
        return False, ("The default memo contains a hidden or control character ("
                       + ("a tab" if bad == "\t" else f"U+{ord(bad):04X}") + ").")

    try:
        # Only the real settings. The backend is the connection's, set in
        # Setup; older display keys left in a config file are simply ignored.
        # Saving the two fee fields retires an old flat ``fee_buffer`` key.
        _write_config_values(config_path, {
            "fee_per_payment": per_payment,
            "fee_percent": (int(percent) if percent == percent.to_integral_value()
                            else float(percent)),
            KEY_WAIT: wait_seconds,
            "memo_template": memo_template,
        }, remove=(KEY_FLAT,))
    except ConfigError as exc:
        return False, _unreadable_message(exc)
    except (OSError, UnicodeError):
        return False, "Could not write the config file."
    return True, ""


# --------------------------------------------------------------------------- #
# Documentation.                                                              #
# --------------------------------------------------------------------------- #
_CSV_EXAMPLE = """name,address,amount_sats,memo,id
Alice,alice@example.com,2100,Thanks for June,INV-101
Bob,bob@example.com,5000,Prize payout,INV-102
,carol@example.com,1000,,"""

# Top right of every page: the release stage (alpha/beta) and the version.
STAGE = __stage__.capitalize()
STAGE_TAG = (f'<a class="stage" href="/docs/status" title="Early {__stage__} – use with '
             f'caution">{STAGE} &middot; v{__version__}</a>')

_DOC_TOPICS = ("about", "status", "safety", "nwc", "blink", "build", "csv", "runs",
               "questions")
_DOC_TITLES = {
    "about": "What Kesa is",
    "status": f"{STAGE}: use with caution",
    "nwc": "Connect an NWC wallet",
    "blink": "Connect a Blink wallet",
    "build": "Building a payout",
    "csv": "The CSV format",
    "safety": "Safety",
    "runs": "Runs and statuses",
    "questions": "Questions",
}


def _doc_about() -> str:
    return """
<h1>What Kesa is</h1>
<p class="lede">Kesa pays a list of Lightning recipients from your own wallet, in one batch.</p>
<h2>Straight from your wallet</h2>
<p>Kesa runs on your computer, talks to your wallet, and tells it to pay each person on your
list. Every payment goes straight from your wallet to the recipient. There is no sign-up and no
cloud service.</p>
<ul>
  <li>Your wallet&rsquo;s API key or connection string is stored <b>encrypted on this
    computer</b>.</li>
  <li>It <b>can spend</b>: while it is unlocked for a send, Kesa can pay from your wallet, up
    to the limits you set in your wallet (spending limits on a Blink key, a budget on an NWC
    connection). Set them, and keep the payout wallet lightly funded.</li>
  <li>Kesa can send from your wallet, but never to itself.</li>
  <li>If you stop using Kesa there is nothing to withdraw: the money was always in your
    wallet.</li>
</ul>
<p>Whether your funds are custodial depends on the wallet you connect: a Blink account is
(Blink holds the funds in it); an NWC wallet can be your own node, such as Alby Hub. Direct
support for your own node (LND, CLN) is planned.</p>
<p>Kesa is for paying out from your own wallet. If you pay out on someone else&rsquo;s
behalf, check your wallet&rsquo;s terms: some forbid it without their approval (Blink
&sect;4.3(f), Minibits &sect;1.9).</p>
<h2>No data collection</h2>
<p>Kesa collects nothing: no accounts, no analytics, no tracking. Your settings, payouts and
records stay on this computer. It only talks to your wallet (Blink&rsquo;s API, or the relay
your NWC connection names), to read your balance and send, and to each recipient&rsquo;s
Lightning address server, to get an invoice.</p>
<h2>How a payout works</h2>
<ol>
  <li><a href="/build">Build a payout</a> in the app, or import a CSV there
    (see <a href="/docs/csv">the CSV format</a>).</li>
  <li>On <b>Review and send</b>, check who gets what and the totals. <b>Check
    addresses</b> is optional, but it finds a bad address before anyone is paid (otherwise
    that payment just fails while the rest are paid). Nothing is sent until you tick to confirm and enter your password, which
    unlocks your key for this run only.</li>
  <li>Watch the <b>report</b> fill in as each payment settles. The results file is your
    record of exactly what happened.</li>
</ol>
<p>A built payout is kept until you send it: <b>Continue</b> it from Home or Build payout.
Every run is listed under <a href="/runs">Runs</a>.</p>
"""


def _doc_status() -> str:
    return f"""
<h1>{STAGE}: use with caution</h1>
<p class="lede">Kesa is early {__stage__} software (version {__version__}). It&rsquo;s new and
it moves real money.</p>
<ul>
  <li>Start with small amounts.</li>
  <li>Check your wallet after each run.</li>
  <li>A Lightning payment can&rsquo;t be reversed, by Kesa or anyone.</li>
  <li>Every payment goes straight from your wallet.</li>
  <li>Running it in a browser (<code>kesa serve</code>)? Read
    <a href="/docs/safety#browser">Using it in your browser</a> first.</li>
</ul>
<h2>No warranty</h2>
<p>Kesa is open source under the MIT licence. It is provided &ldquo;as is&rdquo;, without
warranty of any kind, and its authors are not liable for any loss from using it. You use it
at your own risk.</p>
"""


def _doc_blink() -> str:
    return """
<h1>Connect a Blink wallet</h1>
<p class="lede">To pay from a <b>Blink</b> wallet (its API isn&rsquo;t available in the US),
you need two things from Blink: your BTC wallet ID and an API key. (For other wallets,
see <a href="/docs/nwc">Connect an NWC wallet</a>.)</p>
<h2>1. The wallet ID</h2>
<p>Sign in to the Blink dashboard at <code>dashboard.blink.sv</code>. Your wallets are shown
straight away, each with its ID. Copy the <b>BTC</b> wallet&rsquo;s ID and paste it into
<b>Wallet ID</b> in <a href="/settings">Settings</a>.</p>
<h2>2. The API key</h2>
<ol>
  <li>In the dashboard, go to <b>API keys</b>.</li>
  <li>Create a key with <b>Read</b> (to check your balance) and <b>Write</b> (to send).
    Leave <b>Receive</b> off: Kesa never receives.</li>
  <li>Copy it and paste it into <b>API key</b> in Settings. It looks like
    <code>blink_…</code>. Keep it secret: anyone with it can spend from your wallet.</li>
</ol>
<p>When you create the key you can also set:</p>
<ul>
  <li><b>Spending limits</b> – cap what the key can spend per day, week or month. Set the
    daily one a little above your largest payout plus fees: a payment that would go over a
    limit fails.</li>
  <li><b>An expiry date</b> – after it, sending stops until you create a new key and connect
    it in Settings.</li>
</ul>
<p>Both limit the damage if the key ever leaks.</p>
<p>You can also revoke a key in the Blink dashboard at any time. For the tightest control,
use a key for one payout: create it, connect it, send, then revoke it.</p>
<h2>3. Connect</h2>
<p>Choose a password and click <b>Save &amp; connect</b>. It first checks that the key and
wallet ID work together (it reads your balance), and saves nothing if they don&rsquo;t.</p>
<h2>Keeping it safe</h2>
<p>Kesa encrypts the key with your password and stores it in <code>kesa.key.enc</code> on
this computer. Use a <b>strong, unique</b> password: it is what protects the key. The password
is never saved, and the plain key is never written to a file,
shown on screen, or logged.</p>
<h2>Big payouts</h2>
<p>If Blink starts refusing payments, stop and resume later. Don&rsquo;t switch keys or
accounts to get past its limits. Paying many people on one provider? See
<a href="/docs/safety#big">Big payouts</a>.</p>
"""


def _doc_nwc() -> str:
    return """
<h1>Connect an NWC wallet</h1>
<p class="lede">NWC (Nostr Wallet Connect) lets Kesa pay from any wallet that offers it.
You paste one connection string.</p>
<p>Tested with real sats: Coinos, Primal and Minibits. Others, such as Alby Hub, ZEUS and
LNbits, should work: tell us how it goes (see
<a href="/docs/questions#feedback">Questions</a>).</p>
<h2>1. Make a connection in your wallet</h2>
<ol>
  <li>Find its NWC page (often called <b>Connections</b>, <b>App connections</b> or
    <b>Nostr Wallet Connect</b>) and add a new one for Kesa.</li>
  <li>Let it <b>pay invoices</b>, <b>read the balance</b> and <b>look up payments</b>.</li>
  <li>Set a <b>budget</b>: the most this connection may spend, in total or per period. Make it a
    little above your largest payout plus fees. Your wallet enforces it, whatever Kesa
    does.</li>
  <li>Copy the connection string. It starts with <code>nostr+walletconnect://</code>.
    Keep it secret: anyone with it can spend up to the budget.</li>
</ol>
<h2>2. Connect</h2>
<p>In <a href="/settings">Settings</a>, choose <b>NWC</b>, paste the string, choose a
password and click <b>Save &amp; connect</b>. Kesa asks the wallet what it can do and reads
its balance (nothing is sent), and saves nothing if that fails.</p>
<h2>Fees</h2>
<p>Not every NWC wallet reports its fees, and some report them wrong. Kesa shows what your
wallet reports, or &ldquo;&ndash;&rdquo; when it reports none. For your records, use your
wallet&rsquo;s own history.</p>
<h2>Wallet notes</h2>
<ul>
  <li><b>Phone wallets</b> (e.g. Primal, Minibits): keep the app open for the whole run.
    Primal doesn&rsquo;t answer otherwise.</li>
  <li><b>Coinos</b> doesn&rsquo;t report fees.</li>
  <li><b>Primal</b> can report fees lower than they were.</li>
  <li><b>Minibits</b>: keep its balance small (Minibits calls itself experimental). It
    doesn&rsquo;t answer payment lookups, so Kesa can&rsquo;t check a held payment with it:
    look in Minibits&rsquo; own history (the answers are under <b>Answer yourself</b>). If it
    shows paid, choose <b>It went out</b>. Only if it shows failed, choose <b>Give up on
    it</b> and pay that person in a new payout. If it&rsquo;s pending or unclear, leave it
    held.</li>
  <li><b>LNbits</b>: use your own server. NWC needs its NWC Service Provider extension,
    which only an admin can install.</li>
</ul>
<h2>Keeping it safe</h2>
<p>Kesa encrypts the string with your password in <code>kesa.key.enc</code> on this
computer. Use a <b>strong, unique</b> password: it is what protects the string. Kesa talks
only to the relay the string names, and every message is signed and encrypted for your
wallet. You can delete the connection in your wallet at any time.</p>
<h2>Big payouts</h2>
<p>Make sure the connection&rsquo;s budget covers the whole payout plus fees: your wallet
refuses any payment over it. Paying many people on one provider? See
<a href="/docs/safety#big">Big payouts</a>.</p>
"""


def _doc_build() -> str:
    return """
<h1>Building a payout</h1>
<p class="lede">Choose how to pay, add each recipient, then build. You review the result before
anything is sent.</p>
<h2>How to pay</h2>
<ul>
  <li><b>Set amounts</b> – each person gets the amount you enter.</li>
  <li><b>Split evenly</b> – a pot shared equally.</li>
  <li><b>Split by shares</b> – a pot shared by each person's shares. 2 shares gets twice as
    much as 1.</li>
</ul>
<p><b>Memo</b> – a note sent with each payment; <code>{name}</code> fills in each
person&rsquo;s name.</p>
<h2 id="leftover">Leftover sats</h2>
<p>A split always adds up to exactly the pot – no sat is lost or created.</p>
<ul>
  <li><b>Split evenly:</b> everyone gets the pot divided by the number of people, rounded down.
    The few sats left over go one each to the first people in the list. 100 sats for 3 people
    is 34, 33, 33.</li>
  <li><b>Split by shares:</b> everyone gets their share rounded down; the few sats left over go
    one each to those closest to the next sat.</li>
</ul>
<p>Nobody gets more than 1 sat extra, and the same list and pot always give the same result.</p>
<h2 id="import">Importing a CSV</h2>
<p><b>Import CSV</b> fills the rows from a file. Columns it understands: <code>name</code>,
<code>address</code>, <code>amount_sats</code>, <code>shares</code>, <code>memo</code>,
<code>id</code>. A plain list of addresses, one per line, works too. So does pasting a range
copied from a spreadsheet into the rows.</p>
<p>If the file is a payout Kesa built, or one already sent, it opens straight on Review
instead of filling the rows. A payout that was sent, even in part, then carries on where it
stopped: nobody is paid twice.</p>
"""


def _doc_csv() -> str:
    return f"""
<h1>The CSV format</h1>
<p class="lede">A payout file is a plain CSV (a spreadsheet saved as .csv), one row per
payment.</p>
<h2>Columns</h2>
<ul>
  <li><code>name</code> – optional: who the payment is for. Not sent with the payment.</li>
  <li><code>address</code> – the recipient&rsquo;s Lightning address, e.g.
    <code>alice@blink.sv</code>. Required.</li>
  <li><code>amount_sats</code> – how many sats to send, a whole number. Required, unless
    you split a pot on Build payout.</li>
  <li><code>shares</code> – optional: each person&rsquo;s shares, for <b>Split by
    shares</b>.</li>
  <li><code>memo</code> – an optional note, sent exactly as written where the recipient&rsquo;s
    wallet supports it.</li>
  <li><code>id</code> – an optional reference of your own (an employee or invoice number, say)
    for matching results back to your records.</li>
</ul>
<h2>Example</h2>
<pre>{_esc(_CSV_EXAMPLE)}</pre>
<p>Carol&rsquo;s row leaves the optional columns empty.</p>
<p>An address may appear on more than one row; each row is paid once. Kesa flags repeated
addresses so a duplicate is never a surprise.</p>
<p>To import it, see <a href="/docs/build#import">Importing a CSV</a>.</p>
"""


def _doc_safety() -> str:
    return """
<h1>Safety</h1>
<p class="lede">Kesa moves real money, so it is cautious by default.</p>
<h2 id="big">Big payouts: be kind to providers</h2>
<p>Each payment asks the recipient&rsquo;s provider for an invoice. Many are small services
that limit how much one user can ask of them. Send too much at once and they refuse, and
may restrict your account or block your connection, for a while or for good.</p>
<ul>
  <li>For a big payout, set a <b>wait between payments</b> in <a href="/settings">Settings</a>.
    For a very big one, a minute or two, run overnight. Kesa asks the computer not to sleep
    while a payout sends; the screen may still turn off. Closing a laptop&rsquo;s lid can still put
    it to sleep.</li>
  <li>Many people on one provider? Split them over several payouts.</li>
  <li>A provider may refuse to make invoices after many in a short time, whichever wallet
    pays. One that refuses 3 in a row isn&rsquo;t asked again that run: the rest of its rows
    are marked &ldquo;Not tried&rdquo; and nothing is sent to them. Resume later, not
    straight away.</li>
</ul>
<h2>Dry run first, then a deliberate send</h2>
<p>Every payout starts as a dry run that shows who would be paid and how much. Sending is a
separate step: you tick to confirm and enter your password. There is no one-click pay.</p>
<h2>Your password protects your wallet</h2>
<p>Kesa saves your API key or connection string encrypted on this computer. It is unlocked
only when you type your password: to send, to check or settle a held payment, or to change
the wallet or its password. The password is never saved. Without it, Kesa can&rsquo;t send
anything.</p>
<h2 id="buffer">Balance check and fee buffer</h2>
<p>Before the first payment, Kesa checks your balance covers the batch <b>plus</b> the fee
buffer, and sends nothing if it doesn&rsquo;t. By default the buffer is 10 sats per payment
plus 1% of the total. It stays in your wallet to cover routing fees, which can&rsquo;t be known
in advance. Kesa itself charges nothing. You can change both in
<a href="/settings">Settings</a>.</p>
<h2>Held payments are never resent by themselves</h2>
<p>If Kesa can&rsquo;t tell whether a payment went out, it marks it <b>Held</b> and never
sends it again on its own. See <a href="/docs/runs#held">Settling a held row</a>.</p>
<h2 id="browser">Using it in your browser</h2>
<p>If you run Kesa in your web browser (<code>kesa serve</code>) instead of the desktop app:
open it from the link <code>kesa serve</code> prints. It carries a secret made for that
launch, so only you can use the app; keep it to yourself.</p>
<p>Your key never goes to the browser, but browser extensions can read what you type on a
page &ndash; your API key or connection string once, in Settings, and your password each
time you send. Use a browser profile without extensions, or a private window (most browsers
turn extensions off there), and don&rsquo;t let the browser save your password. The desktop
app has its own window, with no extensions.</p>
"""


def _doc_runs() -> str:
    return """
<h1>Runs and statuses</h1>
<p class="lede">What happens after you send: what each status means, and how to finish a
run.</p>
<h2>What each status means</h2>
<ul>
  <li><b>Paid</b> – the payment went through.</li>
  <li><b>Failed</b> – it definitely did not go out (a bad address, no route). Nothing moved;
    a resume tries it again.</li>
  <li><b>Held</b> – Kesa could not confirm the outcome (a timeout, or the app stopped mid-send).
    The money <em>may</em> have moved, so Kesa <b>never resends a held row by itself</b>.</li>
  <li><b>Given up</b> – you gave up on a held row: it is never sent from this payout.</li>
  <li><b>Moved</b> – taken out of this run by <b>Fix failed rows</b>, to be sent in a new
    payout. Never paid by this run.</li>
  <li><b>Not tried</b> – shown as Failed, with a note: the recipient&rsquo;s provider kept
    refusing, so Kesa stopped asking it. Nothing moved; a resume tries it again.</li>
</ul>
<h2 id="held">Settling a held row</h2>
<p>Answer on the report or on Review and send:</p>
<ul>
  <li><b>Check with your wallet</b> (password; no money is sent) &ndash; usually settles it,
    because Kesa records each payment&rsquo;s invoice before sending it. Paid marks the row
    paid; failed marks it failed once its invoice has expired and a day has passed since
    it was sent.</li>
  <li><b>It went out</b> &ndash; marks the row paid. Choose this for a payment still pending
    in your wallet too.</li>
  <li><b>It didn&rsquo;t go out</b> (password) &ndash; the next resume asks your wallet first
    and pays again only if the wallet confirms it didn&rsquo;t go out. If the wallet
    can&rsquo;t confirm, you can wait 30 days after the payment was sent and mark it again
    (a Lightning payment can take that long to finish), or give up on it and pay them in a
    new payout.</li>
  <li><b>Give up on it</b> (password; also offered for a row you marked &ldquo;It
    didn&rsquo;t go out&rdquo;) &ndash; the row is never sent from this payout. A new
    payout to that person is then allowed, unless another run still owes them or holds a
    payment to them. Do this
    only if your wallet shows the payment as neither sent nor pending: if it still goes
    through, paying them again pays them twice. Giving up can&rsquo;t be undone.</li>
</ul>
<p>Where <b>Check with your wallet</b> is offered, the other three are under <b>Answer
yourself</b>.</p>
<h2>Resuming a run</h2>
<p><b>Stop</b> on the live report finishes the payment in progress, then stops. Nothing is
left held.</p>
<p>If a run stops part way, use <b>Resume this run</b> on its report. Paid rows are skipped,
held rows stay held (Kesa asks your wallet about them first), and failed or unsent rows are
sent. You
can also re-import the same file, even re-saved by a spreadsheet.</p>
<p>To pay what a run still owes, resume that run from its report. Don&rsquo;t put those
people in a new payout, or a copy of the same file: they could be paid twice, so Kesa
refuses to send it while that run still owes them or holds their payment. Review says
when people in a new payout were paid by an earlier run.</p>
<p>A row that failed for good (a mistyped address), or one a stopped run never reached, can
be fixed with <b>Fix failed rows</b>:
those rows leave the run (marked <b>Moved</b>) and open as a new payout to
correct and send. Paid and held rows never move, and neither does a row you marked
<b>It didn&rsquo;t go out</b>: resume its own payout, so your wallet is checked first.</p>
<h2>Paying the same people again</h2>
<p>Once every row is paid, Review shows <b>Already paid</b>, and the report and Review offer
<b>Pay these people again</b>: same people, a fresh payout id, reviewed and sent as usual. It is never offered while a row is
unpaid, failed, held, moved or given up: a given-up payment may have gone out.</p>
<h2>The app and the command line</h2>
<p>They share each payout&rsquo;s results (in <code>runs/</code> beside your config), so
either can resume a payout the other started, and both follow the same rules (the dry
run is the command line&rsquo;s Review). While a payout is sending, nothing else can send,
settle or fix it.</p>
"""


def _doc_questions() -> str:
    return """
<h1>Questions</h1>
<h2 id="name">Why the name Kesa?</h2>
<p><i>Kesa</i> is from Igbo <i>k&eacute;s&agrave;</i>, &ldquo;to share out widely&rdquo;, which is what it
does. Say it KEH-sa.</p>
<h2 id="change">How do I change my password?</h2>
<p>Open <a href="/settings">Settings</a> &rarr; <b>Change the password</b>: enter your
current password, then the new one twice. Your key or connection string stays as it is: you
don&rsquo;t enter it again. The app never does this while a payout is sending. On the
command line, <code>kesa key rotate</code> does the same; run it when no payout is
sending.</p>
<h2 id="forgot">I&rsquo;ve forgotten my password. What now?</h2>
<p>Nothing can open the saved key &ndash; that is what keeps
it safe. Close Kesa, delete the key file (<b>Key file</b> in Settings shows where it is:
<code>kesa.key.enc</code>),
open Kesa again and connect with the key or connection string from your wallet. You lose only
the saved copy, never money: your wallet still has it. Your payouts stay.</p>
<h2 id="disconnect">How do I disconnect a wallet?</h2>
<ol>
  <li><b>In your wallet</b>, delete or revoke the connection (an NWC connection, or a Blink
    API key). This is what stops it ever spending again.</li>
  <li><b>In Kesa</b>, open <a href="/settings">Settings</a> &rarr; <b>Remove this
    wallet</b> and enter your password. That deletes the saved copy from this computer, and
    Kesa shows <b>Not connected</b>. Your payouts and their records stay. On the command
    line, <code>kesa key remove</code> does the same.</li>
</ol>
<h2 id="feedback">How do I report a bug or ask for a feature?</h2>
<p>On GitHub: <code>github.com/BitcoinUbuntu/kesa/issues</code> (copy it into your browser),
then choose <b>Bug report</b> or <b>Feature request</b>. Never include an API key,
connection string or password.</p>
<p>Found a security problem? Don&rsquo;t open an issue: report it privately at
<code>github.com/BitcoinUbuntu/kesa/security/advisories/new</code>.</p>
"""


_DOC_BODIES = {
    "about": _doc_about,
    "status": _doc_status,
    "blink": _doc_blink,
    "nwc": _doc_nwc,
    "build": _doc_build,
    "csv": _doc_csv,
    "safety": _doc_safety,
    "runs": _doc_runs,
    "questions": _doc_questions,
}


def render_docs_page(topic: str, prefs: Dict[str, object]) -> str:
    if topic not in _DOC_TOPICS:
        topic = "about"
    sidenav = "".join(
        f'<a href="/docs/{slug}"{_ON_CLASS if slug == topic else ""}>'
        f'{_esc(_DOC_TITLES[slug])}</a>'
        for slug in _DOC_TOPICS)
    content = _DOC_BODIES[topic]()
    body = (f'<div class="docs"><div class="docnav">{sidenav}</div>'
            f'<div class="doc">{content}</div></div>')
    return _shell(f"Docs – {_DOC_TITLES[topic]}", body, active="docs", prefs=prefs)


# --------------------------------------------------------------------------- #
# Import a payout CSV (one of the two ways to build a payout).                 #
# --------------------------------------------------------------------------- #
def payout_lines_to_csv(lines: List[PayoutLine]) -> str:
    """CSV text for builder output (PayoutLine), ids kept if any line has one."""
    return runs_mod.canonical_csv(lines, include_id=any(l.row_id for l in lines))


def payout_rows_to_csv(rows: List[PayoutRow]) -> str:
    """CSV text for imported rows (PayoutRow), ids kept if any row has one."""
    return runs_mod.canonical_csv(rows, include_id=any(r.row_id for r in rows))


_BUILDER_KEYS = ("roster", "mode", "pot", "memo_template", "payout_id")


def _builder_state_from_form(form: Dict[str, List[str]]) -> Optional[Dict[str, str]]:
    """The builder's own input, carried forward as hidden ``b_*`` fields, or None."""
    state = {k: (form.get("b_" + k) or [""])[0] for k in _BUILDER_KEYS}
    return state if state["roster"].strip() else None


def _builder_state_fields(state: Optional[Dict[str, str]]) -> str:
    """Hidden inputs that carry the builder's input to the next screen."""
    if not state:
        return ""
    return (f'<textarea name="b_roster" hidden>{_esc(state.get("roster", ""))}</textarea>'
            + "".join(f'<input type="hidden" name="b_{k}" value="{_esc(state.get(k, ""))}">'
                      for k in ("mode", "pot", "memo_template", "payout_id")
                      if k != "payout_id" or state.get(k)))


def _state_for_rows(rows: List[PayoutRow]) -> Dict[str, str]:
    """Builder input for a payout that has none of its own (an imported or
    re-stamped one): its rows as Set amounts, any payout-id stamp dropped so the
    next build stamps a fresh one."""
    roster = runs_mod.canonical_csv([PayoutRow(address=r.address, amount_sats=r.amount_sats,
                                  memo=r.memo, row_id=unstamp_row_id(r.row_id), name=r.name)
                        for r in rows], include_id=any(r.row_id for r in rows))
    return {"roster": roster, "mode": "payroll", "pot": "", "memo_template": ""}


def _payout_run_id(csv_text: str) -> str:
    """The run id (32-hex hash) the payout ``csv_text`` would be sent under."""
    return runs_mod.run_id_for(runs_mod.results_path_for_payout(Path(DEFAULT_CONFIG_NAME), csv_text)) or ""


def _edit_form(form_id: str, state: Optional[Dict[str, str]],
               rows: Optional[List[PayoutRow]] = None, *,
               source_csv: Optional[str] = None) -> str:
    """A form that re-opens the builder (POST /build, edit=1). Builds nothing.

    With the builder's own input the rows, mode, pot and memo come back as they
    were; for an imported payout its rows come back as Set amounts (any earlier
    payout-id stamp dropped, so the next build stamps a fresh one).

    ``source_csv`` is the payout being edited: its run id rides along, so the
    builder draft is retired if that payout is sent from another page.
    """
    if not state and rows:
        state = _state_for_rows(rows)
    if not state:
        return ""
    roster, mode, pot, memo = (state.get("roster", ""), state.get("mode", "payroll"),
                               state.get("pot", ""), state.get("memo_template", ""))
    return (f'<form method="post" action="/build" id="{_esc(form_id)}">'
            '<input type="hidden" name="edit" value="1">'
            f'<textarea name="roster" hidden>{_esc(roster)}</textarea>'
            f'<input type="hidden" name="mode" value="{_esc(mode)}">'
            f'<input type="hidden" name="pot" value="{_esc(pot)}">'
            f'<input type="hidden" name="memo_template" value="{_esc(memo)}">'
            + (f'<input type="hidden" name="payout_id" value="{_esc(state["payout_id"])}">'
               if _PAYOUT_ID_RE.fullmatch(state.get("payout_id") or "") else "")
            + (f'<input type="hidden" name="from_run" value="{_payout_run_id(source_csv)}">'
               if source_csv else "")
            + '</form>')


# A payroll can have many repeats; the banner names a few, the rows mark them all.
_DUP_LINES = 5


def _dup_banner(lines: List[PayoutLine]) -> str:
    """One amber line per address that appears on more than one row. Paying an
    address twice can be deliberate, so this only ever warns."""
    dups = find_duplicate_addresses(lines)
    if not dups:
        return ""
    shown, more = dups[:_DUP_LINES], len(dups) - _DUP_LINES
    items = "".join(
        f'<p><code>{_esc(d.address)}</code> is on {d.count} rows – '
        f'{d.total_sats:,} sats in total.</p>' for d in shown)
    if more > 0:
        items += (f'<p>And {more:,} more repeated address{"" if more == 1 else "es"}, '
                  'marked &times; in the list.</p>')
    return f'<div class="banner warn">{items}</div>'


def _repeat_counts(addresses: List[str]) -> Dict[str, int]:
    """Lower-cased address -> how many rows pay it, for addresses on 2+ rows."""
    counts: Dict[str, int] = {}
    for a in addresses:
        k = a.strip().lower()
        counts[k] = counts.get(k, 0) + 1
    return {k: n for k, n in counts.items() if n > 1}


def _addr_html(address: str) -> str:
    """An escaped address that may wrap only after its @ and dots (never in
    the middle of a name), for narrow windows."""
    return _esc(address).replace("@", "@<wbr>").replace(".", ".<wbr>")


def _addr_cell(address: str, repeats: Dict[str, int], name: str = "") -> str:
    """The address cell (the person's name above it, when known), with an amber
    ×N on an address that repeats."""
    n = repeats.get(address.strip().lower())
    mark = f' <span class="rep">&times;{n}</span>' if n else ""
    who = f'<div class="who">{_esc(name)}</div>' if name else ""
    return f'<td class="addr">{who}{_addr_html(address)}{mark}</td>'


# The address check's verdict rides from the preview to Review and on to /send
# as JSON {row key: reason} in this field: rows shown as "won't be sent". The
# send excludes exactly those rows (runner ``exclude``), and the Review
# fingerprint covers them, so the send never pays a row Review said it wouldn't.
_CHECKED_FIELD = "checked"
_MAX_REASON_CHARS = 300


def _checked_from_form(form: Dict[str, List[str]], rows: List[PayoutRow]) -> Dict[str, str]:
    """The posted address-check exclusions, limited to this payout's row keys.
    Anything malformed counts as none (Review then shows every row as is)."""
    raw = (form.get(_CHECKED_FIELD) or [""])[0]
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    keys = {r.key() for r in rows}
    return {k: v[:_MAX_REASON_CHARS] for k, v in data.items()
            if isinstance(k, str) and k in keys and isinstance(v, str)}


def _checked_field(exclude: Optional[Dict[str, str]]) -> str:
    if not exclude:
        return ""
    blob = json.dumps(exclude, ensure_ascii=True, sort_keys=True)
    return f'<textarea name="{_CHECKED_FIELD}" hidden>{_esc(blob)}</textarea>'


def _review_form_of(form: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """Only what Review needs from a posted form (the payout, the address check,
    the builder's input) - never the password, the confirm tick or the token."""
    keep = {"payout_csv", _CHECKED_FIELD} | {"b_" + k for k in _BUILDER_KEYS}
    return {k: list(v) for k, v in form.items() if k in keep}


def _check_line(plan: Plan, bad_items, fix: str = "", marked_items=()) -> str:
    """'2 of 3 addresses failed – 750 sats won't be sent.' (or all valid).
    ``marked_items``: failed rows a person marked "It didn't go out": not
    left out (planner.build_plan), since the send checks the wallet first."""
    marked_items = list(marked_items)
    if not bad_items and not marked_items:
        return '<p class="status"><span class="dot on"></span>All addresses valid</p>'
    n_all = len(plan.items)
    lost = sum(it.row.amount_sats for it in bad_items)
    text = (f'{len(bad_items) + len(marked_items)} of {n_all} '
            f'address{"" if n_all == 1 else "es"} failed')
    text += f' – {lost:,} sats won&rsquo;t be sent.' if bad_items else "."
    if marked_items:
        text += (" Rows you marked &ldquo;It didn&rsquo;t go out&rdquo; are checked with "
                 "your wallet first, then looked up again.")
    return (f'<p class="status"><span class="dot bad"></span>{text}'
            f'{(" " + fix) if fix else ""}</p>')


def _rows_from_csv_text(csv_text: str) -> List[PayoutRow]:
    """Validate payout CSV text into rows via the shared reader (raises CsvError)."""
    return parse_payouts(csv_text)


def _read_text_retrying(path: Path) -> Optional[str]:
    """A results file's text, waiting out the runner replacing it; None if it
    still can't be read."""
    for attempt in range(10):
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            time.sleep(0.05 * (attempt + 1))
    return None


def _check_if_new(config_path: str | Path, csv_text: str, rows: List[PayoutRow]) -> None:
    """A payout coming in with no run yet: refuse text it can't use (formula
    cells, hidden characters, look-alike addresses). One that already has a
    run is never refused here: it must still resume."""
    if not runs_mod.results_path_for_payout(config_path, csv_text).exists():
        check_new_rows(rows)


def _held_actions(run_id: str, index: int, *, check: bool = False,
                  wallet: str = "Blink") -> str:
    """The compact wallet-check links for one held row. Each opens a confirm page
    (GET, changes nothing); only its POST can mark the row. ``check`` (the row
    has a recorded payment hash) adds "Check with Blink": the app asks the
    wallet itself."""
    base = f"/resolve/{_esc(run_id)}/{int(index)}"
    # The two answers share their own line, and neither ever splits in two.
    answer = (f'<span class="ans"><a href="{base}?as={held_mod.OUTCOME_SENT}">It went out</a>'
              f'<span class="sep">&middot;</span>'
              f'<a href="{base}?as={held_mod.OUTCOME_NOT_SENT}">It didn&rsquo;t go out</a>'
              f'<span class="sep">&middot;</span>'
              f'<a href="{base}?as={held_mod.OUTCOME_GIVEN_UP}">Give up on it</a>'
              '</span>')
    if check:
        # The wallet's own answer first; answering by hand is the fallback.
        return (f'<span class="act"><a href="/check/{_esc(run_id)}/{int(index)}">'
                f'Check with {_esc(wallet)}</a><details><summary>Answer yourself</summary>'
                f'{answer}</details></span>')
    return f'<span class="act">Checked your wallet? {answer}</span>'



def _give_up_action(run_id: str, index: int) -> str:
    """The Give up link for a row a person marked "It didn't go out" (its
    confirm page, a GET, changes nothing)."""
    return (f'<span class="act"><a href="/resolve/{_esc(run_id)}/{int(index)}'
            f'?as={held_mod.OUTCOME_GIVEN_UP}">Give up on it</a></span>')


def _plan_table(plan: Plan, held_run_id: Optional[str] = None,
                check_rows: Optional[set] = None,
                notes: Optional[Dict[int, str]] = None, wallet: str = "Blink") -> str:
    """The per-row dry-run table, every CSV-derived value HTML-escaped.

    ``held_run_id`` (Review, when this payout has a results file and no run is in
    flight) adds the wallet-check links to each held row; ``check_rows`` the
    "Check with Blink" link to those that have a recorded payment hash.
    ``notes`` (row number -> the results file's note) shows why a ``retry`` row
    failed last time, and where a moved row went."""
    notes = notes or {}
    head = ("<table class=\"plan\"><thead><tr>"
            "<th>#</th><th>Status</th><th class=\"r\">Amount</th><th>Address</th><th>Note</th>"
            "</tr></thead><tbody>")
    body_rows = []
    repeats = _repeat_counts([it.row.address for it in plan.items])
    for i, it in enumerate(plan.items, start=1):
        extra = ""
        if not it.valid:
            tag = status_html("Skipped", "skipped")
            note = it.reason
            rowcls = ' class="bad"'
        elif it.prior_status in TERMINAL_PAID_STATUSES:
            tag = status_html("Paid", "paid")
            note = "already paid – will skip"
            rowcls = ""
        elif it.prior_status in HELD_STATUSES:
            tag = status_html("Held", "unknown")
            note = "check your wallet; never resent"
            rowcls = ""
        elif it.prior_status in (STATUS_FAILED, STATUS_SKIPPED):
            # The report's word for it (sending tries it again).
            tag = (status_html("Failed", "failed") if it.prior_status == STATUS_FAILED
                   else status_html("Skipped", "skipped"))
            note = it.row.memo
            rowcls = ""
            if notes.get(i):        # why it failed last time
                note, extra = "", f'<span class="why">{_esc(notes[i])}</span>'
                if held_run_id and held_mod.can_give_up(it.prior_status, notes[i]):
                    extra += _give_up_action(held_run_id, i)      # marked by you
        elif it.prior_status == STATUS_MOVED:
            tag = status_html("Moved", "skipped")
            note = notes.get(i) or "moved to another payout – not sent here"
            rowcls = ""
        elif it.prior_status == STATUS_GIVEN_UP:
            tag = status_html("Given up", "unknown")
            note = "given up by you – never sent here"
            rowcls = ""
        elif not it.will_pay:
            tag = status_html("Held", "unknown")
            note = f"status “{it.prior_status}” not recognised – not sent"
            rowcls = ""
        else:
            tag = status_html("Pending", "pending")
            note = it.row.memo
            rowcls = ""
        if held_run_id and it.valid and it.prior_status in HELD_STATUSES:
            extra, note = _held_actions(held_run_id, i,
                                        check=bool(check_rows and i in check_rows),
                                        wallet=wallet), ""
        # An empty note shows "–", so an empty memo is visibly empty.
        memo_cell = (f'<td class="memo">{_esc(note)}{extra}</td>' if (note or extra)
                     else '<td class="memo muted">–</td>')
        body_rows.append(
            f"<tr{rowcls}><td class=\"num\">{i}</td><td>{tag}</td>"
            f"<td class=\"num\">{it.row.amount_sats:,}</td>"
            f"{_addr_cell(it.row.address, repeats, it.row.name)}"
            f"{memo_cell}</tr>")
    return head + "".join(body_rows) + "</tbody></table>"


def _preview_summary(plan: Plan, fee_buffer: int, fee_basis: str = "") -> str:
    """Grand total, counts, fee buffer and what the run would need."""
    total = plan.total_to_pay_sats
    required = total + fee_buffer
    lines = [
        # "2 payments", not a bare 2: the count next to the sats is payments
        # (two to one wallet are two payments).
        ('To pay', f'{len(plan.to_pay)} payment{"" if len(plan.to_pay) == 1 else "s"} '
                   f'&middot; <b>{total:,} sats</b>'),
    ]
    if plan.invalid:
        lines.append(('Invalid (skipped)', f'{len(plan.invalid)}'))
    if plan.held:
        lines.append(('Held (not resent)', f'{len(plan.held)}'))
    if plan.moved:
        lines.append(('Moved', f'{len(plan.moved)}'))
    basis = f' ({_esc(fee_basis)})' if fee_basis else ''
    lines.append(('Fee buffer', f'{fee_buffer:,} sats{basis}'))
    lines.append(('Needed', f'{required:,} sats'))
    cells = "".join(f'<div class="lab">{lab}</div><div class="val">{val}</div>'
                    for lab, val in lines)
    fee_note = ('<p class="hint">Fee buffer: kept back for routing fees, which can&rsquo;t '
                'be known in advance. <a href="/settings">Change it</a></p>')
    # Only a warning: the runner's own precheck still decides, and fails closed.
    low = low_buffer_warning_for_plan(fee_buffer, plan)
    low_html = f'<div class="banner warn"><p>{_esc(low)}</p></div>' if low else ''
    return f'<div class="sum">{cells}</div>{fee_note}{low_html}'


def _problems_html(message: str) -> str:
    """An error message as markup: one line as is, several (a CSV with many
    bad rows) as a list, every line escaped."""
    lines = [l for l in str(message).split("\n") if l.strip()]
    if len(lines) <= 1:
        return _esc(message)
    return ('<ul class="probs">' + "".join(f"<li>{_esc(l)}</li>" for l in lines)
            + "</ul>")


def _error_page(message: str, prefs: Optional[Dict[str, object]] = None,
                *, title: str = "Rejected", heading: str = "Could not read that CSV",
                active: str = "build") -> str:
    body = (f"<h1>{_esc(heading)}</h1>"
            f"<div class=\"err\"><b>Rejected.</b> {_problems_html(message)}</div>"
            f"<p class=\"note\"><a href=\"/build\">&larr; Build payout</a> "
            f"&middot; <a href=\"/\">Home</a></p>")
    return _shell(title, body, active=active, prefs=prefs)


def parse_multipart_file(content_type: str, body: bytes) -> Optional[Tuple[str, bytes]]:
    """Extract the first uploaded file from a multipart/form-data body.

    Returns (filename, file_bytes) or None if the body is not multipart or holds
    no file part. Deliberately small: one file field is all the upload page sends.
    """
    ctype, _, rest = (content_type or "").partition(";")
    if ctype.strip().lower() != "multipart/form-data":
        return None
    boundary = None
    for param in rest.split(";"):
        param = param.strip()
        if param.lower().startswith("boundary="):
            boundary = param[len("boundary="):].strip().strip('"')
            break
    if not boundary:
        return None

    delim = b"--" + boundary.encode("latin-1")
    for part in body.split(delim):
        part = part.lstrip(b"\r\n")
        if not part or part.startswith(b"--"):
            continue
        head, sep, data = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        head_text = head.decode("latin-1", "replace")
        if "filename=" not in head_text.lower():
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        m = re.search(r'filename="([^"]*)"', head_text)
        filename = m.group(1) if m else "upload.csv"
        return filename, data
    return None


def multipart_field_value(content_type: str, body: bytes, name: str) -> Optional[str]:
    """Extract a simple (non-file) text field's value from a multipart body.

    Used to read the hidden CSRF token carried by the multipart upload forms.
    Returns the decoded value, or None if there is no such field.
    """
    ctype, _, rest = (content_type or "").partition(";")
    if ctype.strip().lower() != "multipart/form-data":
        return None
    boundary = None
    for param in rest.split(";"):
        param = param.strip()
        if param.lower().startswith("boundary="):
            boundary = param[len("boundary="):].strip().strip('"')
            break
    if not boundary:
        return None

    delim = b"--" + boundary.encode("latin-1")
    for part in body.split(delim):
        part = part.lstrip(b"\r\n")
        if not part or part.startswith(b"--"):
            continue
        head, sep, data = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        head_text = head.decode("latin-1", "replace")
        if "filename=" in head_text.lower():
            continue  # a file part, not a simple field
        m = re.search(r'name="([^"]*)"', head_text)
        if not m or m.group(1) != name:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        return data.decode("utf-8", "replace")
    return None


def handle_upload(content_type: str, body: bytes,
                  prefs: Optional[Dict[str, object]] = None, *,
                  config_path: str | Path, key_file: str | Path,
                  busy_path: Optional[Path] = None) -> Tuple[int, str]:
    """Core import logic, independent of the socket layer (so tests can call it).

    Parse the multipart body, validate the CSV with ``parse_payouts`` and show
    it on Review (the dry run; nothing is sent from there without the tick and
    the password). Returns (status_code, html).
    """
    parsed = parse_multipart_file(content_type, body)
    if parsed is None or not parsed[1]:
        return 400, _error_page("No CSV file was uploaded.", prefs)
    filename, data = parsed

    try:
        csv_text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return 400, _error_page("The file is not valid UTF-8 text.", prefs)
    try:
        rows = _rows_from_csv_text(csv_text)
        _check_if_new(config_path, csv_text, rows)
    except (CsvError, UnicodeDecodeError) as exc:
        return 400, _error_page(str(exc), prefs)

    del rows, filename                       # validated; Review reads it again
    return handle_review({"payout_csv": [csv_text]}, config_path, key_file, prefs,
                         busy_path=busy_path)


def _preview_prior(config_path: Optional[str | Path], csv_text: str,
                   rows: List[PayoutRow], busy_path: Optional[Path]):
    """What the preview shows this payout against, as Review does: its results
    file, or the one run of the same payout re-saved with different bytes.

    Returns (csv_text, rows, prior), or None when this payout is the run sending
    now - its file is never opened while it runs (on Windows a reader can make
    the runner's atomic replace fail mid-batch).
    """
    if config_path is None:
        return csv_text, rows, {}
    try:
        results_file = runs_mod.results_path_for_payout(config_path, csv_text)
    except OSError:
        return csv_text, rows, {}
    if busy_path is not None and Path(results_file) == Path(busy_path):
        return None
    try:
        prior = load_results(results_file)
        if not prior:
            same = _find_same_payout_run(config_path, rows, skip=busy_path)
            if same is not None:
                csv_text, rows = same, _rows_from_csv_text(same)
                prior = load_results(runs_mod.results_path_for_payout(config_path, csv_text))
    except (OSError, UnicodeDecodeError, CsvError) as exc:
        raise _RunUnreadable() from exc
    return csv_text, rows, prior


class _RunUnreadable(Exception):
    """This payout's results file exists but can't be read now."""


_UNREADABLE_RUN = ("This payout has a run whose results file can&rsquo;t be read right now. "
                   "If it&rsquo;s open in another program, close it and try again.")


def _unreadable_run_page(prefs: Optional[Dict[str, object]]) -> str:
    body = f'<h1>Review and send</h1><div class="err">{_UNREADABLE_RUN}</div>'
    return _shell("Review and send", body, active="build", prefs=prefs)


def handle_import_kind(payload: Dict[str, object], config_path: str | Path, *,
                       busy: Optional[Path] = None) -> Tuple[int, Dict[str, object]]:
    """POST /api/import-kind: where the builder's Import CSV sends a file.

    ``open`` = open it as its own payout (Review, POST /upload): a payout
    Kesa built (stamped ids), or any payout that already has a run - so one
    already sent is resumed, never rebuilt into a new payout and paid again.
    Otherwise the file fills the builder rows. Read-only; when unsure (a run
    file that can't be read now, the run sending now) it says open.
    """
    csv_text = str(payload.get("csv") or "")
    try:
        rows = _rows_from_csv_text(csv_text)
    except (CsvError, UnicodeDecodeError, ValueError):
        return 200, {"ok": True, "open": False}     # a roster: the rows take it
    if any(unstamp_row_id(r.row_id or "") != (r.row_id or "") for r in rows):
        return 200, {"ok": True, "open": True}
    try:
        found = _preview_prior(config_path, csv_text, rows, busy)
    except _RunUnreadable:
        return 200, {"ok": True, "open": True}
    return 200, {"ok": True, "open": found is None or bool(found[2])}


# --------------------------------------------------------------------------- #
# Build a payout from a roster (the split builder, behind a form).            #
# --------------------------------------------------------------------------- #
_SPLIT_MODES = ("payroll", "even", "weighted")

def render_build_page(prefs: Optional[Dict[str, object]] = None, *,
                      error: str = "", roster_text: str = "",
                      mode: str = "payroll", pot: str = "",
                      memo_template: str = "", notice: str = "",
                      from_run: str = "", draft_id: str = "",
                      ask: str = "", payout_id: str = "") -> str:
    """The build-a-payout screen: recipient rows + how to pay, fed to the split builder.

    ``notice`` is trusted app markup shown under the heading (the draft line).
    ``from_run`` (an edited payout's run id) rides along for the draft.
    ``draft_id`` is the builder's own draft (its rows are saved there as you
    type, via /api/draft); ``ask`` (plain text) is the "Replace your saved
    payout …?" question when building would replace a different saved draft.
    ``payout_id`` (a payout opened by "Fix failed rows") is the id the build
    stamps, the one the original run's moved rows name.

    The rows are plain inputs; /static/app.js serialises them into the hidden
    ``roster`` CSV on submit, so the server path (``build_payout_from_form`` ->
    ``read_roster`` -> ``build_payout``) is exactly the audited one.
    """
    if not memo_template:
        memo_template = str((prefs or {}).get("memo_template", "") or "")
    if mode not in _SPLIT_MODES:
        mode = "payroll"

    def on(m: str) -> str:
        return ' class="on" aria-pressed="true"' if m == mode else ' aria-pressed="false"'

    err = (f'<div class="err" id="build-err"><b>Could not build that.</b> '
           f'{_problems_html(error)}</div>' if error else "")
    memo_hint = ('<p class="hint"><code>{name}</code> and <code>{date}</code> fill in per '
                 'person.</p>')
    pot_hidden = " hidden" if mode == "payroll" else ""
    shares_hidden = "" if mode == "weighted" else " hidden"
    even_hidden = "" if mode == "even" else " hidden"
    col3 = "Shares" if mode == "weighted" else "Amount (sats)"
    amt_hidden = " hidden" if mode == "even" else ""
    from_run_field = (f'<input type="hidden" name="from_run" value="{from_run}" id="from_run">'
                      if drafts_mod.valid_run_id(from_run) else "")
    if _PAYOUT_ID_RE.fullmatch(payout_id or ""):
        from_run_field += f'<input type="hidden" name="payout_id" value="{_esc(payout_id)}">'
        notice = f'<p class="meta">New payout <code>{_esc(payout_id)}</code></p>' + notice
    own = draft_id if drafts_mod.valid_draft_id(draft_id) else ""
    # Asked before the builder replaces a different saved payout (as you type,
    # or on Build). Filled by the server on a refused Build, else by app.js.
    ask_box = ('<div class="banner warn ask" id="replace-ask"'
               + (' data-then="build">' if ask else ' hidden>')
               + f'<span id="replace-q">{_esc(ask)}</span><span class="acts">'
               '<button class="btn ghost small" type="button" id="replace-yes">Replace</button>'
               '<button class="btn ghost small" type="button" id="replace-no">Cancel</button>'
               '</span></div>')
    start_over = ('<form method="post" action="/draft/discard" id="start-over-form">'
                  f'<input type="hidden" name="draft" id="start-over-draft" value="{own}">'
                  '<input type="hidden" name="back" value="build"></form>')

    body = f"""
<h1>Build a payout</h1>
{notice}
{err}
{ask_box}
{start_over}
<form method="post" action="/build" id="builder">
  <input type="hidden" name="mode" id="mode" value="{_esc(mode)}">
  <input type="hidden" name="draft_id" id="draft_id" value="{own}">
  <input type="hidden" name="replace" id="replace" value="">
  {from_run_field}
  <textarea name="roster" id="roster" hidden>{_esc(roster_text)}</textarea>
  <div class="card">
    <div class="seg" id="seg">
      <button type="button" data-mode="payroll"{on('payroll')}>Set amounts</button>
      <button type="button" data-mode="even"{on('even')}>Split evenly</button>
      <button type="button" data-mode="weighted"{on('weighted')}>Split by shares</button>
    </div>
    <div class="potrow" id="potrow"{pot_hidden}>
      <div class="field"><label for="pot">Pot (sats)</label>
        <input type="text" id="pot" name="pot" class="num" inputmode="numeric"
               autocomplete="off" value="{_esc(pot)}"></div>
    </div>
    <p class="split-hint" id="hint-even"{even_hidden}>Shared equally.
      <a href="/docs/build#leftover" data-help>Leftover sats?</a></p>
    <p class="split-hint" id="hint-shares"{shares_hidden}>Each person gets their share of
      the pot. 2 shares = twice as much as 1. <a href="/docs/build#leftover" data-help>Leftover sats?</a></p>
    <table class="rows">
      <thead><tr><th class="c-num" aria-hidden="true">#</th>
        <th class="c-name">Name<span class="opt">optional</span></th>
        <th>Lightning address</th>
        <th class="c-amt"{amt_hidden}><span id="col3">{col3}</span></th>
        <th></th></tr></thead>
      <tbody id="rows"></tbody>
    </table>
    <div class="actions" style="margin-top:6px">
      <button class="btn ghost small" type="button" id="add-row">+ Add recipient</button>
      <button class="btn ghost small" type="button" id="load-file">Import CSV</button>
      <input type="file" id="roster-file" name="file" form="import-form"
             accept=".csv,.txt,text/csv,text/plain" hidden>
      <button class="btn ghost small" type="submit" form="start-over-form" id="start-over"
        {"" if own else "hidden"}>Start over</button>
    </div>
    <div class="field" style="margin-top:22px">
      <label for="memo_template">Memo<span class="opt">optional</span></label>
      <input type="text" id="memo_template" name="memo_template"
        value="{_esc(memo_template)}" placeholder="e.g. Thanks {{name}}">
      {memo_hint}
    </div>
    <div class="total">
      <p class="sum" id="sum"></p>
      <button class="btn" type="submit">Build payout</button>
    </div>
    <div class="err" id="build-msg" role="alert" hidden></div>
  </div>
</form>
"""
    # A payout file that is (or has) a payout of its own goes here - its
    # preview - outside the builder form (see /api/import-kind).
    body += ('<form method="post" action="/upload" enctype="multipart/form-data" '
             'id="import-form" hidden></form>')
    return _shell("Build payout", body, active="build", prefs=prefs)


def _stamped_csv(lines: List[PayoutLine], payout_id: Optional[str] = None) -> str:
    """Stamp a payout id onto ``lines`` and return canonical payout CSV text.

    Canonical = re-serialised through the payout reader (which strips whitespace,
    as a re-imported file would be), so this text is byte-identical to what
    ``/build/download`` hands back - re-submitting the downloaded file resumes.
    """
    stamped = stamp_payout_id(lines, payout_id or new_payout_id())
    return payout_rows_to_csv(_rows_from_csv_text(payout_lines_to_csv(stamped)))


def restamp_payout(rows: List[PayoutRow], payout_id: Optional[str] = None) -> str:
    """A NEW payout from an existing one: same recipients, amounts and memos, a
    fresh payout id on every row (replacing any earlier stamp). Its text differs,
    so it is a new job with its own results file; nothing about it is special
    after this - it goes through the normal Review -> send."""
    lines = [PayoutLine(address=r.address, amount_sats=r.amount_sats, memo=r.memo,
                        row_id=unstamp_row_id(r.row_id), name=r.name) for r in rows]
    return _stamped_csv(lines, payout_id)


def build_payout_from_form(form: Dict[str, List[str]],
                           prefs: Optional[Dict[str, object]] = None,
                           *, date: Optional[str] = None,
                           payout_id: Optional[str] = None
                           ) -> Tuple[List[PayoutLine], str]:
    """Run the split builder from the form. Returns (lines, csv_text).

    Raises SplitError (bad roster / impossible split) or CsvError. The mode is the
    user's explicit choice: 'even' ignores any weight column so the split is truly
    even; 'weighted' requires one; 'payroll' uses each row's own amount_sats.

    Every build is stamped with a fresh payout id (``payout_id`` overrides it, for
    tests) in each row's ``id``, so two builds of the same roster are distinct
    jobs. The returned CSV text is canonical (see ``_stamped_csv``).
    """
    def first(key: str, default: str = "") -> str:
        vals = form.get(key)
        return vals[0] if vals else default

    roster_text = first("roster", "")
    if not roster_text.strip():
        raise SplitError("Paste a roster (or load a file) first.")
    mode = first("mode", "payroll").strip().lower()
    if mode not in _SPLIT_MODES:
        raise SplitError(f"Unknown split mode {mode!r}.")

    memo_raw = first("memo_template", "")
    memo_template = memo_raw if memo_raw.strip() else None
    if payout_id is None and _PAYOUT_ID_RE.fullmatch(first("payout_id", "").strip()):
        # A payout opened by "Fix failed rows" keeps the id its moved rows name.
        payout_id = first("payout_id", "").strip()

    fd, tmp = tempfile.mkstemp(suffix=".csv")
    try:
        os.write(fd, roster_text.encode("utf-8"))
        os.close(fd)
        roster = read_roster(tmp)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    # A format check only (no network): a typo like "sipho at wallet" or a
    # missing ".com" is caught here, not at Check addresses or the send.
    bad = [f"Row {r.line_no}: {r.address!r} isn't a Lightning address."
           for r in roster if not plausible_address(r.address)]
    if bad:
        raise SplitError("\n".join(problem_lines(bad)))

    if mode == "payroll":
        lines = build_payout(roster, pot=None, memo_template=memo_template, date=date)
    else:
        pot = parse_sats(first("pot", ""))
        if pot is None:
            raise SplitError("Enter a pot (a whole number of sats) for an even or "
                             "weighted split.")
        if mode == "even":
            # Honour the explicit choice: an even split ignores any weight column.
            for r in roster:
                r.weight = None
        else:  # weighted
            if not any(r.weight is not None for r in roster):
                raise SplitError("A weighted split needs a shares/weight column on every "
                                 "roster row. Add one, or choose an even split.")
        lines = build_payout(roster, pot=pot, memo_template=memo_template, date=date)

    csv_text = _stamped_csv(lines, payout_id)
    # Re-derive the lines from the canonical text, so what the result page shows
    # (e.g. a whitespace-trimmed memo) is exactly what the file holds.
    rows = _rows_from_csv_text(csv_text)
    lines = [PayoutLine(address=r.address, amount_sats=r.amount_sats, memo=r.memo,
                        row_id=r.row_id, name=r.name) for r in rows]
    return lines, csv_text


# --------------------------------------------------------------------------- #
# Drafts: the payout being built survives leaving the page. NOT a send path:   #
# continuing a draft lands on Review or the builder, and from Review only     #
# the tick + password send. Storage: kesa/drafts.py.                           #
# --------------------------------------------------------------------------- #
def _draft_run_path(config_path: str | Path,
                    draft: "drafts_mod.Draft") -> Optional[Path]:
    """The results file the draft's payout would be (or was) sent under: its
    own payout, or for an Edit draft the payout it was edited from."""
    if draft.payout_csv is not None:
        return runs_mod.results_path_for_payout(config_path, draft.payout_csv)
    if draft.from_run:
        return runs_mod.results_path_for_run_id(config_path, draft.from_run)
    return None


def _draft_sent_check(config_path: str | Path):
    """A draft is retired once its payout has a results file (a run started).
    Only the file's existence is checked; it is never opened."""
    def is_sent(draft: "drafts_mod.Draft") -> bool:
        path = _draft_run_path(config_path, draft)
        return path is not None and path.exists()
    return is_sent


def save_draft_quietly(config_path: str | Path, *, step: str,
                       builder: Optional[Dict[str, str]] = None,
                       payout_csv: Optional[str] = None,
                       draft_id: Optional[str] = None,
                       from_run: Optional[str] = None) -> Optional["drafts_mod.Draft"]:
    """Save the current draft; a failure only means no draft (never a page error).

    A built draft is keyed by its payout id; the builder's input gets a fresh id
    (the next build stamps its own payout id anyway)."""
    if draft_id is None and payout_csv is not None:
        try:
            draft_id = payout_id_of([r.row_id for r in _rows_from_csv_text(payout_csv)])
        except (CsvError, UnicodeDecodeError):
            return None
    try:
        return drafts_mod.save_draft(config_path, draft_id=draft_id or new_payout_id(),
                                     step=step, builder=builder, payout_csv=payout_csv,
                                     from_run=from_run)
    except drafts_mod.DraftError:
        return None


def _draft_summary(draft: "drafts_mod.Draft") -> Tuple[Optional[str], Optional[int], int]:
    """(payout id, recipients, sats) for the draft line; recipients is None when
    the builder's input does not build (yet)."""
    try:
        if draft.step == drafts_mod.STEP_BUILT:
            rows = _rows_from_csv_text(draft.payout_csv or "")
            return (payout_id_of([r.row_id for r in rows]), len(rows),
                    sum(r.amount_sats for r in rows))
        lines, _ = build_payout_from_form(
            {k: [v] for k, v in (draft.builder or {}).items()}, {})
        return None, len(lines), sum(l.amount_sats for l in lines)
    except Exception:
        return None, None, 0


def _busy_payout(draft: "drafts_mod.Draft", config_path: str | Path,
                 busy: Optional[Path]) -> bool:
    """True while this draft's payout is the run in flight (its results file may
    not exist yet): it is not offered for continuing meanwhile."""
    path = _draft_run_path(config_path, draft) if busy is not None else None
    return path is not None and Path(path) == Path(busy)


def current_draft_notice(config_path: str | Path, *, back: str = "build",
                         busy: Optional[Path] = None) -> str:
    """The one-line "Continue your payout" with Continue / Discard, or ""."""
    draft = drafts_mod.current_draft(config_path,
                                     is_sent=_draft_sent_check(config_path))
    if draft is None or _busy_payout(draft, config_path, busy):
        return ""
    pid, n, total = _draft_summary(draft)
    what = f" <code>{_esc(pid)}</code>" if pid else ""
    nums = (f" ({n:,} recipient{'' if n == 1 else 's'}, {total:,} sats)"
            if n else "")
    did = _esc(draft.draft_id)
    # Ghost, not amber: the page keeps one main button (Build payout / New payout).
    return (f'<div class="banner draft"><span>Continue your payout{what}{nums}</span>'
            '<span class="acts">'
            f'<a class="btn ghost small" href="/build?draft={did}">Continue</a>'
            '<form method="post" action="/draft/discard">'
            f'<input type="hidden" name="draft" value="{did}">'
            f'<input type="hidden" name="back" value="{"home" if back == "home" else "build"}">'
            '<button class="btn ghost small" type="submit">Discard</button></form>'
            '</span></div>')


def draft_review_url(config_path: str | Path, draft_id: str,
                     busy: Optional[Path] = None) -> Optional[str]:
    """``/build?draft=<id>`` when that address would show this built payout on
    Review exactly as building it does: a draft never sent and not sending now
    (the same tests ``render_draft_continue`` makes). Else None: a payout with
    a run shows its resume / "sending now" Review only when posted to, so the
    caller shows that page directly instead of redirecting to an empty builder."""
    draft = drafts_mod.load_draft(config_path, draft_id,
                                  is_sent=_draft_sent_check(config_path))
    if (draft is None or draft.step != drafts_mod.STEP_BUILT
            or _busy_payout(draft, config_path, busy)):
        return None
    return "/build?draft=" + urllib.parse.quote(draft.draft_id, safe="")


def render_draft_continue(config_path: str | Path, draft_id: str,
                          prefs: Optional[Dict[str, object]] = None, *,
                          busy: Optional[Path] = None,
                          key_file: Optional[str | Path] = None) -> str:
    """Continue a draft: its built payout (the SAME csv text, byte for byte) on
    Review, or the builder with its rows. A missing, sent or unreadable draft
    falls back to the plain builder."""
    draft = drafts_mod.load_draft(config_path, draft_id,
                                  is_sent=_draft_sent_check(config_path))
    if draft is not None and _busy_payout(draft, config_path, busy):
        draft = None
    if draft is None:
        return render_build_page(prefs, notice=current_draft_notice(
            config_path, busy=busy))
    if draft.step == drafts_mod.STEP_BUILT:
        csv_text = draft.payout_csv or ""
        try:
            rows = _rows_from_csv_text(csv_text)
        except (CsvError, UnicodeDecodeError):
            return render_build_page(prefs, error="That draft could not be read.")
        return _review_of_built(csv_text, config_path, key_file, prefs,
                                draft.builder or _state_for_rows(rows), busy)
    b = draft.builder or {}
    return render_build_page(prefs, roster_text=b.get("roster", ""),
                             mode=b.get("mode") or "payroll", pot=b.get("pot", ""),
                             memo_template=b.get("memo_template", ""),
                             from_run=draft.from_run or "", draft_id=draft.draft_id,
                             payout_id=b.get("payout_id", ""))


def render_build_entry(config_path: str | Path,
                       prefs: Optional[Dict[str, object]] = None, *,
                       busy: Optional[Path] = None) -> str:
    """GET /build: rows typed earlier (a builder draft) come straight back, so
    following a link or a nav tab mid-way loses nothing. A BUILT draft is a
    finished payout: it stays a "Continue your payout" line over a fresh builder."""
    draft = drafts_mod.current_draft(config_path, is_sent=_draft_sent_check(config_path))
    if (draft is not None and draft.step == drafts_mod.STEP_BUILDER
            and not _busy_payout(draft, config_path, busy)):
        return render_draft_continue(config_path, draft.draft_id, prefs, busy=busy)
    return render_build_page(prefs, notice=current_draft_notice(config_path, busy=busy))


def _replaceable(config_path: str | Path, own_id: str, *,
                  busy: Optional[Path] = None) -> Tuple[str, set]:
    """(question, ids a save may replace without asking). The question is ""
    when nothing else is saved, the saved draft is the builder's own, or it is
    the payout now being sent (hidden while it runs)."""
    draft = drafts_mod.current_draft(config_path, is_sent=_draft_sent_check(config_path))
    if draft is None:
        return "", {own_id}
    if draft.draft_id == own_id or _busy_payout(draft, config_path, busy):
        return "", {own_id, draft.draft_id}
    return _ask_text(draft), {own_id}


def replace_ask(config_path: str | Path, own_id: str, *,
                busy: Optional[Path] = None) -> str:
    """The question to ask before the builder replaces a DIFFERENT saved draft
    ("Replace your saved payout p-… (3 recipients, 1,750 sats)?"), or "" when
    there is nothing else saved (or the saved draft is the builder's own)."""
    return _replaceable(config_path, own_id, busy=busy)[0]


def _ask_text(draft: "drafts_mod.Draft") -> str:
    pid, n, total = _draft_summary(draft)
    what = f" {pid}" if pid else ""
    nums = (f" ({n:,} recipient{'' if n == 1 else 's'}, {total:,} sats)" if n else "")
    return f"Replace your saved payout{what}{nums}?"


def handle_draft_autosave(payload: Dict[str, object], config_path: str | Path, *,
                          busy: Optional[Path] = None) -> Tuple[int, dict]:
    """POST /api/draft: keep the builder's rows as the current draft while typing.

    Saves ONLY the whitelisted builder fields (rows, mode, pot, memo) as a
    builder-step draft: it builds nothing and can never send. A different saved
    draft is never replaced silently: without ``replace: true`` the answer is
    ``{"ok": false, "ask": "Replace your saved payout …?"}``. Empty rows remove
    the builder's own draft (nothing left to keep).
    """
    fields = {k: payload.get(k, "") for k in drafts_mod.BUILDER_KEYS}
    if not all(isinstance(v, str) for v in fields.values()):
        return 400, {"ok": False, "error": "Invalid request body."}
    if fields["mode"] not in _SPLIT_MODES:
        fields["mode"] = "payroll"
    if not _PAYOUT_ID_RE.fullmatch(fields.get("payout_id") or ""):
        fields["payout_id"] = ""      # only a "Fix failed rows" payout carries one
    own = payload.get("draft_id")
    own = own if drafts_mod.valid_draft_id(own) else ""
    from_run = payload.get("from_run")
    from_run = from_run if drafts_mod.valid_run_id(from_run) else None
    replace = payload.get("replace") is True
    if not fields["roster"].strip():
        if own:
            drafts_mod.discard_draft(config_path, own)
        return 200, {"ok": True, "draft_id": ""}
    # This page's own draft is gone (built, discarded, or its payout sent):
    # never bring it back, and never ask about replacing on its behalf.
    if own and drafts_mod.load_draft(config_path, own,
                                     is_sent=_draft_sent_check(config_path)) is None:
        return 200, {"ok": False, "gone": True}
    ask, may_replace = _replaceable(config_path, own, busy=busy)
    if ask and not replace:
        return 200, {"ok": False, "ask": ask}
    try:
        # The check above and the write are one step under the drafts lock: a
        # payout built (or a draft saved by another tab) in between is never
        # replaced silently. A draft id that is gone (built, discarded, or its
        # payout sent) is never brought back: that page starts over.
        saved = drafts_mod.save_draft(
            config_path, draft_id=own or new_payout_id(), step=drafts_mod.STEP_BUILDER,
            builder=fields, from_run=from_run,
            may_replace=None if replace else may_replace, must_exist=bool(own))
    except drafts_mod.DraftConflict:
        if own and not drafts_mod.load_draft(config_path, own):
            return 200, {"ok": False, "gone": True}
        ask = replace_ask(config_path, own, busy=busy)
        return 200, ({"ok": False, "ask": ask} if ask
                     else {"ok": False, "error": "Could not save the draft."})
    except drafts_mod.DraftError:
        return 200, {"ok": False, "error": "Could not save the draft."}
    return 200, {"ok": True, "draft_id": saved.draft_id}


def app_key_file(config_path: str | Path, fallback: Optional[Path] = None) -> Path:
    """The key file the app uses: the one rule every command follows
    (KESA_KEY_FILE, else key_file in kesa.toml, else beside it), so Settings
    never changes a different file from the one a send unlocks. When kesa.toml
    can't be read (the app still opens): ``fallback``, the last one found, else
    KESA_KEY_FILE or the file beside it."""
    try:
        return settings_key_file(config_path)
    except ConfigError:
        if fallback is not None:
            return fallback
        return configured_key_file({}, str(config_path))


def _review_of_built(csv_text: str, config_path: str | Path,
                     key_file: Optional[str | Path], prefs: Optional[Dict[str, object]],
                     state: Optional[Dict[str, str]], busy: Optional[Path]) -> str:
    """A just-built payout (or a built draft) on Review, its builder input
    carried along so Edit brings the rows back as they were."""
    form: Dict[str, List[str]] = {"payout_csv": [csv_text]}
    for k, v in (state or {}).items():
        form["b_" + k] = [v or ""]
    if key_file is None:
        key_file = app_key_file(config_path)
    return handle_review(form, config_path, key_file, prefs, busy_path=busy)[1]


def handle_build(form: Dict[str, List[str]], config_path: str | Path,
                 prefs: Optional[Dict[str, object]] = None, *,
                 busy: Optional[Path] = None,
                 key_file: Optional[str | Path] = None,
                 built_url: Optional[List[str]] = None) -> str:
    """POST /build: Edit (back to the builder), or build the payout.

    ``built_url``: when given, a successful build whose draft was saved appends
    that draft's Review address to it, for the route to redirect to.

    Builds nothing over a DIFFERENT saved draft without asking: the builder
    comes back with its rows and "Replace your saved payout …?" until the
    form says ``replace=1`` (or the saved draft is the builder's own)."""
    def first(k: str) -> str:
        v = form.get(k)
        return v[0] if v else ""
    state = {k: first(k) for k in drafts_mod.BUILDER_KEYS}
    from_run = first("from_run")
    own = first("draft_id") if drafts_mod.valid_draft_id(first("draft_id")) else ""

    def builder(**kw) -> str:
        return render_build_page(prefs, roster_text=first("roster"),
                                 mode=first("mode") or "payroll", pot=first("pot"),
                                 memo_template=first("memo_template"),
                                 from_run=from_run, payout_id=first("payout_id"), **kw)

    if first("edit"):
        # Back to the builder with the rows, mode, pot and memo as they were.
        # Builds nothing; the input is kept as the draft.
        saved = save_draft_quietly(config_path, step=drafts_mod.STEP_BUILDER,
                                   builder=state, from_run=from_run)
        return builder(draft_id=saved.draft_id if saved else "")
    if first("replace") != "1":
        ask = replace_ask(config_path, own, busy=busy)
        if ask:
            return builder(draft_id=own, ask=ask)
    try:
        lines, csv_text = build_payout_from_form(form, prefs)
    except (SplitError, CsvError) as exc:
        saved = save_draft_quietly(config_path, step=drafts_mod.STEP_BUILDER,
                                   builder=state, draft_id=own or None,
                                   from_run=from_run)
        return builder(error=str(exc), draft_id=saved.draft_id if saved else "")
    # The built payout (exact text) + its input become the draft.
    saved = save_draft_quietly(config_path, step=drafts_mod.STEP_BUILT,
                               builder=state, payout_csv=csv_text)
    del lines
    url = draft_review_url(config_path, saved.draft_id, busy) if saved is not None else None
    if url and built_url is not None:
        # The route sends the browser to this draft's own Review (a GET), so a
        # reload shows Review again instead of resending the form.
        built_url.append(url)
    return _review_of_built(csv_text, config_path, key_file, prefs, state, busy)


def handle_draft_discard(form: Dict[str, List[str]], config_path: str | Path) -> str:
    """Delete the named draft; returns where to go next (Home or the builder)."""
    drafts_mod.discard_draft(config_path, (form.get("draft") or [""])[0])
    return "/" if (form.get("back") or [""])[0] == "home" else "/build"


# --------------------------------------------------------------------------- #
# Runs: every run in runs/, newest first. READ-ONLY; the in-flight run's file  #
# is never opened (kesa/history.py).                                          #
# --------------------------------------------------------------------------- #
_RUN_STATUS_TAGS = {
    history.COMPLETE: ("Complete", "paid"),
    history.STOPPED: ("Stopped", "hold"),
    history.LIVE: ("Sending", "pay"),
    history.UNREADABLE: ("Unreadable", ""),
}


def _run_status_html(r: "history.RunEntry") -> str:
    """How a run ended, one colour rule everywhere: paid green, held amber,
    failed red. Held and failed are both counted ("2 held · 1 failed")."""
    tags = []
    if r.status in _RUN_STATUS_TAGS:
        label, cls = _RUN_STATUS_TAGS[r.status]
        tags.append(f'<span class="tag {cls}">{_esc(label)}</span>')
    if r.status not in (history.LIVE, history.UNREADABLE):
        if r.held:
            tags.append(f'<span class="tag hold">{r.held:,} held</span>')
        if r.failed:
            tags.append(f'<span class="tag bad">{r.failed:,} failed</span>')
        if r.status == history.SKIPPED:
            tags.append(f'<span class="tag hold">{r.count:,} skipped</span>')
    return '<span class="tags">' + "".join(tags) + "</span>"


def runs_needing_attention(config_path: str | Path, *,
                           busy: Optional[Path] = None) -> List["history.RunEntry"]:
    """Finished runs with held or failed rows (or rows never tried), newest first."""
    try:
        return [r for r in history.list_runs(runs_mod.runs_dir(config_path), busy=busy)
                if r.needs_attention]
    except Exception:
        return []


def attention_line(config_path: str | Path, *, busy: Optional[Path] = None) -> str:
    """Home's one line when any run needs attention, linking straight to it."""
    runs = runs_needing_attention(config_path, busy=busy)
    if not runs:
        return ""
    n = len(runs)
    href = f"/report/{_esc(runs[0].run_id)}" if n == 1 else "/runs"
    return (f'<div class="banner warn attn"><span>{n:,} run{"" if n == 1 else "s"} '
            f'need{"s" if n == 1 else ""} attention</span>'
            f'<a href="{href}">Open &rarr;</a></div>')


# The Runs tab's count, cached on the runs folder's file names, sizes and
# times: a page (or a live report's update every 2 s) re-reads the runs only
# when one changed. The run sending now is never read (history.list_runs).
_ATTENTION_LOCK = threading.Lock()
# key -> (count, retry_at): retry_at is None when every file was read, else the
# monotonic time after which an unreadable file is asked again.
_ATTENTION_CACHE: Dict[tuple, Tuple[int, Optional[float]]] = {}
_ATTENTION_RETRY_SECONDS = 5.0


def attention_count(config_path: str | Path, *, busy: Optional[Path] = None) -> int:
    """How many runs need attention - Home's rule (``runs_needing_attention``)."""
    folder = runs_mod.runs_dir(config_path)
    busy_name = Path(busy).name if busy is not None else None
    try:
        sig = []
        for e in os.scandir(folder):
            if history.RUN_FILE_RE.fullmatch(e.name) and e.name != busy_name:
                st = e.stat()
                sig.append((e.name, st.st_mtime_ns, st.st_size))
    except OSError:
        return 0
    key = (str(folder), busy_name, tuple(sorted(sig)))
    now = time.monotonic()
    with _ATTENTION_LOCK:
        hit = _ATTENTION_CACHE.get(key)
        if hit is not None and (hit[1] is None or now < hit[1]):
            return hit[0]
    try:
        found = history.list_runs(folder, busy=busy)
    except Exception:
        return 0
    n = sum(1 for r in found if r.needs_attention)
    # Any change to a file (size or time) is a new key. A file that couldn't be
    # read is asked again after a short while, not on every page: one that
    # stays unreadable (corrupt, too big) must not re-read the folder each time.
    unreadable = any(r.status == history.UNREADABLE for r in found)
    with _ATTENTION_LOCK:
        _ATTENTION_CACHE.clear()
        _ATTENTION_CACHE[key] = (n, now + _ATTENTION_RETRY_SECONDS if unreadable else None)
    return n


_RUNS_TAB_RE = re.compile(r'(<nav class="nav">.*?<a href="/runs"[^>]*>Runs)(</a>)', re.S)


def with_runs_badge(page: str, n: int) -> str:
    """The nav's Runs tab with a small count when ``n`` runs need attention."""
    if n <= 0:
        return page
    badge = (f'<span class="nb"><span class="sr">, </span>{n:,}<span class="sr"> need'
             f'{"s" if n == 1 else ""} attention</span></span>')
    return _RUNS_TAB_RE.sub(lambda m: m.group(1) + badge + m.group(2), page, count=1)


def _run_when(when: Optional[datetime]) -> str:
    if when is None:
        return "–"
    return timefmt.day_time(when)


def render_runs_page(config_path: str | Path, prefs: Optional[Dict[str, object]] = None,
                     *, busy: Optional[Path] = None, running: bool = False) -> str:
    """The Runs list: date paid (or last written), payout, paid / total, sats,
    how it ended, with its report and results CSV."""
    runs = history.list_runs(runs_mod.runs_dir(config_path), busy=busy)
    banner = ('<div class="banner">A run is in progress &middot; '
              '<a href="/report">View it</a></div>' if running else "")
    if not runs:
        body = (f'<h1>Runs</h1>{banner}<p class="lede">No runs yet. '
                '<a href="/build">Build a payout</a>.</p>')
        return _shell("Runs", body, active="report", prefs=prefs)
    rows = []
    for r in runs:
        tag = _run_status_html(r)
        # A run without a payout id (e.g. kesa pay on a CSV of its own) is
        # named by its run id's first 12 characters, as its report is - never
        # the file name.
        name = r.payout_id or f"Payout {r.run_id[:12]}"
        rid = _esc(r.run_id)
        if r.status == history.LIVE:
            payout = f'<a href="/report">{_esc(name)}</a>'
        elif r.status == history.UNREADABLE:
            payout = _esc(name)
        else:
            payout = f'<a href="/report/{rid}">{_esc(name)}</a>'
        counted = r.status not in (history.LIVE, history.UNREADABLE)
        paid = f"{r.paid:,} / {r.total:,}" if counted else "–"
        sats = ((f"{r.total_sats:,}" if r.sent_sats == r.total_sats
                 else f"{r.sent_sats:,} / {r.total_sats:,}") if counted else "–")
        csv_link = ("" if r.status == history.LIVE
                    else f'<a href="/results/{rid}.csv">CSV</a>')
        when_cls = "when" if r.paid_date else "when muted"
        # Status first: it is the column that says whether anything is left to do.
        rows.append(f'<tr><td class="nw st">{tag}</td>'
                    f'<td class="{when_cls}">{_run_when(r.when)}</td>'
                    f'<td class="run">{payout}</td>'
                    f'<td class="num" data-l="Paid">{paid}</td>'
                    f'<td class="num" data-l="Sats">{sats}</td>'
                    f'<td class="nw">{csv_link}</td></tr>')
    table = ('<table class="plan stack runs"><thead><tr><th>Status</th>'
             f'<th>Date ({timefmt.zone()})</th>'
             '<th>Payout</th><th class="r">Paid</th><th class="r">Sats</th><th></th>'
             f'</tr></thead><tbody>{"".join(rows)}</tbody></table>')
    body = f'<h1>Runs</h1>{banner}<div class="card hscroll">{table}</div>'
    return _shell("Runs", body, active="report", prefs=prefs)


# --------------------------------------------------------------------------- #
# Review and send (the money path).                                          #
# --------------------------------------------------------------------------- #
def _send_error_page(message: str, prefs: Optional[Dict[str, object]] = None, *,
                     review_csv: str = "") -> str:
    """A clear 'nothing was sent' page for any refusal on the send path.
    ``review_csv`` adds a "Review again" button (a POST to the read-only Review)."""
    again = ""
    if review_csv:
        again = ('<form method="post" action="/review">'
                 f'<textarea name="payout_csv" hidden>{_esc(review_csv)}</textarea>'
                 '<div class="actions"><button class="btn" type="submit">Review again'
                 '</button></div></form>')
    body = (
        '<h1>Send not started</h1>'
        f'<div class="err"><b>Nothing was sent.</b> {_esc(message)}</div>'
        f'{again}'
        '<p class="note"><a href="/build">&larr; Build a payout</a> &middot; '
        '<a href="/">Home</a></p>')
    return _shell("Send not started", body, active="build", prefs=prefs)


def _refusal_box(message: str) -> str:
    """The red box for a refused send: the reason, then "Nothing was sent."
    once. A mention of Settings becomes a link to it."""
    text = _esc(message).replace("Settings", '<a href="/settings">Settings</a>', 1)
    return f'<div class="err">{text} <b>Nothing was sent.</b></div>'


def _report_link(run_id: Optional[str]) -> str:
    if not run_id:
        return ""
    return f' &middot; <a href="/report/{_esc(run_id)}">View report</a>'


def render_review_page(csv_text: str, plan: Plan, *, fee_buffer: int,
                       fee_basis: str = "",
                       key_exists: bool, wallet_id: str = "", backend: str = "blink",
                       prefs: Optional[Dict[str, object]] = None,
                       has_prior: bool = False, complete: bool = False,
                       sent_label: str = "", run_id: Optional[str] = None,
                       repeat_of: Optional[Dict[str, object]] = None,
                       run_in_flight: bool = False,
                       builder_state: Optional[Dict[str, str]] = None,
                       checked: bool = False, check_failed: bool = False,
                       review_state: str = "",
                       check_rows: Optional[set] = None,
                       exclude: Optional[Dict[str, str]] = None,
                       movable_rows: Optional[bool] = None,
                       notes: Optional[Dict[int, str]] = None,
                       error: str = "", blocked: str = "",
                       repeat_state: str = "") -> str:
    """The deliberate review-and-confirm screen: the last stop before money moves.

    ``exclude`` (the address check's verdict, row key -> reason) shows those rows
    as invalid and won't-be-sent, and rides along to /send, which excludes them.
    ``notes`` (row number -> results-file note): why a retry row failed last
    time. ``error`` is a refused send, shown in the red box with the payout
    still here ("Nothing was sent." is added once).

    ``review_state`` (``planner.review_fingerprint`` of what this page shows)
    rides along with the send; /send refuses if the payout changed since.
    ``check_rows`` (row numbers of held rows with a recorded payment hash) adds
    "Check with Blink" to those rows.

    Shows the final plan (per row), per-address totals, grand total, the fee
    buffer and what the run needs, then - only when a wallet is connected - the
    confirm form: an explicit confirm checkbox plus the password that unlocks the
    key. There is no one-click pay; sending needs the tick AND the password, and
    the runner still does its own fail-closed balance precheck at send time.

    With nothing left to send there is NO confirm form. A fully paid payout
    (``complete``) says "Already paid" with a report link and offers "Pay these
    people again" - a POST to Review that stamps a fresh payout id (a new
    CSV, a new job, reviewed like any other). It is not a send path.

    Review is also the dry run: Check addresses (``checked`` once done; a
    lookup that could not run is ``check_failed``), Edit while nothing of the
    payout was sent, and Download CSV - all read-only.
    """
    esc_csv = _esc(csv_text)
    n_pay = len(plan.to_pay)
    total = plan.total_to_pay_sats
    required = total + fee_buffer
    exclude = exclude or {}

    # A failed row can be fixed safely as a new payout ("Fix failed rows").
    # ``movable_rows`` (from the results file) leaves out rows a person marked
    # "It didn't go out" (held.movable); without it, the plan's statuses.
    fixable = bool(has_prior and run_id and not run_in_flight and (
        movable_rows if movable_rows is not None
        else any(it.prior_status in MOVABLE_STATUSES for it in plan.items)))
    fix_link = (f' &middot; <a href="/fix/{_esc(run_id)}">Fix failed rows</a>'
                if fixable else "")

    held_note = ""
    if n_pay and (plan.already_paid or plan.held or fixable):
        bits = []
        if plan.already_paid:
            bits.append(f"{len(plan.already_paid)} paid")
        if plan.held:
            bits.append(f"{len(plan.held)} held – not resent")
        held_note = ('<div class="banner"><b>Resuming</b>'
                     + (" &middot; " + ", ".join(_esc(b) for b in bits) if bits else "")
                     + _report_link(run_id) + fix_link + '</div>')

    repeat_note = ""
    kind = repeat_of["kind"] if repeat_of else None
    if kind is not None:
        resume = ""
        if kind == "unfinished" and repeat_of["resume_csv"]:
            resume = ('<form method="post" action="/review">'
                      f'<textarea name="payout_csv" hidden>{_esc(repeat_of["resume_csv"])}'
                      '</textarea><div class="actions"><button class="btn" type="submit">'
                      'Resume that run</button></div></form>')
        cls = ("err" if runs_mod.repeat_blocks(repeat_of) or repeat_of.get("held")
               or repeat_of.get("given_up") else "banner")
        repeat_note = (f'<div class="{cls}">{_esc(runs_mod.repeat_words(repeat_of))}'
                       f'{_report_link(repeat_of["run_id"])}{resume}</div>')

    new_job_note = ""
    if n_pay and (plan.already_paid or plan.held):
        # Only where it applies: some of this payout went out (or may have).
        new_job_note = ('<p class="note">An edited CSV is a new payout and can pay '
                        'people twice.</p>')

    refusal = _refusal_box(error) if error else ""

    if complete:
        if plan.given_up:
            # Done, but not all paid: say so, never "Already paid".
            done = f"{len(plan.already_paid)} paid, {len(plan.given_up)} given up"
            held_note = (f'<div class="banner"><b>Done</b> {_esc(done)} &middot; '
                         f'{_esc(sent_label)}{_report_link(run_id)}</div>')
        else:
            held_note = (f'<div class="banner good"><b>Already paid</b> {_esc(sent_label)}'
                         f'{_report_link(run_id)}</div>')
        # Quiet, as on the report: a paid payout's highlighted button must
        # never be paying everyone again.
        confirm_card = (
            '<form method="post" action="/review">'
            f'<textarea name="payout_csv" hidden>{esc_csv}</textarea>'
            '<input type="hidden" name="new_payout" value="1">'
            '<div class="actions">'
            '<button class="btn ghost" type="submit">Pay these people again</button>'
            '</div></form>'
            if can_pay_again(it.prior_status for it in plan.items) else "")
    elif n_pay == 0:
        bits = []
        if plan.already_paid:
            bits.append(f"{len(plan.already_paid)} paid")
        if plan.held:
            bits.append(f"{len(plan.held)} held (check your wallet)")
        if plan.moved:
            bits.append(f"{len(plan.moved)} moved")
        if plan.given_up:
            bits.append(f"{len(plan.given_up)} given up")
        if plan.invalid:
            bits.append(f"{len(plan.invalid)} invalid")
        held_note = (f'<div class="banner"><b>Nothing to send.</b> '
                     f'{_esc(", ".join(bits))}{_report_link(run_id)}{fix_link}</div>')
        confirm_card = ""
    elif key_exists and (backend == "nwc" or wallet_id):
        if backend == "nwc":
            from_line = "From your NWC wallet."
        else:
            from_line = (f'From <code>{_esc(_short_id(wallet_id)) or "your wallet"}</code> on '
                         f'<code>{_esc(backend)}</code>.')
        confirm_card = f"""
<div class="card">
  <h2>Send</h2>
  <p class="muted">{from_line}</p>
  {refusal}
  <form method="post" action="/send">
    <textarea name="payout_csv" hidden>{esc_csv}</textarea>
    <input type="hidden" name="review_state" value="{_esc(review_state)}">
    <input type="hidden" name="repeat_state" value="{_esc(repeat_state)}">
    {_checked_field(exclude)}
    {_builder_state_fields(builder_state)}
    <div class="field">
      <label><input type="checkbox" name="confirm" value="{_CONFIRM_VALUE}" required>
        I&rsquo;ve checked this plan. Send {n_pay} payment{"" if n_pay == 1 else "s"},
        {total:,} sats.</label>
    </div>
    <div class="field">
      <label for="send-pw">Password</label>
      <input type="password" id="send-pw" name="password" autocomplete="off"
             spellcheck="false"{" autofocus" if refusal else ""}>
    </div>
    <div class="actions">
      <button class="btn" type="submit">Send {total:,} sats</button>
    </div>
  </form>
</div>
"""
        refusal = ""        # shown in the Send card, by the password
    else:
        confirm_card = ('<div class="card"><p class="muted" style="margin:0">'
                        '<a href="/settings">Connect a wallet</a> to send.</p></div>')
    if runs_mod.repeat_blocks(repeat_of) and n_pay and not complete:
        # This payout again, next to its unfinished run: no send - finish that
        # run (the line above offers Resume that run when it can).
        confirm_card = ""
        refusal = _refusal_box(error) if error else ""
    if run_in_flight and n_pay and not complete:
        # A page rendered now could not see the live run's rows (they are not read
        # while it writes), so it offers no send: review again once it ends.
        confirm_card = ('<div class="banner">A run is in progress &middot; '
                        '<a href="/report">View it</a>. Review again when it ends.</div>')
        refusal = _refusal_box(error) if error else ""

    if blocked:
        # An earlier run left outcomes it couldn't record: no send until fixed.
        confirm_card = f'<div class="err">{_esc(blocked)}</div>'
        refusal = _refusal_box(error) if error else ""
    excluded = [it for it in plan.items if not it.valid and it.row.key() in exclude]
    marked_failed = [it for i, it in enumerate(plan.items, 1)
                     if it.valid and it.row.key() in exclude
                     and held_mod.user_marked_not_sent((notes or {}).get(i, ""))]
    # Edit only while nothing of this payout has been sent (has_prior means a
    # run started: then it is resume-only, since an edit is a new job). Not
    # while a run is in flight either: this page can't see that run's rows, so
    # it can't tell that this payout isn't the one sending.
    edit_form = "" if (has_prior or complete or run_in_flight) else _edit_form(
        "edit-form", builder_state, [it.row for it in plan.items], source_csv=csv_text)
    split = (builder_state or {}).get("mode") in ("even", "weighted")
    fix = (("Edit to fix and re-split." if split else "Edit to fix.")
           if (edit_form and excluded) else "")
    check_line = (_check_line(plan, excluded, fix, marked_failed)
                  if (exclude or checked) else "")
    if check_failed:
        check_line = ('<p class="status"><span class="dot bad"></span>Couldn&rsquo;t check '
                      'the addresses right now. Sending checks them too.</p>')
    actions = []
    if not complete and not checked and not exclude and plan.to_pay and not run_in_flight:
        actions.append(
            '<form method="post" action="/review" style="display:inline" '
            'data-busy="Checking addresses…" data-check>'
            f'<textarea name="payout_csv" hidden>{esc_csv}</textarea>'
            '<input type="hidden" name="resolve" value="1">'
            '<input type="hidden" name="check_id" value="">'
            f'{_builder_state_fields(builder_state)}'
            '<button class="btn ghost" type="submit">Check addresses</button></form>')
    if edit_form:
        # Nothing left to send after the check: fixing it (Edit) is the way on.
        cls = "btn" if (checked and not plan.to_pay) else "btn ghost"
        actions.append(f'<button class="{cls}" type="submit" form="edit-form">Edit</button>')
    actions.append(
        '<form method="post" action="/build/download" style="display:inline">'
        f'<textarea name="payout_csv" hidden>{esc_csv}</textarea>'
        '<button class="btn ghost" type="submit">Download CSV</button></form>')
    actions_html = f'<div class="actions">{"".join(actions)}</div>'
    dup = _dup_banner([PayoutLine(address=it.row.address, amount_sats=it.row.amount_sats,
                                  memo=it.row.memo, row_id=it.row.row_id)
                       for it in plan.items])

    pid = payout_id_of([it.row.row_id or "" for it in plan.items])
    meta = " &middot; ".join(
        ([f"<code>{_esc(pid)}</code>"] if pid else [])
        + [f"{n_pay} to pay", f"{total:,} sats"])
    body = f"""
<h1>Review and send</h1>
<p class="meta">{meta}</p>
{refusal}
{check_line}
{held_note}
{repeat_note}
{dup}
<div class="card">
  {_plan_table(plan, run_id if (has_prior and not run_in_flight) else None, check_rows,
               notes, wallet=_wallet_title(backend))}
  {_preview_summary(plan, fee_buffer, fee_basis)}
  {actions_html}
</div>
{confirm_card}
{new_job_note}
{edit_form}
"""
    return _shell("Review and send", body, active="build", prefs=prefs)


# The address check's successful lookups, kept in this process's memory only
# (never a form or a file) for the send that usually follows: it then asks each
# payee's server once per row instead of twice (see CheckedLookups).
_CHECKED_LOOKUPS = CheckedLookups()


class CheckProgress:
    """How far each Check addresses in flight has got, for the waiting Review
    page's button only ("Checking 37 of 210…"). Kept in memory under an id the
    page made up for that one check; dropped when the check ends. A count
    decides nothing: an unknown id or a full table just means no count."""

    _ID_RE = re.compile(r"[0-9a-f]{32}")
    MAX_CHECKS = 16

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: Dict[str, Tuple[int, int]] = {}

    def start(self, check_id: str) -> bool:
        """Begin counting under ``check_id``; False (no count) for a bad or
        taken id, or when too many checks are counted already."""
        if not self._ID_RE.fullmatch(check_id or ""):
            return False
        with self._lock:
            if check_id in self._counts or len(self._counts) >= self.MAX_CHECKS:
                return False
            self._counts[check_id] = (0, 0)
            return True

    def tell(self, check_id: str, done: int, total: int) -> None:
        with self._lock:
            if check_id in self._counts:
                self._counts[check_id] = (done, total)

    def finish(self, check_id: str) -> None:
        with self._lock:
            self._counts.pop(check_id, None)

    def get(self, check_id: str) -> Optional[Tuple[int, int]]:
        with self._lock:
            return self._counts.get(check_id or "")


_CHECK_PROGRESS = CheckProgress()


def _address_check(rows: List[PayoutRow], prior: Dict[str, ResultRecord],
                   conn: Dict[str, object],
                   lookups: Optional[CheckedLookups] = None,
                   progress: Optional[Callable[[int, int], None]] = None
                   ) -> Optional[Dict[str, str]]:
    """Look up each address still to be sent (paid, held and moved rows are
    never looked up): {row key: why it won't be sent}, or None when the check
    could not run. Read-only; the backend gets NO key - LUD-16 lookups are
    public - and an API URL off the allowlist never drives a call.

    Its successful lookups are kept in ``lookups`` (this process's memory) for
    the send to reuse while fresh; a failed one drops any kept for it.

    ``progress(done, total)`` is told the rows done so far (display only)."""
    api_url = str(conn["api_url"] or DEFAULT_API_URL)
    if not backends.api_url_ok(api_url):
        return None
    cfg = Config(api_key="", wallet_id=str(conn["wallet_id"] or ""), api_url=api_url,
                 backend=str(conn["backend"] or "blink"))
    backend = None
    try:
        if progress is not None:
            try:
                progress(0, len(rows))
            except Exception:
                pass                # a display hook never stops a check
        backend = backends.build_backend(cfg)
        plan = build_plan(rows, backend=backend, resolve=True, prior=prior,
                          progress=progress)
        try:
            # Only rows this check really looked up count; the backend's own
            # record says which exact address strings were asked and answered.
            found = getattr(backend, "recent_lookups", None)
            (lookups if lookups is not None else _CHECKED_LOOKUPS).record(
                [it.row.address for it in plan.items if it.resolve is not None],
                found() if callable(found) else {})
        except Exception:
            pass            # keeping them only saves lookups: never fails the check
    except Exception:
        # A build/lookup failure must never leak details. Nothing kept for
        # these addresses is trusted after a check that could not finish.
        try:
            (lookups if lookups is not None else _CHECKED_LOOKUPS).forget(
                [r.address for r in rows])
        except Exception:
            pass
        return None
    finally:
        if backend is not None:
            try:
                backend.close()
            except Exception:
                pass
    return {it.row.key(): it.reason[:_MAX_REASON_CHARS] for it in plan.invalid}


def handle_review(form: Dict[str, List[str]], config_path: str | Path,
                  key_file: str | Path,
                  prefs: Optional[Dict[str, object]] = None, *,
                  busy_path: Optional[Path] = None, error: str = "",
                  lookups: Optional[CheckedLookups] = None,
                  review_url: Optional[List[str]] = None,
                  check_progress: Optional[Callable[[int, int], None]] = None
                  ) -> Tuple[int, str]:
    """Render the review-and-confirm screen for a posted payout CSV.

    ``check_progress(done, total)``: told how far Check addresses has got
    (display only, for the waiting page's button).

    ``review_url``: for "Pay these people again", the new payout's own Review
    address is appended when it has one, for the route to redirect to.

    Builds an OFFLINE plan (no network): addresses are resolved and validated by
    the audited runner at send time, not here. If a results file already exists
    for this exact payout, its statuses are carried in so the review honestly
    shows what a resume would skip, hold, or retry. No send happens here.

    ``error`` (a refused send, see ``handle_send``) is shown in the red box.
    """
    def first(key: str, default: str = "") -> str:
        vals = form.get(key)
        return vals[0] if vals else default

    csv_text = first("payout_csv", "")
    if not csv_text.strip():
        return 400, _error_page("No payout to review.", prefs)
    new_payout = first("new_payout", "") == "1"
    try:
        rows = _rows_from_csv_text(csv_text)
        # "Pay these people again" is offered on a run's own payout; any
        # payout without a run gets the new-payout checks, that one included.
        _check_if_new(config_path, csv_text, rows)
    except (CsvError, UnicodeDecodeError) as exc:
        return 400, _error_page(str(exc), prefs)

    if new_payout:
        # "Pay these people again": the same rows under a fresh payout id -
        # a new CSV, so a new job with no run. Kept as the current draft.
        # Only for a payout whose own run paid every row (``can_pay_again``,
        # the rule that offers it): a posted form can't stretch it.
        own_path = runs_mod.results_path_for_payout(config_path, csv_text)
        try:
            # The run sending now is never opened (a reader can make its
            # atomic replace fail on Windows): it isn't fully paid anyway.
            own = ({} if busy_path is not None and Path(own_path) == Path(busy_path)
                   else load_results(own_path))
        except (OSError, UnicodeDecodeError, CsvError):
            own = {}
        if not can_pay_again(r.status for r in own.values()):
            return 400, _error_page("Only a payout whose every row was paid can be paid "
                                    "again. Nothing changed.", prefs, heading="Not paid again")
        if first("replace", "") != "1":
            # Like Build: a different unsent payout saved here is never replaced
            # without asking. Nothing is saved or stamped until Replace.
            ask = replace_ask(config_path, "", busy=busy_path)
            if ask:
                rid = runs_mod.run_id_for(own_path)
                back = f"/report/{urllib.parse.quote(rid, safe='')}" if rid else "/runs"
                body = ('<h1>Pay these people again</h1>'
                        f'<div class="banner warn ask"><span>{_esc(ask)}</span>'
                        '<span class="acts"><form method="post" action="/review">'
                        f'<textarea name="payout_csv" hidden>{_esc(csv_text)}</textarea>'
                        '<input type="hidden" name="new_payout" value="1">'
                        '<input type="hidden" name="replace" value="1">'
                        '<button class="btn ghost small" type="submit">Replace</button></form>'
                        f'<a class="btn ghost small" href="{back}">Cancel</a></span></div>')
                return 200, _shell("Pay these people again", body, active="report",
                                   prefs=prefs)
        csv_text = restamp_payout(rows)
        rows = _rows_from_csv_text(csv_text)
        try:
            # It is a new payout (no run): the new-payout text checks, here on
            # Review, not first at Send.
            check_new_rows(rows)
        except CsvError as exc:
            return 400, _error_page(str(exc), prefs)
        saved = save_draft_quietly(config_path, step=drafts_mod.STEP_BUILT, payout_csv=csv_text)
        url = draft_review_url(config_path, saved.draft_id, busy_path) if saved else None
        if url and review_url is not None:
            # Like Build: the route sends the browser to this new payout's own
            # Review, so a reload never stamps yet another payout id.
            review_url.append(url)
    want_check = (first("resolve", "") in ("1", "true", "on", "yes")) and not new_payout

    runs = runs_mod.runs_dir(config_path)
    if runs.exists() and not runs.is_dir():
        # The runner could not record anything there; refuse before any send form.
        return 500, _send_error_page(f"Something named '{runs_mod.RUNS_DIR_NAME}' beside your "
                                     "config is not a folder. Move it, then try again.",
                                     prefs)

    conn = connection_info(config_path, key_file)
    results_file = runs_mod.results_path_for_payout(config_path, csv_text)
    if busy_path is not None and Path(results_file) == Path(busy_path):
        # This very payout is sending now (e.g. Send clicked twice). Its file is
        # never opened while it runs: on Windows a reader can make the runner's
        # atomic replace fail mid-batch.
        body = ('<h1>Review and send</h1>' + (_refusal_box(error) if error else "")
                + '<div class="banner">This payout is sending now &middot; '
                '<a href="/report">View it</a></div>')
        return 200, _shell("Review and send", body, active="build", prefs=prefs)
    try:
        prior = load_results(results_file)
        if not prior:
            # The same payout (same payout id and rows) re-imported with different
            # bytes - e.g. re-saved by a spreadsheet: show that run's resume view
            # instead of every row "to pay".
            same = _find_same_payout_run(config_path, rows, skip=busy_path)
            if same is not None:
                csv_text, rows = same, _rows_from_csv_text(same)
                results_file = runs_mod.results_path_for_payout(config_path, csv_text)
                prior = load_results(results_file)
    except (OSError, UnicodeDecodeError, CsvError):
        return 200, _unreadable_run_page(prefs)
    exclude = _checked_from_form(form, rows)
    check_failed = False
    if want_check:
        # Check addresses: read-only LUD-16 lookups of the recipients' public
        # endpoints (no key is used, nothing is sent). Rows that fail are shown
        # as won't-be-sent, and the send excludes exactly them.
        found = _address_check(rows, prior, conn, lookups, progress=check_progress)
        if found is None:
            check_failed = True
        else:
            exclude = found
    plan = build_plan(rows, backend=None, prior=prior, resolve=False, exclude=exclude)
    fee = _fee_policy(prefs)
    complete = bool(prior) and _payout_complete(plan)
    elsewhere = runs_mod.ids_elsewhere(config_path, rows, own=results_file, skip=busy_path)
    # ``busy_path`` = the in-flight run's results file; the scan never opens it.
    # A NEW payout is checked against earlier runs; a resume, for people
    # another run paid after this one last tried them (paid_after).
    repeat_of = None
    if plan.to_pay:
        repeat_of = (runs_mod.find_repeat(config_path, csv_text, rows, skip=busy_path)
                     if not prior else
                     runs_mod.paid_after(config_path, Path(results_file), rows, prior,
                                         skip=busy_path))
    page = render_review_page(
        csv_text, plan, fee_buffer=fee.for_plan(plan), fee_basis=fee.basis(),
        key_exists=bool(conn["key_exists"]),
        wallet_id=str(conn["wallet_id"] or ""), backend=str(conn["backend"] or "blink"),
        prefs=prefs, has_prior=bool(prior), complete=complete,
        sent_label=(runs_mod.sent_at_label(list(prior.values()), results_file)
                    if complete else ""),
        run_id=runs_mod.run_id_for(results_file) if prior else None,
        repeat_of=repeat_of, run_in_flight=busy_path is not None,
        builder_state=_builder_state_from_form(form),
        checked=want_check and not check_failed, check_failed=check_failed,
        review_state=review_fingerprint(rows, prior, exclude),
        check_rows={i for i, it in enumerate(plan.items, 1)
                    if it.valid and it.prior_status in HELD_STATUSES
                    and prior.get(it.row.key()) is not None
                    and _HASH_RE.fullmatch(prior[it.row.key()].payment_hash or "")},
        exclude=exclude,
        movable_rows=any(held_mod.movable(r.status, r.error)
                         for r in prior.values()),
        notes={i: prior[it.row.key()].error for i, it in enumerate(plan.items, 1)
               if it.prior_status in (STATUS_FAILED, STATUS_SKIPPED, STATUS_MOVED,
                                      STATUS_GIVEN_UP)
               and prior.get(it.row.key()) is not None and prior[it.row.key()].error},
        error=error, repeat_state=_repeat_state(repeat_of),
        blocked=(runlock.unmerged_message(results_file)
                 if runlock.unmerged_path(results_file).exists()
                 else elsewhere))
    return 200, page


def handle_send(form: Dict[str, List[str]], config_path: str | Path,
                key_file: str | Path, prefs: Optional[Dict[str, object]],
                run_manager: "RunManager", *, backend_builder=None,
                lookups: Optional[CheckedLookups] = None
                ) -> Tuple[object, str]:
    """The ONE money path. Start a live run, or refuse with a clear reason.

    Order of the gates, each failing closed BEFORE the next:
      1. the explicit confirm flag must be present (no confirm -> no decrypt, no
         backend, no send);
      2. a payout and a password must be present, no run in flight, and the
         payout unchanged since Review (its ``review_state`` fingerprint);
      3. the password must unlock the stored key (``backend_builder``); a wrong
         password raises SendError and NO backend is built;
      4. only then is the validated plan handed to the audited runner (via
         ``run_manager``), whose own balance precheck fails closed.

    Returns ("redirect", location) to send the browser to the live report, or
    (status_code, html) for a refusal. A refusal is the Review page again (the
    same payout, read-only, a fresh fingerprint) with the reason in its red box:
    only how a refusal is shown differs, never which gate refuses or when.
    ``backend_builder`` is injectable so tests can drive the flow without real
    crypto; it defaults to the real unlock.
    ``lookups`` (default: this process's) holds the address check's fresh
    lookups; the run reuses those of its rows' exact addresses. Nothing about
    a lookup is ever read from the form.
    """
    backend_builder = backend_builder or build_send_backend

    def first(key: str, default: str = "") -> str:
        vals = form.get(key)
        return vals[0] if vals else default

    def refuse(message: str) -> Tuple[int, str]:
        # Review again (read-only: no unlock, no backend, never sends), from the
        # posted payout only - the password is never carried into the page.
        busy = run_manager.results_path if run_manager.is_running() else None
        return handle_review(_review_form_of(form), config_path, key_file, prefs,
                             busy_path=busy, error=message)

    # 1. The deliberate confirm gate, checked FIRST. Without it nothing is
    #    decrypted, no backend is built, and no send can occur.
    if _CONFIRM_VALUE not in (form.get("confirm") or []):
        return refuse("Tick the box to send.")

    csv_text = first("payout_csv", "")
    if not csv_text.strip():
        return 400, _error_page("No payout to send.", prefs)
    password = first("password", "")
    if not password:
        return refuse("Enter your password.")
    try:
        rows = _rows_from_csv_text(csv_text)
        _check_if_new(config_path, csv_text, rows)     # as Review did
    except (CsvError, UnicodeDecodeError) as exc:
        return 400, _error_page(str(exc), prefs)

    if run_manager.is_running():
        return refuse("A payout is already sending. Wait for it to finish.")

    # 2b. The payout must still be exactly what Review showed (its rows and the
    #     status its results file holds for each). A stale Review tab - e.g. a
    #     held row marked "didn't go out" in another tab since - is refused
    #     before any key is unlocked. The runner checks it again under the run
    #     lock, so nothing can change it in between.
    results_path = runs_mod.results_path_for_payout(config_path, csv_text)
    reviewed = first("review_state", "")
    prior = load_results(results_path)
    # The address check's exclusions as Review showed them (part of the
    # fingerprint: a send can't drop or add one Review did not show).
    exclude = _checked_from_form(form, rows)
    if not reviewed or review_fingerprint(rows, prior, exclude) != reviewed:
        return refuse(_STALE_ON_REVIEW)
    same = _same_payout_runs(config_path, rows) if not prior else []
    if len(same) == 1:
        # The same payout (id + rows) already has a run - e.g. this tab was
        # reviewed while that run was in flight, so it never saw it. Review
        # again shows (and resumes) that run instead of paying everyone again.
        return refuse(_STALE_ON_REVIEW)
    if same:
        return refuse("This payout id already has more than one run. Build it again "
                      "for a new payout id.")
    elsewhere = runs_mod.ids_elsewhere(config_path, rows, own=results_path)
    if elsewhere:
        # Another copy of this payout (re-saved, edited or rebuilt under the
        # same payout id) has a run: this one could pay its rows again.
        return refuse(elsewhere)
    repeat = (runs_mod.find_repeat(config_path, csv_text, rows) if not prior
              else runs_mod.paid_after(config_path, Path(results_path), rows, prior))
    if runs_mod.repeat_blocks(repeat):
        return refuse(runs_mod.repeat_words(repeat))
    if _repeat_state(repeat) != first("repeat_state", ""):
        # An earlier run overlapping this payout appeared (or changed) since
        # Review: Review again shows it before any send.
        return refuse(_STALE_ON_REVIEW)
    try:
        fee_policy = _fee_policy(prefs, strict=True)
    except ValueError:
        return refuse(_BAD_FEE_MESSAGE)
    try:
        if (prefs or {}).get("wait_error"):
            raise ValueError
        wait_seconds = parse_wait_seconds((prefs or {}).get(KEY_WAIT, DEFAULT_WAIT_SECONDS))
    except ValueError:
        return refuse(_BAD_WAIT_MESSAGE)

    # 3. Unlock the key and build the real backend. Fail closed: a wrong password
    #    raises here and no backend exists, so no network call is ever made.
    try:
        backend = backend_builder(password, config_path, key_file)
    except SendError as exc:
        return refuse(str(exc).replace(" Nothing was sent.", "").strip()
                      or "The key could not be unlocked.")
    finally:
        password = None  # drop the password reference promptly; never stored

    # 4. Hand the validated plan to the audited core. Same payout -> same results
    #    file, so a re-run resumes rather than re-paying.
    #    The fee buffer goes in as a policy: the runner works it out from the plan
    #    it is about to send, so the precheck covers exactly those payments.
    #    The address check's lookups come from this process's memory only,
    #    and are used by this one send (taken out of the store).
    store = lookups if lookups is not None else _CHECKED_LOOKUPS
    started = run_manager.start(rows, backend, results_path,
                                fee_buffer=fee_policy, input_name="payout",
                                expect_state=reviewed, exclude=exclude,
                                wait_seconds=wait_seconds,
                                review_form=_review_form_of(form),
                                lookups=store.fresh_for((r.address for r in rows),
                                                        take=True))
    if not started:
        return refuse("A payout is already sending. Wait for it to finish.")
    return "redirect", "/report"


# --------------------------------------------------------------------------- #
# Held rows: the user's own wallet check. NOT a send path.                    #
# --------------------------------------------------------------------------- #
# A held row (``sending`` / ``unknown``) is never resent by the runner. After
# checking their wallet the user records what happened: "It went out" -> paid
# (never paid again), "It didn't go out" -> failed (the NEXT resume retries it
# through the normal confirm + password send). POST /resolve only rewrites one
# held row of one results file in runs/: it never sends, never builds a backend
# and never calls the runner. held.py owns the row checks and the atomic write.
_RESOLVE_CONFIRM_VALUE = "checked"
_ROW_INDEX_RE = re.compile(r"[0-9]{1,7}")


def _password_ok(password: str, key_file: str | Path) -> bool:
    """True if ``password`` unlocks the stored key, checked through the single
    keystore entry point (``read_credential`` -> ``decrypt_credential``). The decrypted
    key is dropped at once; nothing else is done with it, and no backend is
    built."""
    try:
        key = _unlock_key(key_file, password)
    except KeystoreError:
        return False
    del key
    return True


def _run_file(config_path: str | Path, run_id: str) -> Optional[Path]:
    """The EXISTING results file in runs/ for a run id from a request, else None.
    Located by the strictly validated id only - never a client-supplied path."""
    rp = runs_mod.results_path_for_run_id(config_path, run_id)
    if rp is None or rp.is_symlink() or not rp.is_file():
        return None
    return rp


def _held_when(row: "held_mod.HeldRow", path: Optional[Path] = None) -> str:
    """When the row's payment was tried, to find it in the wallet's history:
    'Tried 24 Nov 2026, 18:31 (UTC+2)' (local time, as the wallet app shows it). A row from
    before try times were recorded falls back to the results file's last write,
    which is no earlier than the try."""
    when = held_mod.parse_utc(row.attempted_at)
    if when is not None:
        return f"Tried {timefmt.stamp(when)}"
    try:
        m = datetime.fromtimestamp(Path(path).stat().st_mtime, tz=timezone.utc)
        return f"Tried before {timefmt.stamp(m)}"
    except (TypeError, OSError, OverflowError, ValueError):
        return ""


def _held_seen(row: "held_mod.HeldRow", path: Optional[Path] = None) -> str:
    """What the run recorded for a held row, in plain words (escaped)."""
    words = {STATUS_SENDING: "The run stopped while sending it.",
             STATUS_UNKNOWN: "No clear answer from the wallet."}.get(row.status, "")
    return " &middot; ".join(_esc(x) for x in (
        _held_when(row, path), words, row.error,
        f"tx {row.tx_id}" if row.tx_id else "") if x)


def render_resolve_page(run_id: str, row: "held_mod.HeldRow", outcome: str, *,
                        prefs: Optional[Dict[str, object]] = None,
                        error: str = "", seen: str = "") -> str:
    """The confirm step for one held row: a tick (and, for "didn't go out", the
    password), then POST /resolve. Shows the row so the user knows which one."""
    sent = outcome == held_mod.OUTCOME_SENT
    if outcome == held_mod.OUTCOME_GIVEN_UP:
        return _render_give_up_page(run_id, row, prefs=prefs, error=error, seen=seen)
    title = "Mark as paid" if sent else "Mark as not sent"
    # A row with a recorded payment hash is looked up in the wallet before any
    # resend (runner._confirm_not_sent); one without has nothing to look up,
    # so only the 30-day limit can release it.
    consequence = ("It won&rsquo;t be paid again." if sent
                   else "On the next resume Kesa asks your wallet first. It pays it "
                        "again only if the wallet confirms it didn&rsquo;t go out, or "
                        "once it can no longer go through (up to 30 days after it was "
                        "sent: then mark it again)."
                   if row.payment_hash else
                   "Kesa can&rsquo;t look this payment up, so it pays it again only once "
                   "it can no longer go through (up to 30 days after it was sent: then "
                   "mark it again).")
    if not sent and row.payment_hash and NO_ANSWER_MARK in (row.error or ""):
        # This wallet didn't answer its lookup: a resume can't confirm it
        # either and holds it again. Say so now, and the way out.
        consequence = ("Your wallet didn&rsquo;t answer the lookup. If it still doesn&rsquo;t, "
                       "a resume can&rsquo;t confirm this and holds it again. If your "
                       "wallet&rsquo;s history shows it failed, "
                       f'<a href="/resolve/{_esc(run_id)}/{int(row.index)}?as='
                       f'{held_mod.OUTCOME_GIVEN_UP}">give up on it</a> and pay this '
                       "person in a new payout.")
    tick = ("I checked my wallet: this payment went out." if sent
            else "I checked my wallet: this payment didn&rsquo;t go out.")
    password = "" if sent else (
        '<div class="field"><label for="resolve-pw">Password</label>'
        '<input type="password" id="resolve-pw" name="password" autocomplete="off" '
        'spellcheck="false" required></div>')
    err = f'<div class="err">{_esc(error)}</div>' if error else ""
    meta = (f"#{int(row.index)} &middot; {int(row.amount_sats):,} sats &middot; "
            f"<code>{_esc(row.address)}</code>")
    # What the run recorded (``seen``, trusted markup from _held_seen), so the
    # user knows what to look for in their wallet.
    seen_line = f'<p class="hint" style="margin:6px 0 0">{seen}</p>' if seen else ""
    pending = ("" if sent else '<p class="hint" style="margin:4px 0 0">Pending in your '
               'wallet counts as went out.</p>')
    hidden = "".join(
        f'<input type="hidden" name="{k}" value="{_esc(v)}">' for k, v in (
            ("run_id", run_id), ("row", row.index), ("row_id", row.row_id),
            ("address", row.address), ("amount", row.amount_sats),
            ("outcome", outcome)))
    body = f"""
<h1>{title}</h1>
<p class="meta">{meta}</p>
{err}
<div class="card">
  <p class="lede" style="margin:0;color:var(--ink)">{consequence}</p>
  {seen_line}
  {pending}
  <form method="post" action="/resolve">
    {hidden}
    <div class="field">
      <label><input type="checkbox" name="confirm" value="{_RESOLVE_CONFIRM_VALUE}" required>
        {tick}</label>
    </div>
    {password}
    <div class="actions">
      <button class="btn" type="submit">{title}</button>
      <a class="btn ghost" href="/report/{_esc(run_id)}">Cancel</a>
    </div>
  </form>
</div>
"""
    return _shell(title, body, active="report", prefs=prefs)


def _render_give_up_page(run_id: str, row: "held_mod.HeldRow", *,
                         prefs: Optional[Dict[str, object]] = None,
                         error: str = "", seen: str = "") -> str:
    """The confirm step for giving up on one held row: what it means, a tick
    that names the risk, and the password. POST /resolve, outcome given-up."""
    title = "Give up on this row"
    err = f'<div class="err">{_esc(error)}</div>' if error else ""
    meta = (f"#{int(row.index)} &middot; {int(row.amount_sats):,} sats &middot; "
            f"<code>{_esc(row.address)}</code>")
    seen_line = f'<p class="hint" style="margin:6px 0 0">{seen}</p>' if seen else ""
    hidden = "".join(
        f'<input type="hidden" name="{k}" value="{_esc(v)}">' for k, v in (
            ("run_id", run_id), ("row", row.index), ("row_id", row.row_id),
            ("address", row.address), ("amount", row.amount_sats),
            ("outcome", held_mod.OUTCOME_GIVEN_UP)))
    body = f"""
<h1>{title}</h1>
<p class="meta">{meta}</p>
{err}
<div class="card">
  <p class="lede" style="margin:0;color:var(--ink)">Kesa can&rsquo;t tell whether this
    payment went out. Giving up means it is never sent from this payout, and a new payout
    to this person is no longer refused because of it. It can&rsquo;t be undone.</p>
  {seen_line}
  <p class="hint" style="margin:6px 0 0">{_esc(held_mod.GIVEN_UP_RISK)} Check your
    wallet&rsquo;s history first.</p>
  <form method="post" action="/resolve">
    {hidden}
    <div class="field">
      <label><input type="checkbox" name="confirm" value="{_RESOLVE_CONFIRM_VALUE}" required>
        I understand: if this payment went through, paying this person again pays them
        twice.</label>
    </div>
    <div class="field"><label for="resolve-pw">Password</label>
      <input type="password" id="resolve-pw" name="password" autocomplete="off"
             spellcheck="false" required></div>
    <div class="actions">
      <button class="btn" type="submit">Give up on it</button>
      <a class="btn ghost" href="/report/{_esc(run_id)}">Cancel</a>
    </div>
  </form>
</div>
"""
    return _shell(title, body, active="report", prefs=prefs)


def _resolve_notice(title: str, message: str, run_id: Optional[str],
                    prefs: Optional[Dict[str, object]]) -> str:
    back = (f'<a href="/report/{_esc(run_id)}">&larr; Back to the report</a>'
            if run_id else '<a href="/">&larr; Home</a>')
    body = (f'<h1>{_esc(title)}</h1><div class="banner">{_esc(message)}</div>'
            f'<p class="note">{back}</p>')
    return _shell(title, body, active="report", prefs=prefs)


def handle_resolve_get(config_path: str | Path, run_id: str, index: str,
                       outcome: str, prefs: Optional[Dict[str, object]],
                       run_manager: "RunManager") -> Tuple[int, str]:
    """GET /resolve/<run id>/<row>?as=sent|not-sent: the confirm page. Read-only."""
    path = _run_file(config_path, run_id)
    if path is None or not _ROW_INDEX_RE.fullmatch(index or ""):
        return 404, _error_page("No such run.", prefs, title="Not found",
                                heading="No results", active="")
    if outcome not in held_mod.OUTCOMES:
        return 404, _error_page("Not found.", prefs, title="Not found",
                                heading="Page not found", active="")
    if run_manager.is_running():
        return 200, _resolve_notice("Run in progress",
                                    "A run is in progress. Try again when it ends.",
                                    run_id, prefs)
    try:
        row = held_mod.read_row(path, int(index))
    except held_mod.HeldError as exc:
        return 200, _resolve_notice("Nothing to mark", str(exc), run_id, prefs)
    giving_up = (outcome == held_mod.OUTCOME_GIVEN_UP and row is not None
                 and held_mod.can_give_up(row.status, row.error))
    if row is None or (row.status not in HELD_STATUSES and not giving_up):
        now = (row.status or "not sent yet") if row else "not in this run"
        return 200, _resolve_notice("Nothing to mark",
                                    f"Row {int(index)} isn’t held ({now}).",
                                    run_id, prefs)
    return 200, render_resolve_page(run_id, row, outcome, prefs=prefs,
                                    seen=_held_seen(row, path))


def handle_resolve(form: Dict[str, List[str]], config_path: str | Path,
                   key_file: str | Path, prefs: Optional[Dict[str, object]],
                   run_manager: "RunManager", *, password_check=None,
                   now: Optional[datetime] = None) -> Tuple[object, str]:
    """POST /resolve: record the user's wallet check for ONE held row.

    Gates, each failing closed (nothing changed) before the next:
      1. the run id names an existing results file in runs/ (never a path);
      2. the outcome is "sent" or "not-sent" and the row fields are well formed;
      3. the explicit confirm tick is present;
      4. "not-sent" (it enables a resend) needs the wallet password, checked via
         the keystore's single unlock and then discarded;
      5. no run is in flight (the run lock is held for the whole edit, so none
         can start meanwhile) and the file is not being written;
      6. held.mark_held_row: only a row still held, matched by id (or position +
         address + amount), written atomically.
    Returns ("redirect", "/report/<run id>") or (status, html). Never sends.
    ``password_check`` is injectable for tests; it defaults to the real unlock.
    """
    password_check = password_check or _password_ok

    def first(key: str) -> str:
        vals = form.get(key)
        return vals[0] if vals else ""

    run_id, outcome = first("run_id"), first("outcome")
    path = _run_file(config_path, run_id)
    if path is None:
        return 404, _error_page("No such run. Nothing changed.", prefs,
                                title="Not found", heading="No results", active="")
    index_raw, amount_raw = first("row"), first("amount")
    if (outcome not in held_mod.OUTCOMES or not _ROW_INDEX_RE.fullmatch(index_raw)
            or not re.fullmatch(r"[0-9]{1,18}", amount_raw)):
        return 400, _resolve_notice("Not changed", "Bad request. Nothing changed.",
                                    run_id, prefs)
    shown = held_mod.HeldRow(index=int(index_raw), row_id=first("row_id"),
                             address=first("address"), amount_sats=int(amount_raw),
                             memo="", status="", error="")

    def again(message: str) -> Tuple[int, str]:
        return 200, render_resolve_page(run_id, shown, outcome, prefs=prefs,
                                        error=message,
                                        seen=_seen_now(path, shown.index, run_manager))

    if first("confirm") != _RESOLVE_CONFIRM_VALUE:
        return again("Tick the box to confirm. Nothing changed.")
    if outcome != held_mod.OUTCOME_SENT:      # not sent / given up: the password
        password = first("password")
        if not password:
            return again("Enter your password. Nothing changed.")
        if not Path(key_file).exists():
            return again("No wallet is connected. Nothing changed.")
        try:
            ok = bool(password_check(password, key_file))
        except Exception:
            ok = False
        finally:
            password = None  # never stored, logged or echoed
        if not ok:
            if _PASSWORD_GATE.wrong >= MAX_WRONG_PASSWORDS:
                return again(TOO_MANY_WRONG)
            return again("Wrong password. Nothing changed.")

    with run_manager.exclusive() as free:
        if not free:
            return again(run_manager.busy_words())
        if run_manager.checking(path):
            # A wallet's answer may be on its way. Any row of this run: a mark
            # finds its row by id, which needn't be the form's row number.
            return again(_still_asking(prefs, this=run_manager.checking(path, shown.index)))
        try:
            held_mod.mark_held_row(
                path, index=shown.index, row_id=shown.row_id,
                address=shown.address, amount_sats=shown.amount_sats,
                outcome=outcome, now=now)
        except held_mod.HeldError as exc:
            return again(str(exc))
        held_mod.refresh_report(path)
    return "redirect", f"/report/{run_id}"


# --------------------------------------------------------------------------- #
# "Check with Blink": the wallet's own answer for a held row that has a       #
# recorded payment hash. Read-only towards the wallet - NOT a send path.     #
# --------------------------------------------------------------------------- #
_HASH_RE = re.compile(r"[0-9a-f]{64}")


def _wallet_name(prefs: Optional[Dict[str, object]]) -> str:
    """The wallet as the pages name it: "Blink", or "your wallet" for NWC."""
    return str((prefs or {}).get("wallet") or "Blink")


def _still_asking(prefs: Optional[Dict[str, object]], *, this: bool = True) -> str:
    what = "this payment" if this else "a payment in this run"
    return (f"Still asking {_wallet_name(prefs)} about {what} – try again "
            "in a minute. Nothing changed.")


def _seen_now(path: Path, index: int, run_manager: "RunManager") -> str:
    """_held_seen for row ``index`` as the file holds it now (best effort).
    Never while a run is in flight: its file is not opened then (on Windows a
    reader can make the runner's atomic replace fail)."""
    if run_manager.is_running():
        return ""
    try:
        row = held_mod.read_row(path, index)
    except held_mod.HeldError:
        return ""
    return _held_seen(row, path) if row is not None else ""


def render_check_page(run_id: str, row: "held_mod.HeldRow", *,
                      prefs: Optional[Dict[str, object]] = None,
                      error: str = "", seen: str = "", busy: bool = False) -> str:
    """Ask the wallet about one held row: the password, then POST /check.
    ``seen`` is trusted markup (_held_seen): when it was tried, and how it
    stopped. ``busy``: a check of this row is waiting for the wallet; the
    page says so and has no form."""
    wallet = _esc(_wallet_name(prefs))
    err = f'<div class="err">{_esc(error)}</div>' if error else ""
    if busy:
        body = f"""
<h1>Check with {wallet}</h1>
<p class="meta">#{int(row.index)} &middot; {int(row.amount_sats):,} sats &middot; <code>{_esc(row.address)}</code></p>
<div class="banner">{_esc(_still_asking(prefs).replace(" Nothing changed.", ""))}</div>
<p class="note"><a href="/report/{_esc(run_id)}">&larr; Back to the report</a></p>
"""
        return _shell(f"Check with {wallet}", body, active="report", prefs=prefs)
    meta = (f"#{int(row.index)} &middot; {int(row.amount_sats):,} sats &middot; "
            f"<code>{_esc(row.address)}</code>")
    seen_line = f'<p class="hint" style="margin:0 0 6px">{seen}</p>' if seen else ""
    hidden = "".join(
        f'<input type="hidden" name="{k}" value="{_esc(v)}">' for k, v in (
            ("run_id", run_id), ("row", row.index), ("row_id", row.row_id),
            ("address", row.address), ("amount", row.amount_sats),
            ("payment_hash", row.payment_hash)))
    body = f"""
<h1>Check with {wallet}</h1>
<p class="meta">{meta}</p>
{err}
<div class="card">
  {seen_line}
  <p class="hint" style="margin:0">Read-only – nothing is sent.</p>
  <form method="post" action="/check" data-busy="Asking {wallet}…">
    {hidden}
    <div class="field"><label for="check-pw">Password</label>
      <input type="password" id="check-pw" name="password" autocomplete="off"
             spellcheck="false" required></div>
    <div class="actions">
      <button class="btn" type="submit">Check with {wallet}</button>
      <a class="btn ghost" href="/report/{_esc(run_id)}">Cancel</a>
    </div>
  </form>
</div>
"""
    return _shell(f"Check with {wallet}", body, active="report", prefs=prefs)


def _checkable_row(path: Path, index: int) -> Tuple[Optional["held_mod.HeldRow"], str]:
    """(row, "") when row ``index`` is held and has a recorded payment hash,
    else (None, why)."""
    try:
        row = held_mod.read_row(path, index)
    except held_mod.HeldError as exc:
        return None, str(exc)
    if row is None or row.status not in HELD_STATUSES:
        now = (row.status or "not sent yet") if row else "not in this run"
        return None, f"Row {int(index)} isn’t held ({now})."
    if not _HASH_RE.fullmatch(row.payment_hash or ""):
        return None, "This row has no payment hash to check. Check your wallet."
    return row, ""


def handle_check_get(config_path: str | Path, run_id: str, index: str,
                     prefs: Optional[Dict[str, object]],
                     run_manager: "RunManager") -> Tuple[int, str]:
    """GET /check/<run id>/<row>: the password page. Read-only."""
    path = _run_file(config_path, run_id)
    if path is None or not _ROW_INDEX_RE.fullmatch(index or ""):
        return 404, _error_page("No such run.", prefs, title="Not found",
                                heading="No results", active="")
    if run_manager.is_running():
        return 200, _resolve_notice("Run in progress",
                                    "A run is in progress. Try again when it ends.",
                                    run_id, prefs)
    row, why = _checkable_row(path, int(index))
    if row is None:
        return 200, _resolve_notice("Nothing to check", why, run_id, prefs)
    return 200, render_check_page(run_id, row, prefs=prefs, seen=_held_seen(row, path),
                                  busy=run_manager.checking(path, row.index))


def handle_check(form: Dict[str, List[str]], config_path: str | Path,
                 key_file: str | Path, prefs: Optional[Dict[str, object]],
                 run_manager: "RunManager", *, backend_builder=None,
                 now: Optional[datetime] = None) -> Tuple[object, str]:
    """POST /check: ask the wallet about ONE held row and record a definite
    answer. NEVER sends.

    Gates, each failing closed (nothing changed) before the next:
      1. the run id names an existing results file in runs/ (never a path);
      2. the row fields and the payment hash are well formed;
      3. the password is present;
      4. no other check of this row is waiting for the wallet (``begin_check``;
         while one is, a mark of this row is refused too);
      5. under the run lock (no run in flight): the row is held and carries
         that payment hash;
      6. the password unlocks the key (``backend_builder``, the same single
         unlock as a send; a wrong one builds no backend).
    Then ``backend.status`` (read-only), WITHOUT the run lock: a wallet that
    is slow or never answers holds up nothing else. Then, under the run lock
    again (refused if a run started meanwhile, so none can start before the
    write), the row is read afresh: still held, still that payment hash,
    matched by id (or position + address + amount); ``held.wallet_verdict``
    on the fresh row: settled -> paid; failed and final ->
    failed (retried on the next resume); anything else changes nothing. The
    answer is the wallet's own, about that exact invoice (see held.py).
    """
    backend_builder = backend_builder or build_send_backend

    def first(key: str) -> str:
        vals = form.get(key)
        return vals[0] if vals else ""

    run_id = first("run_id")
    path = _run_file(config_path, run_id)
    if path is None:
        return 404, _error_page("No such run. Nothing changed.", prefs,
                                title="Not found", heading="No results", active="")
    index_raw, amount_raw, want_hash = first("row"), first("amount"), first("payment_hash")
    if (not _ROW_INDEX_RE.fullmatch(index_raw)
            or not re.fullmatch(r"[0-9]{1,18}", amount_raw)
            or not _HASH_RE.fullmatch(want_hash)):
        return 400, _resolve_notice("Not changed", "Bad request. Nothing changed.",
                                    run_id, prefs)
    shown = held_mod.HeldRow(index=int(index_raw), row_id=first("row_id"),
                             address=first("address"), amount_sats=int(amount_raw),
                             memo="", status="", error="", payment_hash=want_hash)

    def again(message: str) -> Tuple[int, str]:
        return 200, render_check_page(run_id, shown, prefs=prefs, error=message,
                                      seen=_seen_now(path, shown.index, run_manager))

    def changed(why: str) -> Tuple[int, str]:
        return 200, _resolve_notice(
            "Nothing to check", why or "That row was sent again since. Nothing changed.",
            run_id, prefs)

    password = first("password")
    if not password:
        return again("Enter your password. Nothing changed.")
    if not run_manager.begin_check(path, shown.index):
        password = None
        return 200, render_check_page(run_id, shown, prefs=prefs, busy=True)
    try:
        with run_manager.exclusive() as free:
            if not free:
                password = None
                return again(run_manager.busy_words())
            row, why = _checkable_row(path, shown.index)
            if row is None or row.payment_hash != want_hash:
                password = None
                return changed(why)
        try:
            backend = backend_builder(password, config_path, key_file)
        except SendError as exc:
            return again(f"{exc}".replace(" Nothing was sent.", "") + " Nothing changed.")
        finally:
            password = None  # never stored, logged or echoed
        # The wallet wait: read-only, and no lock held.
        try:
            ws = backend.status(want_hash, row.amount_sats)
        except Exception:
            ws = None
        finally:
            try:
                backend.close()
            except Exception:
                pass
        wallet_name = _wallet_name(prefs)
        if ws is None:
            return again(f"Could not ask {wallet_name}. Nothing changed.")
        # A short edit (another row's check or mark) may have the lock just
        # now: wait for it a moment rather than lose the wallet's answer.
        with run_manager.exclusive(wait=0 if run_manager.is_running() else 3.0) as free:
            if not free:
                return again(run_manager.busy_words())
            # Anything may have happened while the wallet was asked: decide
            # from the row as it is NOW, and only if it is the same payment.
            row, why = _checkable_row(path, shown.index)
            if row is None:
                return changed(why if "Nothing changed" in why
                               else why.rstrip(".") + ". Nothing changed.")
            if row.payment_hash != want_hash:
                return changed(f"Row {shown.index} was sent again while {wallet_name} "
                               "was asked. Nothing changed.")
            outcome, message = held_mod.wallet_verdict(ws, row.invoice_expires_at, now=now,
                                                       attempted_at=row.attempted_at)
            try:
                others = [r for r in held_mod.all_rows(path) if r.index != row.index]
            except held_mod.HeldError as exc:
                return again(str(exc))
            why = held_mod.not_this_rows(want_hash, ws, others)
            if outcome == held_mod.OUTCOME_NOT_SENT and not why:
                # Only the wallet that made the send can say it didn't go out.
                why = held_mod.other_wallet(row.wallet, backends.wallet_ref(backend),
                                            str(getattr(backend, "name", "") or ""))
            if why:
                outcome, message = None, why
            if outcome is None:
                if ws.no_answer and not why:
                    message = f"{message} Check this payment in your wallet's history."
                return again(f"{message} Nothing changed.")
            try:
                held_mod.mark_held_row(
                    path, index=shown.index, row_id=shown.row_id, address=shown.address,
                    amount_sats=shown.amount_sats, outcome=outcome, now=now,
                    wallet=ws, wallet_name=wallet_name,
                    expect_hash=want_hash)
            except held_mod.HeldError as exc:
                return again(str(exc))
            held_mod.refresh_report(path)
    finally:
        run_manager.end_check(path, shown.index)
    return "redirect", f"/report/{run_id}"


# --------------------------------------------------------------------------- #
# "Fix failed rows": a run's definitely-unsent rows move to a NEW payout.      #
# NOT a send path. Why no route can pay such a row twice: held.move_rows.    #
# --------------------------------------------------------------------------- #
_MAX_FIX_ROWS = 5000


def render_fix_page(run_id: str, rows: List["held_mod.HeldRow"], *,
                    prefs: Optional[Dict[str, object]] = None,
                    error: str = "", replaces: str = "") -> str:
    """The confirm step: which rows move, then POST /fix."""
    err = f'<div class="err">{_esc(error)}</div>' if error else ""
    total = sum(r.amount_sats for r in rows)
    pid = payout_id_of([r.row_id for r in rows])
    meta = " &middot; ".join(
        ([f"From <code>{_esc(pid)}</code>"] if pid else [])
        + [f"{len(rows)} row{'' if len(rows) == 1 else 's'}", f"{total:,} sats"])
    body_rows = "".join(
        f'<tr><td class="num">{int(r.index)}</td><td class="num">{r.amount_sats:,}</td>'
        f'{_addr_cell(r.address, {})}'
        f'<td class="memo"><span class="why">{_esc(r.error or r.status or "not sent")}</span></td></tr>'
        for r in rows)
    table = ('<table class="plan"><thead><tr><th>#</th><th class="r">Amount</th>'
             f'<th>Address</th><th>Why</th></tr></thead><tbody>{body_rows}</tbody></table>')
    hidden = f'<input type="hidden" name="run_id" value="{_esc(run_id)}">' + "".join(
        f'<input type="hidden" name="row" value="{int(r.index)}">'
        f'<input type="hidden" name="row_id" value="{_esc(r.row_id)}">'
        f'<input type="hidden" name="address" value="{_esc(r.address)}">'
        f'<input type="hidden" name="amount" value="{int(r.amount_sats)}">' for r in rows)
    they = ("It opens as a new payout to fix and send. This run won&rsquo;t pay it."
            if len(rows) == 1 else
            "They open as a new payout to fix and send. This run won&rsquo;t pay them.")
    body = f"""
<h1>Fix failed rows</h1>
<p class="meta">{meta}</p>
{err}
<div class="card">
  {table}
  <p class="hint">{they}</p>
  {f'<p class="hint">{_esc(replaces)}</p>' if replaces else ""}
  <form method="post" action="/fix">
    {hidden}
    <div class="actions">
      <button class="btn" type="submit">Move to a new payout</button>
      <a class="btn ghost" href="/report/{_esc(run_id)}">Cancel</a>
    </div>
  </form>
</div>
"""
    return _shell("Fix failed rows", body, active="report", prefs=prefs)


def _movable_rows(path: Path) -> List["held_mod.HeldRow"]:
    """The rows "Fix failed rows" may move: definitely not sent. A row a person
    marked "It didn't go out" is left out (see held.movable)."""
    return [r for r in held_mod.all_rows(path)
            if held_mod.movable(r.status, r.error)]


_MARKED_ONLY = ("The failed rows here are ones you marked \"It didn't go out\". "
                "Resume this payout instead, so the wallet is checked before "
                "anything is resent.")


def _nothing_to_fix(path: Path) -> str:
    """Why the Fix page has no rows: only marked rows left, or none failed."""
    try:
        marked = any(r.status in MOVABLE_STATUSES and not held_mod.movable(
            r.status, r.error) for r in held_mod.all_rows(path))
    except held_mod.HeldError:
        marked = False
    return _MARKED_ONLY if marked else "No failed or unsent rows in this run."


def handle_fix_get(config_path: str | Path, run_id: str,
                   prefs: Optional[Dict[str, object]],
                   run_manager: "RunManager") -> Tuple[int, str]:
    """GET /fix/<run id>: the confirm page. Read-only."""
    path = _run_file(config_path, run_id)
    if path is None:
        return 404, _error_page("No such run.", prefs, title="Not found",
                                heading="No results", active="")
    if run_manager.is_running():
        return 200, _resolve_notice("Run in progress",
                                    "A run is in progress. Try again when it ends.",
                                    run_id, prefs)
    try:
        rows = _movable_rows(path)
    except held_mod.HeldError as exc:
        return 200, _resolve_notice("Nothing to fix", str(exc), run_id, prefs)
    if not rows:
        return 200, _resolve_notice("Nothing to fix", _nothing_to_fix(path),
                                    run_id, prefs)
    return 200, render_fix_page(run_id, rows, prefs=prefs,
                                replaces=_fix_replaces(config_path))


def _fix_replaces(config_path: str | Path) -> str:
    """'This replaces your saved payout p-… (3 recipients, 1,750 sats).' when
    moving the rows would replace a different saved draft, else ""."""
    ask = replace_ask(config_path, "")
    return (ask.replace("Replace your", "This replaces your", 1).rstrip("?") + "."
            if ask else "")


def handle_fix(form: Dict[str, List[str]], config_path: str | Path,
               prefs: Optional[Dict[str, object]], run_manager: "RunManager", *,
               now: Optional[datetime] = None) -> Tuple[object, str]:
    """POST /fix: move the shown failed rows of one run to a NEW payout.

    Gates, each failing closed (nothing changed) before the next:
      1. the run id names an existing results file in runs/ (never a path);
      2. the rows are well formed (as the confirm page listed them);
      3. no run is in flight (the run lock is held for the whole move, so none
         can start meanwhile);
      4. held.move_rows: every row still failed / skipped and exactly as shown,
         all moved or none, written atomically.
    Then the moved rows open in the builder as a new payout (a draft). Nothing
    is sent: the new payout goes through Build -> Review -> tick + password.
    """
    def all_of(key: str) -> List[str]:
        return list(form.get(key) or [])

    run_id = (form.get("run_id") or [""])[0]
    path = _run_file(config_path, run_id)
    if path is None:
        return 404, _error_page("No such run. Nothing changed.", prefs,
                                title="Not found", heading="No results", active="")
    idx, ids, addrs, amts = all_of("row"), all_of("row_id"), all_of("address"), all_of("amount")
    if (not idx or len(idx) > _MAX_FIX_ROWS
            or not (len(idx) == len(ids) == len(addrs) == len(amts))
            or not all(_ROW_INDEX_RE.fullmatch(i) for i in idx)
            or not all(re.fullmatch(r"[0-9]{1,18}", a) for a in amts)):
        return 400, _resolve_notice("Not changed", "Bad request. Nothing changed.",
                                    run_id, prefs)
    wanted = [(int(i), rid, a, int(m)) for i, rid, a, m in zip(idx, ids, addrs, amts)]

    def again(message: str) -> Tuple[int, str]:
        rows = []
        if not run_manager.is_running():       # never open a file a run is writing
            try:
                rows = _movable_rows(path)
            except held_mod.HeldError:
                rows = []
        if not rows:
            return 200, _resolve_notice("Nothing to fix", message, run_id, prefs)
        return 200, render_fix_page(run_id, rows, prefs=prefs, error=message,
                                    replaces=_fix_replaces(config_path))

    new_pid = new_payout_id()
    with run_manager.exclusive() as free:
        if not free:
            # A run in another copy of Kesa (kesa pay, kesa serve) is kept out
            # by the results file's lock, which move_rows takes, on every system.
            return again("A run or another change is in progress. Try again in a "
                         "moment. Nothing changed.")
        try:
            moved = held_mod.move_rows(path, wanted, payout_id=new_pid, now=now)
        except held_mod.HeldError as exc:
            return again(str(exc))
        held_mod.refresh_report(path)

    # The moved rows, as a new payout in the builder (addresses editable). Row
    # ids keep the original reference; the build stamps ``new_pid`` on them.
    roster = runs_mod.canonical_csv([PayoutRow(address=r.address, amount_sats=r.amount_sats,
                                  memo=r.memo, row_id=unstamp_row_id(r.row_id))
                        for r in moved], include_id=any(r.row_id for r in moved))
    state = {"roster": roster, "mode": "payroll", "pot": "", "memo_template": "",
             "payout_id": new_pid}
    draft = save_draft_quietly(config_path, step=drafts_mod.STEP_BUILDER,
                               builder=state, draft_id=new_pid)
    if draft is not None:
        return "redirect", f"/build?draft={new_pid}"
    return 200, render_build_page(prefs, roster_text=roster, payout_id=new_pid)


# --------------------------------------------------------------------------- #
# HTTP layer.                                                                 #
# --------------------------------------------------------------------------- #
def make_handler(results_path: Optional[str | Path],
                 config_path: str | Path,
                 key_file: Optional[str | Path],
                 run_manager_override: Optional["RunManager"] = None):
    """Build a request handler class bound to the app's paths.

    GET  /, /settings, /docs[/topic], /runs, /report, /results.csv,
         /build[?draft=<id>], /resolve/<run id>/<row>
    POST /upload, /build, /build/download, /review, /send, /resolve,
         /draft/discard, /settings, /api/setup

    POST /send is the ONE path that can move money. It is guarded by the
    same session token + Host/Origin checks as every other POST, PLUS an explicit
    confirm flag and the encrypted-key password unlock, and the audited runner's
    own fail-closed balance precheck. Every other would-be send path (/pay,
    /confirm, /run, ...) is 404. The only network calls are the read-only
    ``balance()`` checks, the opt-in preview resolve, and the guarded live send.

    Web hardening (docs/security.md, "The app"):
      * a per-session random token, embedded in every page and required on every
        state-changing POST (403 without it) - this is the CSRF defence;
      * Host-header check on every request and Origin check on every POST, so a
        malicious page cannot reach the server via DNS-rebinding against
        localhost;
      * a strict Content-Security-Policy (no inline/remote scripts) on every
        response, served alongside externalised same-origin CSS/JS;
      * server-supplied messages inserted with textContent, never innerHTML
        (handled in /static/app.js).
    """

    # One live run at a time, for this server process. Tracks which results file
    # is live so /report shows it, and surfaces a preflight refusal. Injectable so
    # a test can supply a synchronous RunManager; production uses a fresh async one.
    run_manager = run_manager_override or RunManager()

    # The key file. Given (--key-file): that one. Otherwise the one rule
    # (app_key_file), read again on each request, so a `kesa key set
    # --key-file` while the app is open never leaves the two on different files.
    pinned_key = Path(key_file) if key_file is not None else None
    last_key: List[Path] = [app_key_file(config_path)] if pinned_key is None else []

    def current_key_file() -> Path:
        if pinned_key is not None:
            return pinned_key
        last_key[0] = app_key_file(config_path, fallback=last_key[0])
        return last_key[0]

    def strict_key_file() -> Tuple[Optional[Path], str]:
        """The key file for anything that unlocks or changes it (a send, a
        password check, connect, change the password, remove): the one the
        rule names, never a guess. (None, why) while kesa.toml can't be read
        or its key_file is refused, as the CLI refuses; pages still show the
        last file found."""
        if pinned_key is not None:
            return pinned_key, ""
        try:
            path = configured_key_file(
                flatten_settings(_read_settings_strict(config_path)), str(config_path))
        except ConfigError as exc:
            return None, _unreadable_message(exc)
        last_key[0] = path
        return path, ""

    def changing_key_file(change: Callable[[Path], Tuple[int, dict]]) -> Tuple[int, dict]:
        path, why = strict_key_file()
        if path is None:
            return 200, {"ok": False, "error": why}
        return change(path)

    # The last Save & connect result (balance, budget, warnings), shown once on
    # the Settings page it reloads to (/settings?connected=1), so it stays until
    # you leave the page. In memory only; no extra wallet call, nothing in the URL.
    last_connect: Dict[str, object] = {}

    def connect_and_remember(payload: Dict[str, object]) -> Tuple[int, dict]:
        status, res = changing_key_file(
            lambda kf: handle_connect(payload, config_path, kf, run_manager))
        if res.get("ok"):
            last_connect.clear()
            last_connect.update({k: res[k] for k in ("balance", "budget", "warnings")
                                 if res.get(k) is not None})
        return status, res

    class KesaHandler(_DeadlineHandler):
        server_version = "KesaServe/0.3"

        # One random token per running server process ("per session"). It is
        # embedded in served pages and must come back on every state-changing
        # POST. A fresh handler class (and token) is built per server instance.
        session_token = secrets.token_urlsafe(32)

        # The launch secret: proves a request comes from the person who started
        # this copy of Kesa. Any program on this computer can reach 127.0.0.1,
        # and the session token above is in every page, so on its own it only
        # stops other websites. The secret is never in a page: the desktop app
        # opens /?k=<secret>, `kesa serve` prints that link, and the first
        # visit swaps it for an HttpOnly, SameSite=Strict cookie that every
        # later request must carry.
        launch_secret = secrets.token_urlsafe(32)

        # Keep the console quiet AND make sure no request line (which could carry
        # a query string) is ever logged. Override to re-enable request logging.
        def log_message(self, *_args):  # noqa: D401
            pass

        # -- origin / host / token guards ------------------------------------
        def _bound_port(self) -> int:
            return int(self.server.server_address[1])

        def _allowed_hosts(self) -> set:
            p = self._bound_port()
            return {f"127.0.0.1:{p}", f"localhost:{p}", f"[::1]:{p}"}

        def _allowed_origins(self) -> set:
            p = self._bound_port()
            return {f"http://127.0.0.1:{p}", f"http://localhost:{p}",
                    f"http://[::1]:{p}"}

        def _host_ok(self) -> bool:
            # Anti DNS-rebinding: the Host must be the loopback host:port we bound.
            return self.headers.get("Host", "") in self._allowed_hosts()

        def _origin_ok(self) -> bool:
            # Enforced only when present; same-origin browser POSTs send it, our
            # own forms/fetches are same-origin, and a cross-site page's Origin
            # would not match. (A non-browser client may omit it; the token still
            # gates every state-changing POST.)
            origin = self.headers.get("Origin")
            if origin is None:
                return True
            return origin in self._allowed_origins()

        def _fetch_site_ok(self) -> bool:
            # A browser labels every request with where it came from. Refuse
            # anything another site started (even a "no-cors" read that never
            # gets an answer): only this app's own pages, or the user opening
            # a link, may reach it. Non-browser clients send no such header;
            # the launch secret still gates them.
            site = self.headers.get("Sec-Fetch-Site")
            return site is None or site in ("same-origin", "none")

        def _cookie_name(self) -> str:
            return f"kesa_{self._bound_port()}"

        def _session_ok(self) -> bool:
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie", "") or "")
            except Exception:
                return False
            morsel = jar.get(self._cookie_name())
            return bool(morsel) and secrets.compare_digest(
                str(morsel.value).encode("utf-8"), self.launch_secret.encode("utf-8"))

        def _refuse_session(self) -> None:
            self._reject_html(403, "Open Kesa from its own window, or from the link "
                                   "`kesa serve` printed when it started.")

        def _open_with_secret(self, path: str, query: Dict[str, List[str]]) -> None:
            """GET ...?k=<secret>: set the session cookie, then drop k from the URL."""
            given = (query.get("k") or [""])[0]
            if not secrets.compare_digest(given.encode("utf-8"),
                                          self.launch_secret.encode("utf-8")):
                self._refuse_session()
                return
            rest = [(n, v) for n, vs in query.items() if n != "k" for v in vs]
            if not path.startswith("/") or path.startswith("//") or "\\" in path:
                path, rest = "/", []          # never a way off this app
            target = path + ("?" + urllib.parse.urlencode(rest) if rest else "")
            self.send_response(303)
            self.send_header("Location", target)
            self.send_header("Set-Cookie", f"{self._cookie_name()}={self.launch_secret}; "
                                           "Path=/; HttpOnly; SameSite=Strict")
            self.send_header("Cache-Control", "no-store")
            self._security_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _auth_fail_reason(self, token_value: Optional[str]) -> Optional[str]:
            """None if the POST is authorised; else a short reason for a 403."""
            if not self._origin_ok():
                return "Request origin is not this local app."
            if not secrets.compare_digest(str(token_value or "").encode("utf-8"),
                                          self.session_token.encode("utf-8")):
                return "Missing or invalid session token."
            return None

        # -- response helpers ------------------------------------------------
        def _prefs(self) -> Dict[str, object]:
            return load_prefs(config_path)

        def _security_headers(self, csp: str = _CSP) -> None:
            self.send_header("Content-Security-Policy", csp)
            self.send_header("X-Content-Type-Options", "nosniff")
            # "same-origin", NOT "no-referrer": under no-referrer a browser sends
            # `Origin: null` on non-CORS POSTs (HTML forms), which _origin_ok
            # (rightly) refuses, so every form (build, preview, review, send) failed
            # in a real browser; same-origin fetch was unaffected. same-origin still
            # never leaks a referrer off this app.
            self.send_header("Referrer-Policy", "same-origin")

        def _inject_token(self, html_text: str) -> str:
            """Embed the session token so the client can echo it back.

            Adds a <meta name="csrf-token"> (read by /static/app.js for fetch
            POSTs) and a hidden field as the first child of every <form> (sent by
            the HTML form POSTs). The token is URL-safe, so it is attribute-safe.
            """
            meta = f'<meta name="csrf-token" content="{self.session_token}">'
            html_text = html_text.replace("</head>", meta + "</head>", 1)
            hidden = (f'<input type="hidden" name="{_TOKEN_FIELD}" '
                      f'value="{self.session_token}">')
            return re.sub(r"(<form\b[^>]*>)", lambda m: m.group(1) + hidden, html_text)

        def _inject_badge(self, html_text: str) -> str:
            """The Runs tab's count on any page with the app's nav. Never fails
            a page: a runs folder that can't be read just shows no count."""
            if '<nav class="nav">' not in html_text:
                return html_text
            try:
                n = attention_count(config_path, busy=self._busy_path())
            except Exception:
                return html_text
            return with_runs_badge(html_text, n)

        def _send_html(self, status: int, text: str, *, csp: str = _CSP) -> None:
            payload = self._inject_token(self._inject_badge(text)).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self._security_headers(csp)
            self.send_header("Cache-Control", "no-store")   # addresses, amounts
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def _send_static(self, body: str, content_type: str) -> None:
            payload = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self._security_headers()
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def _send_asset(self, rel: str, content_type: str) -> None:
            try:
                payload = (_STATIC_DIR / rel).read_bytes()
            except OSError:
                self._send_html(404, _error_page("Not found.", self._prefs()))
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self._security_headers()
            self.send_header("Cache-Control", "max-age=3600")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def _send_json(self, status: int, data: dict) -> None:
            payload = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self._security_headers()
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def _reject_html(self, status: int, message: str) -> None:
            page = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
                    "<title>Kesa</title></head><body style=\"font-family:sans-serif\">"
                    f"<h1>Request refused</h1><p>{_esc(message)}</p></body></html>")
            payload = page.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self._security_headers()
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def _redirect(self, location: str) -> None:
            self.send_response(303)
            self.send_header("Location", location)
            self._security_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _read_body(self, cap: int) -> Optional[bytes]:
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                return None
            if length <= 0 or length > cap:
                return None
            return self.rfile.read(length)

        def _read_form(self, cap: int) -> Optional[Dict[str, List[str]]]:
            """Read + parse a urlencoded form body, or None if missing/oversized."""
            body = self._read_body(cap)
            if body is None:
                return None
            return urllib.parse.parse_qs(body.decode("utf-8", "replace"),
                                         keep_blank_values=True)

        def _send_download(self, filename: str, text: str) -> None:
            payload = text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self._security_headers()
            # A quoted ASCII filename: a fixed literal, or one carrying a payout id
            # (payout_id_of matched it against a strict p-<digits>-<a-z0-9> pattern)
            # or a run id (32 hex chars).
            self.send_header("Content-Disposition",
                             f'attachment; filename="{filename}"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        # -- report with an app nav bar injected -----------------------------
        def _active_results_path(self):
            """The live run's results file if a send has started, else the
            startup ``--results`` file. So /report follows the GUI run."""
            if run_manager.results_path is not None:
                return run_manager.results_path
            return results_path

        def _busy_path(self) -> Optional[Path]:
            """The in-flight run's results file (never opened while it runs)."""
            return run_manager.results_path if run_manager.is_running() else None

        def _runs_id(self, path) -> Optional[str]:
            """The run id when ``path`` is a GUI results file in runs/, else None
            (e.g. a CLI ``--results`` file kept elsewhere)."""
            rid = runs_mod.run_id_for(path) if path else None
            rp = runs_mod.results_path_for_run_id(config_path, rid) if rid else None
            try:
                return rid if rp is not None and os.path.samefile(rp, path) else None
            except OSError:
                return None

        def _resume_form(self, path) -> str:
            """"Resume this run": the run's own payout, rebuilt from its results
            file, posted to the normal Review (not a send). Offered only when a
            resume would send something and the rebuilt CSV hashes to this very
            file, so it can only continue this run."""
            try:
                records = _records_for(path)
            except Exception:
                return ""
            if not any(r.status in ("", STATUS_FAILED) for r in records):
                return ""
            rebuilt = payout_rows_to_csv([r.row for r in records])
            if runs_mod.results_path_for_payout(config_path, rebuilt).name != Path(path).name:
                return ""
            # An unfinished run's main action.
            return ('<form method="post" action="/review">'
                    f'<textarea name="payout_csv" hidden>{_esc(rebuilt)}</textarea>'
                    '<button class="btn" type="submit">Resume this run</button></form>')

        def _again_form(self, path) -> str:
            """"Pay these people again" on a run whose EVERY row is paid: the
            run's own payout posted to the normal Review as Review's own "Pay
            these people again" (``new_payout=1``: the same rows under a fresh
            payout id - a new payout, reviewed and sent as usual; never a
            send). Never offered while any row is unpaid, failed, held, moved
            or given up, and only when the rebuilt CSV hashes to this very run."""
            try:
                records = _records_for(path)
            except Exception:
                return ""
            if not can_pay_again(r.status for r in records):
                return ""
            rebuilt = payout_rows_to_csv([r.row for r in records])
            if runs_mod.results_path_for_payout(config_path, rebuilt).name != Path(path).name:
                return ""
            return ('<form method="post" action="/review">'
                    f'<textarea name="payout_csv" hidden>{_esc(rebuilt)}</textarea>'
                    '<input type="hidden" name="new_payout" value="1">'
                    '<button class="btn ghost" type="submit">Pay these people again</button></form>')

        def _stop_control(self, starting: bool = False) -> str:
            """The live run's Stop button (it stops after the payment it is
            on; while starting, before the first), or, once pressed, the words
            saying it took. The form names its run, so it stops only that one."""
            if run_manager.stopping:
                words = ("Stopping&hellip;" if starting
                         else "Stopping after this payment&hellip;")
                return f'<span class="k-work">{words}</span>'
            return ('<form method="post" action="/stop">'
                    f'<input type="hidden" name="run" value="{run_manager.run_no}">'
                    '<button class="btn" type="submit">Stop</button></form>')

        def _fix_link(self, path, run_id: Optional[str]) -> str:
            """"Fix failed rows" when the run has rows that definitely did not
            go out (failed / skipped, ``held.movable``). Opens a confirm page;
            never sends."""
            try:
                records = _records_for(path)
            except Exception:
                return ""
            if not run_id or not any(held_mod.movable(r.status, r.error)
                                     for r in records):
                return ""
            return (f'<span class="sep">&middot;</span>'
                    f'<a href="/fix/{_esc(run_id)}">Fix failed rows</a>')

        def _report_html(self, run_path: Optional[Path] = None) -> str:
            for attempt in range(10):
                try:
                    return self._report_html_once(run_path)
                except OSError:
                    # The runner is replacing the results file this instant.
                    time.sleep(0.05 * (attempt + 1))
            return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
                    '<meta http-equiv="refresh" content="1"><title>Kesa</title>'
                    '<link rel="stylesheet" href="/static/app.css"></head><body>'
                    '<div class="wrap"><p class="muted">Updating&hellip;</p></div>'
                    '</body></html>')

        def _report_html_once(self, run_path: Optional[Path] = None) -> str:
            """The report page: the live/last run, or ``run_path`` (one past run
            named by ``/report/<run id>``, read-only)."""
            active = run_path if run_path is not None else self._active_results_path()
            # Read the run state ONCE so the page cannot mix two states mid-flip.
            state = run_manager.state
            # A preflight refusal (e.g. balance too low) means nothing was sent
            # and - when it failed before the first row - no results file exists.
            # Surface it clearly rather than showing an empty report.
            err_banner = ""
            own = (run_manager.results_path is not None and active is not None
                   and Path(active) == Path(run_manager.results_path))
            if (run_path is None and state == "error" and run_manager.preflight is not None
                    and not run_manager.is_running()      # none started since
                    and (run_manager.review_form.get("payout_csv") or [""])[0].strip()):
                # The runner's preflight refused (balance, a changed payout, the
                # fee setting): nothing was sent. Back to Review, with why.
                status, page = handle_review(run_manager.review_form, config_path,
                                             current_key_file(), self._prefs(),
                                             error=run_manager.error_message)
                if status == 200:
                    return page
            if (run_path is None or own) and state == "error" and run_manager.error_message:
                nothing = (" <b>Nothing was sent.</b>"
                           if run_manager.preflight is not None else "")
                err_banner = (f'<div class="run-err">{_esc(run_manager.error_message)}'
                              f'{nothing}</div>')

            if active and Path(active).exists():
                # When this file is the in-process run, its state (not the file's
                # rows) decides whether the page is still live.
                own_run = (run_manager.results_path is not None
                           and Path(active) == Path(run_manager.results_path))
                # A past run in runs/ (``/report/<run id>``) that is not this
                # process's live run is not running: no LIVE badge, no refresh.
                # The run's id when the file is a GUI run in runs/: it enables the
                # wallet-check links on held rows and "Resume this run", both
                # only while nothing is in flight.
                run_rid = self._runs_id(active)
                if own_run:
                    run_active = state == "running"
                else:
                    run_active = (False if (run_path is not None or run_rid)
                                  else None)
                idle = run_rid is not None and state != "running"
                # The report is also a standalone receipt; in the app it gets the
                # nav bar, its download / resume links and any error banner.
                rid = runs_mod.run_id_for(active) if run_path is not None else None
                dl_href = f"/results/{rid}.csv" if rid else "/results.csv"
                # A fully paid run ends on its receipt: the download is its main
                # button. "Pay these people again" waits, quiet, under the table,
                # so a reflex click on the highlighted button never pays everyone
                # twice (nor does a click meant for Stop as the run finishes).
                try:
                    all_paid = (not (own_run and run_active) and
                                can_pay_again(r.status for r in _records_for(active)))
                except Exception:
                    all_paid = False
                dl_cls = ' class="btn"' if all_paid else ""
                acts = ((self._resume_form(active) if idle else "")
                        + (self._stop_control() if own_run and run_active else "")
                        + f'<a{dl_cls} href="{dl_href}">Download results CSV</a>'
                        + (self._fix_link(active, run_rid) if idle else ""))
                return render_report_page(active, run_active=run_active,
                                          held_run_id=run_rid if idle else None,
                                          app_actions=acts, app_banner=err_banner,
                                          app_after=(self._again_form(active)
                                                     if idle else ""),
                                          working=(run_manager.working
                                                   if own_run and run_active else None),
                                          wallet=str(self._prefs().get("wallet") or "Blink"),
                                          stopped_unsent=(
                                              getattr(run_manager.summary,
                                                      "stopped_unsent", None)
                                              if own_run and not run_active else None))
            if err_banner:
                body = (err_banner
                        + '<p class="note" style="margin-top:18px">'
                        '<a href="/build">&larr; Build a payout</a> &middot; '
                        '<a href="/">Home</a></p>')
                return _shell("Run stopped", body, active="report", prefs=self._prefs())
            if state == "running" and run_path is None:
                # The send redirect lands here at once, but the run reads the
                # balance (and checks held rows) BEFORE its results file exists.
                # Show the payout (all pending) and what the run is doing, so it
                # never looks hung (never "No run loaded" while the batch pays);
                # the live report takes over, in place, at the first write.
                return render_starting_page(run_manager.rows or [], run_manager.results_path,
                                            working=run_manager.working,
                                            app_actions=self._stop_control(starting=True))
            body = ('<h1>No run loaded</h1>'
                    '<p class="lede">There is no payout run to show yet. '
                    '<a href="/build">Build a payout</a>, review the dry-run, '
                    'then send it; its live report appears here.</p>')
            return _shell("Report", body, active="report", prefs=self._prefs())

        def _run_path_from_url(self, path: str, prefix: str, suffix: str = ""
                               ) -> Optional[Path]:
            """``/report/<run id>`` or ``/results/<run id>.csv`` -> an EXISTING
            results file in ``runs/``, else None. The id is strictly
            validated, so a URL can never name any other file."""
            rid = path[len(prefix):]
            if suffix:
                if not rid.endswith(suffix):
                    return None
                rid = rid[:-len(suffix)]
            rp = runs_mod.results_path_for_run_id(config_path, rid)
            return rp if rp is not None and rp.is_file() else None

        def _send_report(self, run_path: Optional[Path] = None) -> None:
            """Serve /report. It is a self-contained document with one trusted,
            fixed inline <script> (scroll preservation) and inline styles; give
            that script a per-response nonce so CSP stays strict (no unsafe-inline
            for scripts) while the standalone receipt file keeps working offline.
            """
            page = self._report_html(run_path)
            if "<script>" in page:
                nonce = secrets.token_urlsafe(16)
                page = page.replace("<script>", f'<script nonce="{nonce}">', 1)
                csp = _CSP.replace("script-src 'self'",
                                   f"script-src 'self' 'nonce-{nonce}'")
            else:
                csp = _CSP
            self._send_html(200, page, csp=csp)

        # -- GET -------------------------------------------------------------
        def do_GET(self):  # noqa: N802
            if not self._host_ok():
                self._reject_html(403, "Unexpected Host header for a local app.")
                return
            if not self._fetch_site_ok():
                self._reject_html(403, "Request from another site.")
                return
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path == "/static/app.css":
                self._send_static(_PAGE_CSS, "text/css; charset=utf-8")
                return
            if path == "/static/app.js":
                self._send_static(_APP_JS, "text/javascript; charset=utf-8")
                return
            if path in _STATIC_FILES:
                self._send_asset(*_STATIC_FILES[path])
                return
            # Everything else needs the launch secret (cookie), set from ?k=.
            query = urllib.parse.parse_qs(self.path.partition("?")[2])
            if "k" in query:
                self._open_with_secret(path, query)
                return
            if not self._session_ok():
                self._refuse_session()
                return
            prefs = self._prefs()
            if path == "/":
                self._send_html(200, render_home_page(
                    config_path, current_key_file(), results_path, prefs,
                    notice=current_draft_notice(config_path, back="home",
                                                busy=self._busy_path()),
                    attention=attention_line(config_path, busy=self._busy_path())))
            elif path == "/api/check-progress":
                # How far a Check addresses in flight has got (display only).
                cid = (query.get("id") or [""])[0]
                got = _CHECK_PROGRESS.get(cid)
                self._send_json(200, {"done": got[0], "total": got[1]} if got else {})
            elif path == "/runs":
                self._send_html(200, render_runs_page(
                    config_path, prefs, busy=self._busy_path(),
                    running=run_manager.is_running()))
            elif path == "/settings":
                query = urllib.parse.parse_qs(self.path.partition("?")[2])
                saved = query.get("saved", ["0"])[0] == "1"
                just = None
                if query.get("connected", ["0"])[0] == "1" and last_connect:
                    just = dict(last_connect)
                    last_connect.clear()
                self._send_html(200, render_settings_page(config_path, current_key_file(),
                                                          prefs, saved=saved,
                                                          just_connected=just))
            elif path == "/docs":
                self._send_html(200, render_docs_page("about", prefs))
            elif path.startswith("/docs/"):
                topic = path[len("/docs/"):]
                self._send_html(200, render_docs_page(topic, prefs))
            elif path == "/report":
                self._send_report()
            elif path.startswith("/report/"):
                rp = self._run_path_from_url(path, "/report/")
                if rp is None:
                    self._send_html(404, _error_page("No such run.", prefs,
                                                      title="Not found", heading="No results",
                                                      active=""))
                else:
                    self._send_report(rp)
            elif path.startswith("/resolve/"):
                # The confirm page for one held row. Read-only; only POST /resolve
                # can change the row.
                rid, _, idx = path[len("/resolve/"):].partition("/")
                query = urllib.parse.parse_qs(self.path.partition("?")[2])
                status, page = handle_resolve_get(
                    config_path, rid, idx, (query.get("as") or [""])[0], prefs,
                    run_manager)
                self._send_html(status, page)
            elif path.startswith("/fix/"):
                # The confirm page for "Fix failed rows". Read-only; only
                # POST /fix moves rows (and it never sends).
                rid = path[len("/fix/"):]
                status, page = handle_fix_get(config_path, rid, prefs, run_manager)
                self._send_html(status, page)
            elif path.startswith("/check/"):
                # The password page to ask Blink about one held row. Read-only;
                # only POST /check can record the wallet's answer.
                rid, _, idx = path[len("/check/"):].partition("/")
                status, page = handle_check_get(config_path, rid, idx, prefs,
                                                run_manager)
                self._send_html(status, page)
            elif path.startswith("/results/"):
                rp = self._run_path_from_url(path, "/results/", ".csv")
                text = None
                if rp is not None:
                    text = _read_text_retrying(rp)
                if text is None:
                    self._send_html(404, _error_page("No such run.", prefs,
                                                      title="Not found", heading="No results",
                                                      active=""))
                else:
                    self._send_download(f"kesa-results-{runs_mod.run_id_for(rp)}.csv", text)
            elif path == "/results.csv":
                active = self._active_results_path()
                if active and Path(active).exists():
                    text = _read_text_retrying(Path(active))
                    if text is None:
                        self._send_html(404, _error_page("Could not read the results file.",
                                                          prefs, title="Not found",
                                                          heading="No results", active=""))
                        return
                    self._send_download("kesa-results.csv", text)
                else:
                    self._send_html(404, _error_page("No results file yet.", prefs,
                                                      title="Not found", heading="No results",
                                                      active=""))
            elif path == "/build":
                # ?draft=<id> continues that draft (the id is strictly validated
                # by kesa/drafts.py before it names any file).
                query = urllib.parse.parse_qs(self.path.partition("?")[2])
                did = (query.get("draft") or [""])[0]
                if did:
                    page = render_draft_continue(config_path, did, prefs,
                                                 busy=self._busy_path(), key_file=current_key_file())
                else:
                    page = render_build_entry(config_path, prefs, busy=self._busy_path())
                self._send_html(200, page)
            else:
                self._send_html(404, _error_page("Not found.", prefs,
                                                  title="Not found", heading="Page not found",
                                                  active=""))

        # -- POST ------------------------------------------------------------
        # Every state-changing POST is guarded by the Host/Origin checks and the
        # per-session token (403 without a valid one). The ONLY POST routes are
        # read-only or config: /upload (dry-run preview), /build, /build/download,
        # /preview, /review, /settings, /api/setup, /api/draft, /resolve (marks
        # one held row; never sends), /stop (asks the run in flight to stop after the
        # payment it is on; never sends), /draft/discard, /check (asks the wallet about one
        # held row, read-only; never sends) - plus the ONE money route, /send,
        # with its own confirm + password gates.
        def do_POST(self):  # noqa: N802
            if not self._host_ok():
                self._reject_html(403, "Unexpected Host header for a local app.")
                return
            if not self._fetch_site_ok():
                self._reject_html(403, "Request from another site.")
                return
            if not self._session_ok():
                self._refuse_session()
                return
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path == "/upload":
                body = self._read_body(_MAX_UPLOAD_BYTES)
                if body is None:
                    self._send_html(400, _error_page("Missing or oversized upload body.",
                                                      self._prefs()))
                    return
                content_type = self.headers.get("Content-Type", "")
                token_value = multipart_field_value(content_type, body, _TOKEN_FIELD)
                reason = self._auth_fail_reason(token_value)
                if reason:
                    self._reject_html(403, reason)
                    return
                busy = run_manager.results_path if run_manager.is_running() else None
                status, page = handle_upload(content_type, body, self._prefs(),
                                             config_path=config_path, key_file=current_key_file(),
                                             busy_path=busy)
                self._send_html(status, page)
            elif path == "/build":
                form = self._read_form(_MAX_UPLOAD_BYTES)
                if form is None:
                    self._send_html(400, _error_page("Bad or oversized build form.",
                                                      self._prefs()))
                    return
                reason = self._auth_fail_reason((form.get(_TOKEN_FIELD) or [""])[0])
                if reason:
                    self._reject_html(403, reason)
                    return
                built: List[str] = []
                page = handle_build(form, config_path, self._prefs(),
                                    busy=self._busy_path(), key_file=current_key_file(),
                                    built_url=built)
                if built:
                    self._redirect(built[0])      # Review at its own GET address
                else:
                    self._send_html(200, page)
            elif path == "/build/download":
                form = self._read_form(_MAX_UPLOAD_BYTES)
                if form is None:
                    self._send_html(400, _error_page("Bad or oversized request.",
                                                      self._prefs()))
                    return
                reason = self._auth_fail_reason((form.get(_TOKEN_FIELD) or [""])[0])
                if reason:
                    self._reject_html(403, reason)
                    return
                csv_text = (form.get("payout_csv") or [""])[0]
                try:
                    rows = _rows_from_csv_text(csv_text)
                except (CsvError, UnicodeDecodeError) as exc:
                    self._send_html(400, _error_page(str(exc), self._prefs()))
                    return
                pid = payout_id_of([r.row_id for r in rows])
                name = f"kesa-payout-{pid}.csv" if pid else "payout.csv"
                self._send_download(name, payout_rows_to_csv(rows))
            elif path == "/review":
                form = self._read_form(_MAX_UPLOAD_BYTES)
                if form is None:
                    self._send_html(400, _error_page("Bad or oversized request.",
                                                      self._prefs()))
                    return
                reason = self._auth_fail_reason((form.get(_TOKEN_FIELD) or [""])[0])
                if reason:
                    self._reject_html(403, reason)
                    return
                busy = run_manager.results_path if run_manager.is_running() else None
                again: List[str] = []
                # Check addresses: the waiting page asks for the count under
                # the id it sent (GET /api/check-progress).
                cid = (form.get("check_id") or [""])[0]
                counted = (form.get("resolve") or [""])[0] == "1" and _CHECK_PROGRESS.start(cid)
                try:
                    status, page = handle_review(
                        form, config_path, current_key_file(), self._prefs(),
                        busy_path=busy, review_url=again,
                        check_progress=((lambda d, t: _CHECK_PROGRESS.tell(cid, d, t))
                                        if counted else None))
                finally:
                    if counted:
                        _CHECK_PROGRESS.finish(cid)
                if status == 200 and again:
                    self._redirect(again[0])      # the new payout's own Review
                else:
                    self._send_html(status, page)
            elif path == "/send":
                # The ONE money route. Guarded exactly like every other POST
                # (Host + Origin + per-session token), then handle_send adds the
                # explicit-confirm gate and the password unlock before any send.
                form = self._read_form(_MAX_UPLOAD_BYTES)
                if form is None:
                    self._send_html(400, _error_page("Bad or oversized request.",
                                                      self._prefs()))
                    return
                reason = self._auth_fail_reason((form.get(_TOKEN_FIELD) or [""])[0])
                if reason:
                    self._reject_html(403, reason)
                    return
                key_path, why = strict_key_file()
                if key_path is None:
                    self._send_html(400, _error_page(why, self._prefs()))
                    return
                result, payload = handle_send(form, config_path, key_path,
                                              self._prefs(), run_manager)
                if result == "redirect":
                    self._redirect(payload)
                else:
                    self._send_html(result, payload)
            elif path == "/resolve":
                # Mark ONE held row after the user's wallet check. Guarded like
                # every other POST (Host + Origin + session token); handle_resolve
                # adds the confirm tick, the password for "didn't go out", and the
                # run lock. Never sends.
                form = self._read_form(_MAX_FORM_BYTES)
                if form is None:
                    self._send_html(400, _error_page("Bad or oversized request.",
                                                      self._prefs()))
                    return
                reason = self._auth_fail_reason((form.get(_TOKEN_FIELD) or [""])[0])
                if reason:
                    self._reject_html(403, reason)
                    return
                key_path, why = strict_key_file()
                if key_path is None:
                    self._send_html(400, _error_page(why, self._prefs()))
                    return
                result, payload = handle_resolve(form, config_path, key_path,
                                                 self._prefs(), run_manager)
                if result == "redirect":
                    self._redirect(payload)
                else:
                    self._send_html(result, payload)
            elif path == "/stop":
                # Stop the run in flight after the payment it is on. Guarded
                # like every other POST. Never sends; resume carries on.
                form = self._read_form(_MAX_FORM_BYTES)
                if form is None:
                    self._send_html(400, _error_page("Bad or oversized request.",
                                                      self._prefs()))
                    return
                reason = self._auth_fail_reason((form.get(_TOKEN_FIELD) or [""])[0])
                if reason:
                    self._reject_html(403, reason)
                    return
                try:
                    run_no = int((form.get("run") or [""])[0])
                except ValueError:
                    run_no = -1               # not a Stop form of any run: ignored
                run_manager.request_stop(run_no)
                self._redirect("/report")
            elif path == "/draft/discard":
                # Delete the current draft. Guarded like every other POST.
                form = self._read_form(_MAX_FORM_BYTES)
                if form is None:
                    self._send_html(400, _error_page("Bad or oversized request.",
                                                      self._prefs()))
                    return
                reason = self._auth_fail_reason((form.get(_TOKEN_FIELD) or [""])[0])
                if reason:
                    self._reject_html(403, reason)
                    return
                self._redirect(handle_draft_discard(form, config_path))
            elif path == "/fix":
                # Move a run's failed rows to a new payout. Guarded like every
                # other POST; handle_fix holds the run lock. Never sends.
                form = self._read_form(_MAX_UPLOAD_BYTES)
                if form is None:
                    self._send_html(400, _error_page("Bad or oversized request.",
                                                      self._prefs()))
                    return
                reason = self._auth_fail_reason((form.get(_TOKEN_FIELD) or [""])[0])
                if reason:
                    self._reject_html(403, reason)
                    return
                result, payload = handle_fix(form, config_path, self._prefs(),
                                             run_manager)
                if result == "redirect":
                    self._redirect(payload)
                else:
                    self._send_html(result, payload)
            elif path == "/check":
                # Ask Blink about ONE held row (read-only) and record a definite
                # answer. Guarded like every other POST; handle_check adds the
                # password unlock and the run lock. Never sends.
                form = self._read_form(_MAX_FORM_BYTES)
                if form is None:
                    self._send_html(400, _error_page("Bad or oversized request.",
                                                      self._prefs()))
                    return
                reason = self._auth_fail_reason((form.get(_TOKEN_FIELD) or [""])[0])
                if reason:
                    self._reject_html(403, reason)
                    return
                key_path, why = strict_key_file()
                if key_path is None:
                    self._send_html(400, _error_page(why, self._prefs()))
                    return
                result, payload = handle_check(form, config_path, key_path,
                                               self._prefs(), run_manager)
                if result == "redirect":
                    self._redirect(payload)
                else:
                    self._send_html(result, payload)
            elif path == "/settings":
                body = self._read_body(_MAX_FORM_BYTES)
                if body is None:
                    self._send_html(400, _error_page("Bad settings form.", self._prefs()))
                    return
                form = urllib.parse.parse_qs(body.decode("utf-8", "replace"),
                                             keep_blank_values=True)
                reason = self._auth_fail_reason((form.get(_TOKEN_FIELD) or [""])[0])
                if reason:
                    self._reject_html(403, reason)
                    return
                ok, err = handle_save_preferences(form, config_path)
                if ok:
                    self._redirect("/settings?saved=1")
                else:
                    self._send_html(
                        200, render_settings_page(config_path, current_key_file(),
                                                  self._prefs(), error=err))
            elif path == "/api/setup":
                self._handle_json_post(connect_and_remember)
            elif path == "/api/change-password":
                self._handle_json_post(
                    lambda payload: changing_key_file(
                        lambda kf: handle_change_password(payload, kf, run_manager)))
            elif path == "/api/remove-wallet":
                self._handle_json_post(
                    lambda payload: changing_key_file(
                        lambda kf: handle_remove_wallet(payload, kf, run_manager)))
            elif path == "/api/import-kind":
                self._handle_json_post(
                    lambda payload: handle_import_kind(payload, config_path,
                                                       busy=self._busy_path()),
                    cap=_MAX_UPLOAD_BYTES)
            elif path == "/api/draft":
                # The builder's rows, saved as the draft while typing. Builds
                # nothing and never sends (see handle_draft_autosave).
                self._handle_json_post(
                    lambda payload: handle_draft_autosave(payload, config_path,
                                                          busy=self._busy_path()),
                    cap=_MAX_UPLOAD_BYTES)
            else:
                self._send_html(404, _error_page("Not found.", self._prefs(),
                                                  title="Not found", heading="Page not found",
                                                  active=""))

        def _handle_json_post(self, fn, cap: int = _MAX_FORM_BYTES):
            # JSON POSTs carry the token in the X-Kesa-Token header (a custom
            # header a cross-site form cannot set); check it before reading more.
            reason = self._auth_fail_reason(self.headers.get(_TOKEN_HEADER))
            if reason:
                self._send_json(403, {"ok": False, "error": reason})
                return
            body = self._read_body(cap)
            if body is None:
                self._send_json(400, {"ok": False, "error": "Missing or oversized request."})
                return
            try:
                payload = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send_json(400, {"ok": False, "error": "Invalid request body."})
                return
            if not isinstance(payload, dict):
                self._send_json(400, {"ok": False, "error": "Invalid request body."})
                return
            status, data = fn(payload)
            self._send_json(status, data)

        def do_HEAD(self):  # noqa: N802
            self.do_GET()

    return KesaHandler


# Seconds a connection may sit idle before its request thread gives up.
REQUEST_TIMEOUT = 60

# Seconds one request may take to arrive in full (request line, headers and
# body), counted from when the connection starts waiting for it. This app's own
# pages send theirs at once; a client dripping a byte every few seconds is cut
# off here instead of holding a thread (and the desktop app's exit) for ever.
REQUEST_DEADLINE = 60

# Connections open at once. A browser or the window uses a handful. Past this,
# the oldest connection still waiting for its request is closed to make room
# (none is ever cut while its request is being handled).
MAX_CONNECTIONS = 32
# Seconds a connection may wait for its request before a new one, at the cap,
# may close it to make room.
EVICT_AFTER = 1.0


class _DeadlineReader(io.RawIOBase):
    """A request socket's reads, each limited to what is left of the handler's
    request deadline (and never longer than its idle timeout)."""

    def __init__(self, handler: "_DeadlineHandler"):
        self._handler = handler
        self._sock = handler.connection

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        idle = self._handler.timeout
        left = self._handler.read_deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("the request took too long to arrive")
        self._sock.settimeout(left if idle is None else min(left, idle))
        try:
            return self._sock.recv_into(b)
        finally:
            self._sock.settimeout(idle)       # writes keep the idle timeout


class _DeadlineHandler(BaseHTTPRequestHandler):
    """A request handler whose reads share one deadline per request, and that
    tells a ``_LoopbackServer`` when it is only waiting for a request (so a
    closing app may drop it) and when it is handling one (never dropped)."""

    read_deadline = 0.0

    def setup(self):
        super().setup()
        self.rfile.close()
        self.rfile = io.BufferedReader(_DeadlineReader(self))

    def handle_one_request(self):
        server = self.server
        if getattr(server, "closing", False):
            self.close_connection = True      # the app is closing: no more requests
            return
        self.read_deadline = time.monotonic() + REQUEST_DEADLINE
        mark = getattr(server, "mark_connection", None)
        if mark is not None:
            mark(self.request, "waiting")
        try:
            super().handle_one_request()
        except ConnectionError:
            dropped = getattr(server, "was_dropped", None)
            if not (getattr(server, "closing", False)
                    or (dropped is not None and dropped(self.request))):
                raise
            self.close_connection = True      # dropped by this server: quietly
        if getattr(server, "closing", False):
            self.close_connection = True

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        mark = getattr(self.server, "mark_connection", None)
        if mark is not None and not mark(self.request, "busy"):
            self.close_connection = True      # dropped while its headers arrived
            return False
        return True


class _LoopbackServer(ThreadingHTTPServer):
    """The app's server: one copy per port.

    Python's HTTP server sets SO_REUSEADDR, which on Windows lets a second
    process bind a port another one is already listening on - no error, and
    requests then go to either copy. On Windows the port is taken exclusively
    instead (a second ``kesa serve`` fails to start); elsewhere SO_REUSEADDR
    never allows two listeners, so it stays (a quick restart can rebind).

    It also keeps count of its connections: at most ``max_connections`` at
    once (a new one closes the oldest that is only waiting for a request), and
    ``drop_waiting`` lets a closing app end the ones only waiting (never one
    being handled)."""

    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False
    max_connections = MAX_CONNECTIONS

    def __init__(self, *args, **kwargs):
        self._conns: Dict[object, str] = {}   # socket -> "waiting" / "busy" / "dropped"
        self._since: Dict[object, float] = {}  # socket -> when it was accepted
        self._conns_cv = threading.Condition()
        self.closing = False
        super().__init__(*args, **kwargs)

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def verify_request(self, request, client_address) -> bool:
        with self._conns_cv:
            if self.closing:
                return False                  # closed at once, no thread
            if len(self._conns) >= 2 * self.max_connections:
                return False                  # dropped ones are still closing
            live = [c for c, st in self._conns.items() if st != "dropped"]
            if len(live) >= self.max_connections:
                # Full: the oldest connection that has waited a while for its
                # request makes room (that request was never handled), so a
                # program holding idle sockets can't keep this app's window
                # out. A brand-new one is left to send its request, so a flood
                # of fresh connections is refused instead of pushing out the
                # window's. Refused too when every connection is busy.
                now = time.monotonic()
                oldest = next((c for c in live if self._conns[c] == "waiting"
                               and now - self._since.get(c, now) >= EVICT_AFTER), None)
                if oldest is None:
                    return False
                self._drop(oldest)
            self._conns[request] = "waiting"
            self._since[request] = time.monotonic()
        return True

    def _drop(self, sock) -> None:
        """Close a connection only waiting for a request (caller holds the lock)."""
        self._conns[sock] = "dropped"
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            with self._conns_cv:
                self._since.pop(request, None)
                if self._conns.pop(request, None) is not None:
                    self._conns_cv.notify_all()

    def was_dropped(self, request) -> bool:
        with self._conns_cv:
            return self._conns.get(request) == "dropped"

    def mark_connection(self, request, state: str) -> bool:
        """A handler's connection is now "waiting" or "busy". False when it
        was dropped meanwhile: its request must not be handled."""
        with self._conns_cv:
            if self._conns.get(request, state) == "dropped":
                return False
            if request in self._conns:
                self._conns[request] = state
            return True

    def connection_count(self) -> int:
        with self._conns_cv:
            return len(self._conns)

    def drop_waiting(self, grace: float, may_drop) -> None:
        """For a closing app, after ``shutdown()``: no new connection or request
        is taken; a request being handled finishes. Waits up to ``grace``
        seconds for every connection to end, then, if ``may_drop()`` (no run
        in flight), closes those still only waiting for a request."""
        end = time.monotonic() + grace
        with self._conns_cv:
            self.closing = True
            while self._conns:
                left = end - time.monotonic()
                if left <= 0:
                    break
                self._conns_cv.wait(left)
            if not self._conns:
                return
        if not may_drop():
            return
        with self._conns_cv:
            for sock, state in list(self._conns.items()):
                if state == "waiting":
                    self._drop(sock)


class PortInUse(OSError):
    """Another program (often Kesa itself) already listens on the port."""


def build_server(results_path: Optional[str | Path] = None,
                 port: int = DEFAULT_PORT,
                 config_path: Optional[str | Path] = None,
                 key_file: Optional[str | Path] = None,
                 run_manager: Optional["RunManager"] = None) -> "_LoopbackServer":
    """Create (but do not start) the loopback-only HTTP server.

    Always binds HOST (127.0.0.1). Pass port=0 for an ephemeral port (tests do).
    ``config_path`` defaults to ``kesa.toml`` in the CWD; ``key_file`` (None)
    follows the one rule, app_key_file, on each request. ``run_manager`` is injectable (a test may
    pass a synchronous one for deterministic sends); production leaves it None and
    a fresh background-threaded RunManager is created.
    """
    if config_path is None:
        config_path = Path.cwd() / DEFAULT_CONFIG_NAME
    handler = make_handler(results_path, config_path, key_file, run_manager)
    handler.timeout = REQUEST_TIMEOUT
    try:
        return _LoopbackServer((HOST, port), handler)
    except OSError as exc:
        # EADDRINUSE; on Windows WSAEADDRINUSE (10048), or WSAEACCES (10013)
        # when another program holds the port exclusively.
        if (exc.errno not in (errno.EADDRINUSE, 10048, 10013)
                and getattr(exc, "winerror", None) not in (10048, 10013)):
            raise
        raise PortInUse(
            f"Port {port} is already in use. If Kesa is already running, use its "
            f"window or the link it printed; otherwise start it with --port "
            f"<another number>.") from exc


def app_url(httpd: "_LoopbackServer") -> str:
    """The link that opens this launch of the app (it carries the launch secret)."""
    secret = httpd.RequestHandlerClass.launch_secret
    return f"http://{HOST}:{httpd.server_address[1]}/?k={secret}"


def serve(results_path: Optional[str | Path] = None, port: int = DEFAULT_PORT,
          config_path: Optional[str | Path] = None,
          key_file: Optional[str | Path] = None) -> None:
    """Start the app and block until interrupted."""
    if config_path is None:
        config_path = Path.cwd() / DEFAULT_CONFIG_NAME
    httpd = build_server(results_path, port, config_path, key_file)
    bound_port = httpd.server_address[1]
    print(f"  Kesa app – local only (127.0.0.1), hardened. Sending is behind an")
    print(f"             explicit confirm + your key password (dry-run first).")
    print(f"  Open      : {app_url(httpd)}")
    print(f"              (this link only: it carries a secret for this launch;")
    print(f"               keep it to yourself)")
    if results_path:
        print(f"  Report for: {results_path}")
    print(f"  Config    : {config_path}")
    print(f"  Runs      : {runs_mod.runs_dir(config_path)}  (payment records – keep)")
    print(f"  Ctrl-C to stop.\n", flush=True)   # the link shows even when piped
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  Stopped.")
    finally:
        httpd.server_close()
