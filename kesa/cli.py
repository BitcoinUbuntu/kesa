"""Kesa command-line interface.

    kesa pay <file.csv>            # dry run: validate + resolve + print the plan
    kesa pay <file.csv> --confirm  # live: pay each row, write the results CSV

Dry-run is the default. A live send needs the explicit --confirm flag AND
configured credentials. Subcommands: pay, split (build a payout CSV from a
roster), key (manage the encrypted API key at rest), resolve (settle a held
row after a wallet check), serve (the local app, in a browser) and app (the
same app in its own window; needs pywebview).
"""

from __future__ import annotations

import argparse
import getpass
import os
import signal
import sys
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import List, Optional

from . import __version__
from . import held as held_mod
from . import runs
from .backends import available_backends, build_backend
from .backends import ALLOWED_API_HOSTS, api_url_ok
from .config import (DEFAULT_API_URL, DEFAULT_CONFIG_NAME, Config, ConfigError,
                     cli_config_path, configured_key_file, dump_settings,
                     flatten_settings, load_config, load_settings_file,
                     plaintext_key_in, blink_key_ok, settings_key_file)
from .csv_io import (RESULTS_AS_PAYOUT_MESSAGE, CsvError, check_new_rows, load_results,
                     parse_payouts)
from .keepawake import keep_awake
from .keystore import (KEY_FILE_BUSY, MIN_PASSWORD_LENGTH, WRONG_PASSWORD, Credential,
                       KeystoreError, default_key_path, key_file_lock,
                       read_credential, remove_keyfile, rotate_keyfile,
                       write_credential)
from .planner import format_plan
from .report import report_path_for
from .runlock import (REMOVE_WHILE_SENDING, RUN_MUTEX, run_live_on_this_machine,
                      windows_mutex)
from .runner import PreflightError, ResultsChangedError, run
from .serve import DEFAULT_PORT, PortInUse, serve
from .split import (SplitError, build_payout, default_out_path,
                    find_duplicate_addresses, new_payout_id, read_roster,
                    stamp_payout_id, write_payout)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kesa",
        description="Batch Lightning payouts from your own wallet. "
                    "A CSV of recipients in, each paid from your OWN wallet; an "
                    "annotated results CSV out. Dry-run by default.",
    )
    parser.add_argument("--version", action="version", version=f"kesa {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    pay = sub.add_parser("pay", help="pay a CSV of recipients")
    pay.add_argument("file", help="input CSV (columns: address, amount_sats, [memo], [id], [name])")
    pay.add_argument("--confirm", action="store_true",
                     help="actually send (without this it is a dry run)")
    pay.add_argument("--dry-run", action="store_true",
                     help="force dry run even if --confirm is given")
    pay.add_argument("--config", metavar="PATH",
                     help="config file (default: kesa.toml in the CWD if present, else "
                          "the Kesa app's); "
                          "the results file goes in runs/ beside it, as in the app")
    pay.add_argument("--backend", default=None, choices=available_backends(),
                     help="payment backend (default: the one saved by `kesa key set` "
                          "or the app, else blink)")
    pay.add_argument("--fee-buffer", type=int, metavar="SATS",
                     help="a flat fee buffer in sats for the balance precheck, instead "
                          "of the default 10 sats per payment + 1%% of the total")
    pay.add_argument("--wait", type=int, metavar="SECONDS",
                     help="seconds to wait before each payment after the first "
                          "(default: the saved setting, else 0)")
    pay.add_argument("--no-resolve", action="store_true",
                     help="skip the LUD-16 resolve/min-max check (not recommended)")
    pay.add_argument("--key-file", metavar="PATH",
                     help="encrypted key file to unlock for this send "
                          "(default: KESA_KEY_FILE, else key_file in the config, else kesa.key.enc beside it)")

    split = sub.add_parser(
        "split",
        help="turn a roster into a validated payout CSV ready for `kesa pay`",
        description="Build a payout CSV from a roster. With no --pot, every row "
                    "keeps its own amount_sats. With --pot, the pot is "
                    "split evenly, or by a shares/weight column if the roster has "
                    "one. Each build gets its own payout id (as in the app), so it "
                    "is a payout of its own. Pure computation, no network, no sends.",
    )
    split.add_argument("file", help="input roster CSV (needs an address column)")
    split.add_argument("--pot", type=int, metavar="SATS",
                       help="total sats to split across all recipients "
                            "(omit to use each row's own amount_sats)")
    split.add_argument("--memo", metavar="TEMPLATE",
                       help="memo template; {name} and {date} are substituted, "
                            'e.g. "Payout {date} - {name}"')
    split.add_argument("--date", metavar="YYYY-MM-DD",
                       help="value for {date} in the memo (default: today)")
    split.add_argument("--out", metavar="PATH",
                       help="payout CSV path (default: <input>.<payout id>.csv)")

    key = sub.add_parser("key", help="manage the encrypted API key at rest")
    keysub = key.add_subparsers(dest="key_command", metavar="<subcommand>")
    keyset = keysub.add_parser(
        "set",
        help="connect your wallet: a Blink API key (the wallet ID saved in kesa.toml) "
             "or an NWC connection string, encrypted under a password and checked "
             "with the wallet first")
    keyset.add_argument("--backend", default="blink", choices=available_backends(),
                        help="which wallet: blink (default) or nwc")
    keyset.add_argument("--key-file", metavar="PATH",
                        help="where to write the encrypted key "
                             "(default: KESA_KEY_FILE, else key_file in the config, else kesa.key.enc beside it)")
    keyset.add_argument("--config", metavar="PATH",
                        help="the settings file to save the wallet ID in "
                             "(default: kesa.toml here)")
    keyrotate = keysub.add_parser(
        "rotate",
        help="change the password protecting the encrypted key (re-encrypts it "
             "in place; also upgrades an old key file to the current KDF)")
    keyrotate.add_argument("--key-file", metavar="PATH",
                           help="encrypted key file to rotate "
                                "(default: KESA_KEY_FILE, else key_file in the config, else kesa.key.enc beside it)")
    keyrotate.add_argument("--config", metavar="PATH",
                           help="config file whose key file to rotate (default: "
                                "kesa.toml here)")
    keyremove = keysub.add_parser(
        "remove",
        help="delete the saved key from this computer (asks for its password; "
             "revoke it in your wallet too)")
    keyremove.add_argument("--key-file", metavar="PATH",
                           help="encrypted key file to delete "
                                "(default: the one a send unlocks)")
    keyremove.add_argument("--config", metavar="PATH",
                           help="config file whose key file to delete (default: kesa.toml "
                                "here)")

    resolve = sub.add_parser(
        "resolve",
        help="settle a HELD row (sending/unknown) after checking your wallet",
        description="Record what your wallet shows for one held row. 'sent' marks "
                    "it paid (never paid again). 'not-sent' marks it failed: the next "
                    "resume asks your wallet first and pays it again only if the wallet "
                    "confirms it didn't go out, or once it can no longer go through (up "
                    "to 30 days after it was sent: then mark it again). 'given-up' "
                    "means it is never sent from this payout (if it did go through, "
                    "paying the person again pays them twice). 'not-sent' and "
                    "'given-up' ask for your key password. Changes only that row; "
                    "never sends.")
    resolve.add_argument("file", help="results CSV")
    resolve.add_argument("row", help="the row's id, or #N for row number N "
                                      "(a bare number works when no id equals it)")
    resolve.add_argument("outcome", choices=list(held_mod.OUTCOMES),
                         help="what your wallet shows")
    resolve.add_argument("--config", metavar="PATH",
                         help="config file whose key file to unlock (default: kesa.toml here)")
    resolve.add_argument("--key-file", metavar="PATH",
                         help="encrypted key file "
                              "(default: KESA_KEY_FILE, else key_file in the config, else kesa.key.enc beside it)")

    serve = sub.add_parser(
        "serve",
        help="open the Kesa app in your browser (on this computer only, "
             "127.0.0.1): connect a wallet, build, review and send payouts",
    )
    serve.add_argument("--results", metavar="PATH",
                       help="results CSV to show on the report page (optional)")
    serve.add_argument("--config", metavar="PATH",
                       help="config file to read/write (default: kesa.toml in the CWD, "
                            "else the Kesa app's if it exists)")
    serve.add_argument("--key-file", metavar="PATH",
                       help="encrypted key file "
                            "(default: KESA_KEY_FILE, else key_file in the config, else kesa.key.enc beside it)")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT,
                       help=f"port to bind on 127.0.0.1 (default: {DEFAULT_PORT})")

    app = sub.add_parser(
        "app",
        help="open the Kesa app in its own window (config in your user folder; "
             "needs pywebview: pip install \"kesa[app]\")",
    )
    from .desktop import add_app_arguments
    add_app_arguments(app)
    return parser


def cmd_pay(args) -> int:
    emit = lambda m: print(m)

    cfg_path = runs.config_path_or_default(args.config)
    # A run's own results file in runs/ resumes that run (as the app's Resume
    # this run does); anything else is a payout.
    resume_of = runs.run_file_in_runs(cfg_path, args.file)
    try:
        with open(args.file, "r", encoding="utf-8-sig", newline="") as fh:
            payout_text = fh.read()
        rows = ([r.row for r in load_results(resume_of).values()] if resume_of
                else parse_payouts(payout_text))
        if not resume_of and not runs.results_path_for_payout(cfg_path,
                                                             payout_text).exists():
            check_new_rows(rows)      # a new payout: no formula cells or hidden text
    except FileNotFoundError:
        print(f"error: Input CSV not found: {args.file}", file=sys.stderr)
        return 2
    except UnicodeDecodeError:
        print("error: The file is not valid UTF-8 text.", file=sys.stderr)
        return 2
    except CsvError as exc:
        hint = (" Or give kesa pay the run's own file in runs/."
                if str(exc) == RESULTS_AS_PAYOUT_MESSAGE else "")
        print(f"error: {exc}{hint}", file=sys.stderr)
        return 2

    try:
        config = load_config(args.config, fee_buffer_override=args.fee_buffer,
                             wait_override=args.wait)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.backend:
        config.backend = args.backend

    live = args.confirm and not args.dry_run
    # The payout's one results file, the same one the app uses (runs/ beside
    # the config), so a run here resumes a run there and shares its lock.
    results_path = resume_of or runs.results_path_for_payout(cfg_path, payout_text)
    folder = runs.runs_dir(cfg_path)
    if folder.exists() and not folder.is_dir():
        print(f"error: Something named '{folder.name}' beside your config is not a "
              "folder. Move it, then try again.", file=sys.stderr)
        return 2

    # A NEW payout is checked against earlier runs exactly as the app's Review
    # does (the dry run is this command's Review); a resume, for people another
    # run paid after it last tried them. Another copy of an app payout, or an unfinished run this payout
    # repeats, or one that still owes someone in it: refused (the dry run
    # says so). People an earlier run paid or holds: one line.
    why = runs.ids_elsewhere(cfg_path, rows, own=results_path)   # resumes too, as Review
    if not results_path.exists():
        repeat = runs.find_repeat(cfg_path, payout_text, rows)
    else:
        # A resume: refused if another run paid someone it would pay after it
        # last tried them (payouts made before 17 Dec 2026 could do that).
        try:
            repeat = runs.paid_after(cfg_path, results_path, rows, load_results(results_path))
        except CsvError:
            repeat = None       # the run itself reports its unreadable file below
    blocked = why or (runs.repeat_words(repeat, cli=True) if runs.repeat_blocks(repeat) else "")
    if not why and repeat and (repeat["kind"] == "unfinished" or (
            repeat["kind"] == "owed" and (repeat["count"] or repeat.get("held")))):
        blocked += " " + runs.RESUME_HINT.format(path=folder / repeat["file"])
    if blocked:
        if live:
            print(f"error: {blocked} Nothing was sent.", file=sys.stderr)
            return 2
        print(f"  Note: {blocked} (A send would be refused.)")
    elif repeat:
        print(f"  Note: {runs.repeat_words(repeat, cli=True)}")

    if live:
        # The key only ever comes from the encrypted key file, unlocked with its
        # password. The decrypted key stays in memory for this run only; a wrong
        # password fails CLOSED here, before any backend is built.
        key_file = args.key_file or config.encrypted_key_path
        if key_file:
            try:
                # The file says which wallet it is for; it must be the one the
                # settings name, or nothing is built.
                config.use_credential(_unlock_key_file(Path(key_file)))
            except (KeystoreError, ConfigError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
        try:
            config.require_credentials()
        except ConfigError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    try:
        backend = build_backend(config)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        report_path = report_path_for(results_path)
        input_name = Path(args.file).name
        if not live:
            # Dry run: build the plan. The balance isn't read: the key stays
            # locked until --confirm asks for its password.
            fee = config.fee_policy
            plan, _ = run(rows, backend, results_path,
                          fee_buffer=fee, confirm=False,
                          resolve=not args.no_resolve, progress=emit,
                          input_name=input_name)
            # A live run looks each address up again just before paying it,
            # so its balance check counts the rows that failed here too.
            retry = plan.lookup_failed
            n_live = len(plan.to_pay) + len(retry)
            sats_live = plan.total_to_pay_sats + sum(it.row.amount_sats for it in retry)
            print(format_plan(plan, live=False, fee_buffer=fee.for_plan(plan),
                              balance=None, fee_basis=fee.basis(),
                              live_needed=(sats_live + fee.compute(n_live, sats_live)
                                           if retry else None)))
            if config.wait_seconds:
                print(f"  Wait between payments: {config.wait_seconds} s")
            print("  Balance not read – the key unlocks on --confirm.")
            print(f"  Plan preview: {report_path}")
            print("  This was a DRY RUN. Re-run with --confirm to send.\n")
            return 0

        # Live run.
        print(f"  Live report (open in a browser, it refreshes): {report_path}\n")
        if config.wait_seconds:
            print(f"  Waiting {config.wait_seconds} s before each payment after the first.\n")
        stop = threading.Event()
        try:
            # While it sends, the installer won't replace or remove Kesa, and
            # the computer won't sleep (the screen may still turn off).
            with windows_mutex(RUN_MUTEX), keep_awake(), _first_ctrl_c_stops(stop):
                plan, summary = run(rows, backend, results_path,
                                    fee_buffer=config.fee_policy, confirm=True,
                                    resolve=not args.no_resolve, progress=emit,
                                    input_name=input_name,
                                    wait_seconds=config.wait_seconds, stop=stop)
        except PreflightError as exc:
            print(f"\n  NOT STARTED: {exc}\n", file=sys.stderr)
            return 3
        except ResultsChangedError as exc:
            # Its message names the side file, if this run had to write one.
            print(f"\n  STOPPED: {exc}\n", file=sys.stderr)
            return 3

        # run() emitted the plan and the per-row lines live via `emit`.
        print("\n".join(summary.as_lines()))
        print(f"  Results written to: {results_path}")
        print(f"  Report: {report_path}\n")
        # Exit non-zero if anything needs a human (a stopped run: its resume).
        if (summary.unknown or summary.failed or summary.wallet_failed
                or summary.stopped_unsent):
            return 1
        return 0
    finally:
        backend.close()


STOPPING_MESSAGE = "\n  Stopping after this payment… (Ctrl-C again to quit now)\n"


@contextmanager
def _first_ctrl_c_stops(stop: threading.Event):
    """During a live run: the first Ctrl-C asks the run to stop after the
    payment it is on (``stop``: between rows, so no row is left held); a
    second one quits at once, as Ctrl-C always did. Off the main thread
    (signals can't be caught there) Ctrl-C keeps its usual meaning."""
    def on_ctrl_c(_signum, _frame):
        if stop.is_set():
            raise KeyboardInterrupt
        stop.set()
        try:
            # It runs wherever the main thread is, maybe mid-payment: the
            # first Ctrl-C must never raise there (that row would be held).
            sys.stderr.write(STOPPING_MESSAGE)
            sys.stderr.flush()
        except Exception:
            pass
    try:
        before = signal.signal(signal.SIGINT, on_ctrl_c)
    except ValueError:                        # not the main thread
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


def cmd_split(args) -> int:
    try:
        roster = read_roster(args.file)
        lines = build_payout(roster, pot=args.pot, memo_template=args.memo,
                             date=args.date)
    except SplitError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    # Every build is its own payout, as in the app: a fresh payout id on each
    # row (replacing any earlier stamp), so next month's split of the same
    # roster is a new payout - never a resume of this one.
    payout_id = new_payout_id()
    lines = stamp_payout_id(lines, payout_id)
    out_path = args.out or default_out_path(args.file, payout_id)
    write_payout(out_path, lines)

    # Paying one address twice can be deliberate, so this is a warning, not an
    # error: the file is still written and the exit code stays 0.
    for dup in find_duplicate_addresses(lines):
        print(
            f"  WARNING: {dup.address} appears {dup.count} times "
            f"({dup.total_sats:,} sats total). It will be paid once per row. "
            "Remove a row if that is not intended.",
            file=sys.stderr,
        )

    total = sum(line.amount_sats for line in lines)
    count = len(lines)
    print(f"  Payout {payout_id}: wrote {count} recipient{'s' if count != 1 else ''} "
          f"to {out_path}")
    print(f"  Total: {total:,} sats")
    if args.pot is not None:
        has_weights = any(r.weight is not None for r in roster)
        if not has_weights:
            base = total // count
            extra = total - base * count
            per_head = f"  Per recipient: {base:,} sats"
            if extra:
                noun = "recipient" if extra == 1 else "recipients"
                verb = "receives" if extra == 1 else "receive"
                per_head += (f" ({extra} {noun} {verb} {base + 1:,} to cover "
                             "the remainder)")
            print(per_head)
    print(f"  Next: kesa pay {out_path}   (dry run; add --confirm to send)\n")
    return 0


def _key_path(args, nothing: str) -> Optional[Path]:
    """The key file a command acts on: --key-file, else the one a send unlocks
    and the app uses (KESA_KEY_FILE, else key_file in the settings file, else
    beside it). None, said on stderr, when the settings file can't be read."""
    given = getattr(args, "key_file", None)
    if given:
        return Path(given)
    config_path = Path(getattr(args, "config", None) or DEFAULT_CONFIG_NAME)
    try:
        return settings_key_file(config_path)
    except ConfigError as exc:
        print(f"error: {exc}. Fix it first, or give --key-file; {nothing}.",
              file=sys.stderr)
        return None


def _unlock_key_file(path: Path) -> Credential:
    """Prompt (no echo) for the password and decrypt the key file. The password
    is never stored or logged; the returned credential lives only in the caller."""
    if not path.exists():
        raise KeystoreError(f"Encrypted key file not found: {path}")
    print(f"  Unlocking encrypted key: {path}")
    password = getpass.getpass("  Password: ")
    return read_credential(path, password)


def cmd_key_set(args) -> int:
    """Connect a wallet, as the app's Settings does: the key encrypted under a
    password, the wallet ID in kesa.toml, checked with Blink first. Nothing is
    written unless every step before it worked."""
    # The settings file the wallet ID goes into (the key never does). Read it
    # strictly: a file that can't be read is never rewritten over.
    config_path = Path(getattr(args, "config", None) or DEFAULT_CONFIG_NAME)
    try:
        raw = load_settings_file(config_path)
    except ConfigError as exc:
        print(f"error: {exc}. Fix it first; nothing written.", file=sys.stderr)
        return 2
    saved = flatten_settings(raw)
    # The URL and wallet a send would use (the environment wins, as it does there).
    api_url = str(os.getenv("BLINK_API_URL") or saved.get("api_url") or DEFAULT_API_URL)
    if not api_url_ok(api_url):
        print(f"error: the API URL (api_url in {config_path}, or BLINK_API_URL) must be "
              f"https and point to {', '.join(sorted(ALLOWED_API_HOSTS))}; nothing "
              "written.", file=sys.stderr)
        return 2

    # Where the key goes: --key-file, else where a send looks for it (so a send
    # never unlocks a different, older key file).
    given = getattr(args, "key_file", None)
    try:
        path = Path(given) if given else configured_key_file(saved, str(config_path))
    except ConfigError as exc:               # a key_file setting that is refused
        print(f"error: {exc}. Fix it first; nothing written.", file=sys.stderr)
        return 2
    if path.exists():
        try:
            answer = input(f"  Replace the saved key at {path}? [y/N] ")
        except EOFError:                     # no terminal: no
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("  Nothing changed.")
            return 2

    if getattr(args, "backend", "blink") == "nwc":
        return _key_set_nwc(config_path, raw, saved, path, given)

    api_key = getpass.getpass("Blink API key (input hidden): ").strip()
    if not api_key:
        print("error: no API key entered; nothing written.", file=sys.stderr)
        return 2
    if not blink_key_ok(api_key):            # never sent to Blink
        print("error: that's an NWC connection string, not a Blink API key. Use "
              "`kesa key set --backend nwc`; nothing written.", file=sys.stderr)
        api_key = None
        return 2

    current = str(os.getenv("BLINK_WALLET_ID") or saved.get("wallet_id") or "").strip()
    try:
        wallet_id = input("Blink wallet ID (your BTC wallet's ID)"
                          + (f" [{current}]" if current else "") + ": ").strip() or current
    except EOFError:                         # no terminal
        wallet_id = ""
    if not wallet_id:
        print("error: no wallet ID entered; nothing written.", file=sys.stderr)
        return 2

    password = getpass.getpass("Password to protect the key: ")
    confirm = getpass.getpass("Confirm password: ")
    if password != confirm:
        print("error: passwords did not match; nothing written.", file=sys.stderr)
        return 2
    if not password:
        print("error: empty password; nothing written.", file=sys.stderr)
        return 2
    if len(password) < MIN_PASSWORD_LENGTH:
        print(f"error: use at least {MIN_PASSWORD_LENGTH} characters; nothing written.",
              file=sys.stderr)
        return 2

    # The same read-only check the app's Settings makes before saving: a wrong
    # key or wallet ID is caught now, not at send time. Nothing is ever sent.
    print("  Checking the key with Blink...")
    backend = None
    try:
        backend = build_backend(Config(api_key=api_key, wallet_id=wallet_id,
                                       api_url=api_url))
        balance = backend.balance()
        why = getattr(backend, "last_error", "")
    except Exception:                        # never echo anything that might hold the key
        balance, why = None, ""
    finally:
        if backend is not None:
            try:
                backend.close()
            except Exception:
                pass
    if balance is None:
        print("error: Blink didn't accept that key and wallet ID"
              + (f" ({why})" if why else "")
              + ". Check both, and that the key has Read and Write; nothing written.",
              file=sys.stderr)
        api_key = password = confirm = None
        return 2

    # The new settings: written to a temp file first, so a folder that can't
    # be written fails before the key is touched; moved into place after it.
    merged = dict(saved)
    merged.pop("api_key", None)              # never kept (refused on any send)
    for gone in ("backend", "nwc_relay"):    # Blink is the default backend
        merged.pop(gone, None)
    merged["wallet_id"] = wallet_id
    if given:                                # so a send unlocks this key, no other
        if path.resolve() == default_key_path(str(config_path)):
            merged.pop("key_file", None)
        else:
            merged["key_file"] = str(path.resolve())
    tmp = config_path.with_name(config_path.name + ".tmp")
    try:
        tmp.write_text(dump_settings(merged), encoding="utf-8")
    except OSError as exc:
        print(f"error: {config_path} can't be written ({exc.strerror or exc}); "
              "nothing written.", file=sys.stderr)
        api_key = password = confirm = None
        return 2

    held = ExitStack()
    try:
        # Settings in the app holds the same lock for its read-then-write.
        held.enter_context(key_file_lock(path))
    except (KeystoreError, OSError) as exc:
        tmp.unlink(missing_ok=True)
        print(f"error: the key file {path} could not be written ({exc}); nothing "
              "written.", file=sys.stderr)
        api_key = password = confirm = None
        return 2
    with held:
        try:
            restricted = write_credential(path, "blink", api_key, password)
        except (KeystoreError, OSError) as exc:
            tmp.unlink(missing_ok=True)
            why = exc if isinstance(exc, KeystoreError) else (exc.strerror or exc)
            print(f"error: the key file {path} could not be written ({why}); nothing "
                  "written.", file=sys.stderr)
            return 2
        finally:
            # Drop references promptly; Python strings are immutable so this is a
            # best-effort hint, not a secure wipe (see docs/security.md).
            api_key = password = confirm = None
        try:
            os.replace(tmp, config_path)
        except OSError as exc:
            print(f"error: the key was saved, but {config_path} could not be replaced "
                  f"({exc.strerror or exc}). Its new version is {tmp}.", file=sys.stderr)
            return 2

    print(f"  Connected. Balance: {int(balance):,} sats.")
    print(f"  Encrypted key written to: {path}")
    if not restricted:
        print("  Note: couldn't confirm that only you can read the key file. It is "
              "encrypted either way; keep it in a folder only you use.")
    print(f"  Wallet ID saved in: {config_path}")
    if plaintext_key_in(raw):
        print(f"  Removed the plain-text API key from {config_path}.")
    env_wallet = os.getenv("BLINK_WALLET_ID")
    if env_wallet and env_wallet != wallet_id:
        print("  Note: BLINK_WALLET_ID is set, and a send uses it over kesa.toml.")
    env_key = os.getenv("KESA_KEY_FILE")
    if env_key:
        if Path(env_key).resolve() == path.resolve():
            print("  Note: KESA_KEY_FILE points to this key; a send finds it only while "
                  "that is set.")
        else:
            print("  Note: KESA_KEY_FILE is set, and a send unlocks that file instead.")
    print("  On a live send you will be asked for this password.")
    return 0


def _ask_new_password() -> Optional[str]:
    password = getpass.getpass("Password to protect the key: ")
    confirm = getpass.getpass("Confirm password: ")
    if password != confirm:
        print("error: passwords did not match; nothing written.", file=sys.stderr)
        return None
    if len(password) < MIN_PASSWORD_LENGTH:
        print(f"error: use at least {MIN_PASSWORD_LENGTH} characters; nothing written.",
              file=sys.stderr)
        return None
    return password


def _key_set_nwc(config_path: Path, raw: dict, saved: dict, path: Path, given) -> int:
    """`kesa key set --backend nwc`: the connection string encrypted under a
    password (the ONLY place it is kept), checked with the wallet first (its
    info and balance; nothing is sent). kesa.toml gets the backend and the
    relay's name, to show."""
    from .backends.nwc import NwcError
    from .config import nwc_in_env_message, nwc_uri_in_environment
    env_name = nwc_uri_in_environment()
    if env_name:
        print(f"error: {nwc_in_env_message(env_name)}".replace("Nothing was sent.",
                                                               "Nothing written."),
              file=sys.stderr)
        return 2
    uri = getpass.getpass("NWC connection string (input hidden): ").strip()
    if not uri:
        print("error: no connection string entered; nothing written.", file=sys.stderr)
        return 2
    password = _ask_new_password()
    if password is None:
        uri = None
        return 2

    print("  Checking the connection with your wallet...")
    backend = None
    try:
        backend = build_backend(Config(backend="nwc", nwc_uri=uri))
        info = backend.check_connection()
    except (ConfigError, NwcError) as exc:   # plain reasons; never the string
        print(f"error: {exc} Nothing written.", file=sys.stderr)
        uri = password = None
        return 2
    except Exception:
        print("error: couldn't check the connection; nothing written.", file=sys.stderr)
        uri = password = None
        return 2
    finally:
        if backend is not None:
            try:
                backend.close()
            except Exception:
                pass

    merged = dict(saved)
    for gone in ("api_key", "wallet_id", "api_url"):
        merged.pop(gone, None)
    merged["backend"] = "nwc"
    merged["nwc_relay"] = str(info.get("relay") or "")
    if given:
        if path.resolve() == default_key_path(str(config_path)):
            merged.pop("key_file", None)
        else:
            merged["key_file"] = str(path.resolve())
    tmp = config_path.with_name(config_path.name + ".tmp")
    try:
        tmp.write_text(dump_settings(merged), encoding="utf-8")
    except OSError as exc:
        print(f"error: {config_path} can't be written ({exc.strerror or exc}); "
              "nothing written.", file=sys.stderr)
        uri = password = None
        return 2
    held = ExitStack()
    try:
        # Settings in the app holds the same lock for its read-then-write.
        held.enter_context(key_file_lock(path))
    except (KeystoreError, OSError) as exc:
        tmp.unlink(missing_ok=True)
        print(f"error: the key file {path} could not be written ({exc}); nothing "
              "written.", file=sys.stderr)
        uri = password = None
        return 2
    with held:
        try:
            restricted = write_credential(path, "nwc", uri, password)
        except (KeystoreError, OSError) as exc:
            tmp.unlink(missing_ok=True)
            why = exc if isinstance(exc, KeystoreError) else (exc.strerror or exc)
            print(f"error: the key file {path} could not be written ({why}); nothing "
                  "written.", file=sys.stderr)
            return 2
        finally:
            uri = password = None
        try:
            os.replace(tmp, config_path)
        except OSError as exc:
            print(f"error: the key was saved, but {config_path} could not be replaced "
                  f"({exc.strerror or exc}). Its new version is {tmp}.", file=sys.stderr)
            return 2

    line = f"  Connected. Balance: {int(info['balance']):,} sats."
    if info.get("budget") is not None:
        line += f" Budget left: {int(info['budget']):,} sats."
    print(line)
    for warning in info.get("warnings") or []:
        print(f"  Note: {warning}")
    print(f"  Encrypted connection written to: {path}")
    if not restricted:
        print("  Note: couldn't confirm that only you can read the key file. It is "
              "encrypted either way; keep it in a folder only you use.")
    print(f"  Settings saved in: {config_path}")
    if plaintext_key_in(raw):
        print(f"  Removed the plain-text API key from {config_path}.")
    print("  On a live send you will be asked for this password.")
    return 0


def cmd_key_rotate(args) -> int:
    path = _key_path(args, "nothing changed")
    if path is None:
        return 2

    if not path.exists():
        print(f"error: no encrypted key file at {path}; run `kesa key set` first.",
              file=sys.stderr)
        return 2

    old_password = getpass.getpass("Current password: ")
    new_password = getpass.getpass("New password: ")
    confirm = getpass.getpass("Confirm new password: ")
    if new_password != confirm:
        print("error: new passwords did not match; nothing changed.", file=sys.stderr)
        return 2
    if not new_password:
        print("error: empty new password; nothing changed.", file=sys.stderr)
        return 2
    if len(new_password) < MIN_PASSWORD_LENGTH:
        print(f"error: use at least {MIN_PASSWORD_LENGTH} characters; nothing changed.",
              file=sys.stderr)
        return 2

    try:
        # Fail-closed: a wrong current password raises here and the file on disk
        # is left completely untouched - no partial write, no change.
        restricted = rotate_keyfile(path, old_password, new_password)
    except KeystoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("  Nothing was changed; the key file is unchanged.", file=sys.stderr)
        return 2
    finally:
        old_password = new_password = confirm = None

    print(f"  Password changed. Key re-encrypted at: {path}")
    print("  The old password no longer works. Keep the new one safe - losing it")
    print("  means losing the key, with no recovery.")
    if not restricted:
        print("  Note: couldn't confirm that only you can read the key file. It is "
              "encrypted either way; keep it in a folder only you use.")
    return 0


def cmd_key_remove(args) -> int:
    """Delete the saved key file, as Settings' Remove this wallet does: its
    password first, so a stray command can't wipe it."""
    path = _key_path(args, "nothing removed")
    if path is None:
        return 2

    if not path.exists():
        print(f"error: no saved key at {path}; nothing removed.", file=sys.stderr)
        return 2

    def sending() -> bool:
        # A live run anywhere on this computer (the app, kesa serve, kesa pay):
        # its wallet stays unremoved until it ends, as in Settings.
        if run_live_on_this_machine():
            print(f"error: {REMOVE_WHILE_SENDING}", file=sys.stderr)
            return True
        return False

    if sending():
        return 2
    print(f"  Removing the saved key: {path}")
    print("  It keeps working until you revoke it in your wallet.")
    password = getpass.getpass("  Password: ")
    if sending():                    # a run may have started while you typed
        password = None
        return 2
    try:
        # Fail-closed: a wrong password raises before anything is deleted.
        remove_keyfile(path, password)
    except KeystoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("  Nothing was removed.", file=sys.stderr)
        if str(exc) not in (WRONG_PASSWORD, KEY_FILE_BUSY):
            # A damaged file never opens: the forgotten-password route.
            print("  If you no longer need it, delete the file by hand.", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: the key file {path} could not be removed "
              f"({exc.strerror or exc}); nothing removed.", file=sys.stderr)
        return 2
    finally:
        password = None

    print(f"  Removed: {path}")
    # A --key-file elsewhere: the key that sends and the app use is untouched.
    # Say so when it is still there, so this never reads as a disconnect.
    if getattr(args, "key_file", None):
        try:
            used = settings_key_file(
                Path(getattr(args, "config", None) or DEFAULT_CONFIG_NAME))
        except ConfigError:
            used = None
        if (used is not None and used.exists()
                and os.path.realpath(used) != os.path.realpath(path)):
            print(f"  Note: another saved key is still at {used}, and Kesa uses "
                  "that one.")
    return 0


def _plain(s: str) -> str:
    """CSV-derived text with control characters (ANSI escapes etc.) removed, so a
    crafted address cannot make one row look like another on the terminal."""
    return "".join(ch for ch in str(s) if ch.isprintable())


class _Ambiguous(Exception):
    pass


def _find_row(path: Path, ref: str):
    """A row by its id, or by number (``#N``, or a bare N that is no row's id).
    Raises HeldError, or _Ambiguous when a bare number is both."""
    rows = held_mod.all_rows(path)
    if ref.startswith("#"):
        num = ref[1:]
        if not (num.isascii() and num.isdigit()):
            return None
        return next((r for r in rows if r.index == int(num)), None)
    by_id = next((r for r in rows if r.row_id and r.row_id == ref), None)
    by_num = (next((r for r in rows if r.index == int(ref)), None)
              if ref.isascii() and ref.isdigit() else None)
    if by_id and by_num and by_id.index != by_num.index:
        raise _Ambiguous(ref)
    return by_id or by_num


def cmd_resolve(args) -> int:
    path = Path(args.file)
    try:
        row = _find_row(path, args.row.strip())
    except held_mod.HeldError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except _Ambiguous:
        print(f"error: {_plain(args.row)!r} is both a row id and a row number. Use "
              f"#{_plain(args.row)} for the number. Nothing changed.", file=sys.stderr)
        return 2
    if row is None:
        print(f"error: no row {_plain(args.row)!r} in {path}. Nothing changed.",
              file=sys.stderr)
        return 2
    giving_up = (args.outcome == held_mod.OUTCOME_GIVEN_UP
                 and held_mod.can_give_up(row.status, row.error))
    if row.status not in held_mod.HELD_STATUSES and not giving_up:
        print(f"error: row {row.index} is not held ({row.status or 'not sent yet'}). "
              "Nothing changed.", file=sys.stderr)
        return 2

    sent = args.outcome == held_mod.OUTCOME_SENT
    print(f"  Row {row.index}: {row.amount_sats:,} sats -> {_plain(row.address)}"
          + (f"  (id {_plain(row.row_id)})" if row.row_id else "")
          + f"  [{_plain(row.status)}]")
    if row.error or row.tx_id:
        print(f"  Recorded: {_plain(row.error)}"
              + (f"  tx {_plain(row.tx_id)}" if row.tx_id else ""))
    given_up = args.outcome == held_mod.OUTCOME_GIVEN_UP
    if sent:
        print("  Mark as paid: it won't be paid again.")
    elif given_up:
        print("  Give up on it: it is never sent from this payout.")
        print(f"  {held_mod.GIVEN_UP_RISK}")
    else:
        print("  Mark as not sent: on the next resume Kesa asks your wallet first, and")
        print("  pays it again only if the wallet confirms it didn't go out, or once it")
        print("  can no longer go through (up to 30 days after it was sent: then mark")
        print("  it again).")
        print("  Pending in your wallet counts as went out.")

    if not sent:
        # The dangerous direction always needs the password, as in the app: the
        # same key file the app and a send use.
        key_path = _key_path(args, "nothing changed")
        if key_path is None:
            return 2
        if not key_path.exists():
            print(f"error: no encrypted key file at {key_path}; pass --key-file or "
                  "--config. Nothing changed.", file=sys.stderr)
            return 2
        try:
            _unlock_key_file(key_path)   # the key is discarded at once
        except KeystoreError:
            print("error: wrong password. Nothing changed.", file=sys.stderr)
            return 2
    phrase = "yes" if sent else ("give up" if given_up else "not sent")
    answer = input(f"  Checked your wallet? Type {phrase} to confirm: ").strip().lower()
    if answer != phrase:
        print("  Nothing changed.")
        return 1
    try:
        done = held_mod.mark_held_row(
            path, index=row.index, row_id=row.row_id, address=row.address,
            amount_sats=row.amount_sats, outcome=args.outcome)
    except held_mod.HeldError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    held_mod.refresh_report(path)
    print(f"  Row {done.index} is now {done.status}: {_plain(done.error)}")
    return 0


def cmd_serve(args) -> int:
    # Loopback only: serve() binds 127.0.0.1. Its one send path is Review's
    # confirmed send (tick + password).
    config_path = args.config or (Path.cwd() / "kesa.toml")
    try:
        serve(args.results, port=args.port, config_path=config_path,
              key_file=getattr(args, "key_file", None))
    except PortInUse as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


def cmd_app(args) -> int:
    from .desktop import run_app
    return run_app(args.config, args.key_file, args.port, debug=args.debug)


def _use_app_config(args) -> int:
    """Without --config and without a kesa.toml here, a command uses the
    desktop app's config (and so its runs/), when there is one - never two
    separate run histories by accident. Said once, so it is never silent.
    0, or 2 when this folder has runs/ or a key of its own (say which)."""
    args.app_config = False
    if args.command == "app" or not hasattr(args, "config") or args.config:
        return 0
    # resolve / key rotate / key remove with --key-file use no other part of
    # the config.
    # (key set always does: the wallet ID goes into it, and a kesa.toml made
    # here would split this folder's runs from the app's.)
    if getattr(args, "key_file", None) and (
            args.command == "resolve"
            or (args.command == "key"
                and getattr(args, "key_command", None) in ("rotate", "remove"))):
        return 0
    try:
        found = cli_config_path(None)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if found:
        args.config = found
        args.app_config = True
        print(f"  Using the app's config: {found}")
    return 0


def _force_utf8() -> None:
    """Make stdout/stderr UTF-8 so the plan's box-drawing and ❓/✓ render on
    Windows consoles (cp1252) too. Best-effort; never fatal."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


def main(argv: Optional[List[str]] = None) -> int:
    _force_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    if _use_app_config(args):
        return 2
    if args.command == "pay":
        return cmd_pay(args)
    if args.command == "split":
        return cmd_split(args)
    if args.command == "key":
        key_command = getattr(args, "key_command", None)
        if key_command == "set":
            return cmd_key_set(args)
        if key_command == "rotate":
            return cmd_key_rotate(args)
        if key_command == "remove":
            return cmd_key_remove(args)
        print("usage: kesa key set      (encrypt the Blink API key under a password)\n"
              "       kesa key rotate   (change the password; re-encrypts in place)\n"
              "       kesa key remove   (delete the saved key from this computer)",
              file=sys.stderr)
        return 2
    if args.command == "resolve":
        return cmd_resolve(args)
    if args.command == "serve":
        return cmd_serve(args)
    if args.command == "app":
        return cmd_app(args)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
