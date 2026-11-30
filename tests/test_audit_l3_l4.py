"""Findings L3 and L4 of the 29 Nov 2026 security audit.

  L3  A report write that fails (antivirus or a sync client holding the
      ``.report.html``) never stops a run, above all right after a row's
      ``sending`` mark; the results file stays the record. The report is
      written atomically, so a failed write leaves the old one whole.
  L4  Every control character in a settings value is escaped, so kesa.toml
      always parses; Settings refuses a hidden or control character in the
      Default memo; kesa.toml is written atomically under one lock; and a
      save over a kesa.toml that can't be read is refused, never merged onto
      nothing (which would drop ``backend``, ``wallet_id``, ``nwc_relay``).

Fake backends and temp folders only: no network, nothing really sent.
"""
from __future__ import annotations

import collections
import os
import threading
import time

import pytest

import kesa.config as config_mod
import kesa.csv_io as csv_io
import kesa.serve as serve_mod
from kesa import runner
from kesa.config import (dump_settings, flatten_settings, load_config,
                         load_settings_file, read_settings_lenient)
from kesa.csv_io import load_results, write_file_atomic
from kesa.models import Outcome, PayoutRow, PayResult, PreparedPayment
from kesa.report import report_path_for, write_report

from conftest import FakeBackend
from nwc_fakes import world

_KEY = "blink_secret_key_L3L4_never_stored"
_PW = "correct horse battery"


def _rows(*specs):
    return [PayoutRow(address=a, amount_sats=n, row_id=f"r{i}", line_no=i)
            for i, (a, n) in enumerate(specs, 1)]


class _TwoStep(FakeBackend):
    """prepare + pay_prepared, as Blink and NWC pay: the ``sending`` mark
    (with the hash) is written between the two."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.sent = collections.Counter()

    def prepare(self, address, amount_sats, memo=""):
        h = format(abs(hash(address)) % (16 ** 8), "08x") * 8
        return PreparedPayment(bolt11=f"lnbc{amount_sats}0n1x", payment_hash=h), ""

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        self.sent[address] += 1
        return PayResult(outcome=Outcome.SUCCESS, tx_id=f"tx-{address}", fee_sats=0)


# --------------------------------------------------------------------------- #
# L3: the report never stops a run                                            #
# --------------------------------------------------------------------------- #
def test_a_report_write_failing_after_the_sending_mark_never_stops_the_run(
        tmp_path, monkeypatch):
    # The audit's scenario: the results file is written with ``sending``, then
    # the report write fails. The payment must still be made.
    real = runner.write_report
    failed = []

    def flaky(path, records, **kw):
        if any(r.status == "sending" for r in records):
            failed.append(1)
            raise PermissionError(13, "The process cannot access the file")
        return real(path, records, **kw)

    monkeypatch.setattr(runner, "write_report", flaky)
    out = tmp_path / "x.results.csv"
    rows = _rows(("a@blink.sv", 10), ("b@blink.sv", 11))
    be = _TwoStep()
    said = []
    _, s = runner.run(rows, be, out, fee_buffer=0, confirm=True, report=True,
                      progress=said.append)
    assert len(failed) == 2                          # once per row's mark
    assert be.sent == {"a@blink.sv": 1, "b@blink.sv": 1}
    recs = load_results(out)
    assert [recs["r1"].status, recs["r2"].status] == ["paid", "paid"]
    assert s.paid == 2 and s.unknown == 0
    notes = [m for m in said if "Couldn't update the report file" in m]
    assert notes == ["  Couldn't update the report file (PermissionError). The results "
                     "file is up to date, and the run goes on."]      # once, not per row
    # The writes that could be made were: the final report shows the outcome.
    assert "tx-b@blink.sv" in report_path_for(out).read_text(encoding="utf-8")


def test_a_report_that_can_never_be_written_still_lets_every_row_be_paid(
        tmp_path, monkeypatch):
    def broken(*_a, **_kw):
        raise OSError(5, "Access is denied")

    monkeypatch.setattr(runner, "write_report", broken)
    out = tmp_path / "x.results.csv"
    be = _TwoStep()
    _, s = runner.run(_rows(("a@blink.sv", 10), ("b@blink.sv", 11), ("c@blink.sv", 12)),
                      be, out, fee_buffer=0, confirm=True, report=True)
    assert s.paid == 3 and sum(be.sent.values()) == 3
    assert {r.status for r in load_results(out).values()} == {"paid"}


def test_a_failed_report_write_leaves_the_old_report_whole(tmp_path, monkeypatch):
    rp = tmp_path / "x.report.html"
    rp.write_text("<html>the old report</html>", encoding="utf-8")

    def locked(_src, _dst):
        raise PermissionError(32, "being used by another process")

    monkeypatch.setattr(os, "replace", locked)
    with pytest.raises(PermissionError):
        write_report(rp, [], input_name="x", live=True, running=True)
    assert rp.read_text(encoding="utf-8") == "<html>the old report</html>"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["x.report.html"]   # no temp left


def test_atomic_write_waits_out_a_reader_briefly(tmp_path, monkeypatch):
    real, calls = os.replace, []

    def busy_twice(src, dst):
        calls.append(1)
        if len(calls) <= 2:
            raise PermissionError(32, "being used by another process")
        real(src, dst)

    monkeypatch.setattr(os, "replace", busy_twice)
    monkeypatch.setattr(csv_io.time, "sleep", lambda _s: None)
    target = tmp_path / "f.txt"
    write_file_atomic(target, b"new", tries=5)
    assert target.read_bytes() == b"new" and len(calls) == 3
    assert [p.name for p in tmp_path.iterdir()] == ["f.txt"]


# --------------------------------------------------------------------------- #
# L4: kesa.toml always parses, and a save never wipes the wallet settings      #
# --------------------------------------------------------------------------- #
CONTROL = "".join(map(chr, range(0x20))) + "\x7f"


@pytest.mark.parametrize("ch", ["\x0b", "\x00", "\x7f", "\x0c", "\x1b", "\x08"])
def test_a_control_character_round_trips_through_save_and_load(tmp_path, ch):
    cfg = tmp_path / "kesa.toml"
    memo = f"Thanks{ch}{{name}}"
    cfg.write_text(dump_settings({"backend": "nwc", "nwc_relay": "relay.example",
                                  "memo_template": memo}), encoding="utf-8")
    flat = flatten_settings(load_settings_file(cfg))           # strict: it parses
    assert flat["memo_template"] == memo
    assert flat["backend"] == "nwc" and flat["nwc_relay"] == "relay.example"
    assert load_config(str(cfg)).backend == "nwc"              # the CLI reads it too


def test_every_control_character_is_escaped_not_written_raw(tmp_path):
    text = dump_settings({"memo_template": "a" + CONTROL + "\\\"b", "wallet_id": CONTROL})
    body = text.split("[kesa]", 1)[1]
    assert not any(c in body for c in CONTROL if c != "\n")    # only line breaks stay
    cfg = tmp_path / "kesa.toml"
    cfg.write_text(text, encoding="utf-8")
    flat = read_settings_lenient(cfg)
    assert flat["memo_template"] == "a" + CONTROL + "\\\"b"
    assert flat["wallet_id"] == CONTROL


def _nwc_config(tmp_path):
    cfg = tmp_path / "kesa.toml"
    serve_mod._write_config_values(cfg, {"backend": "nwc", "nwc_relay": "relay.example",
                                         "memo_template": "Thanks {name}"})
    return cfg


@pytest.mark.parametrize("ch", ["\x0b", "\x00", "\x7f", "\t", "‮"])
def test_settings_refuses_a_hidden_character_in_the_default_memo(tmp_path, ch):
    cfg = _nwc_config(tmp_path)
    before = cfg.read_bytes()
    ok, err = serve_mod.handle_save_preferences(
        {"memo_template": [f"Thanks{ch}{{name}}"], "fee_per_payment": ["10"]}, cfg)
    assert not ok and "hidden or control character" in err
    assert cfg.read_bytes() == before                          # nothing changed


def test_the_audit_memo_no_longer_wipes_the_wallet_settings(tmp_path):
    # The audit's run: save the memo "Thanks\x0b{name}", then save again.
    cfg = _nwc_config(tmp_path)
    serve_mod.handle_save_preferences({"memo_template": ["Thanks\x0b{name}"]}, cfg)
    ok, _ = serve_mod.handle_save_preferences({"memo_template": ["Thanks {name}"]}, cfg)
    assert ok
    flat = flatten_settings(load_settings_file(cfg))
    assert flat["backend"] == "nwc" and flat["nwc_relay"] == "relay.example"


def _broken_config(tmp_path):
    # What the old escape wrote: a raw vertical tab, so the file won't parse.
    cfg = tmp_path / "kesa.toml"
    cfg.write_bytes(b'[kesa]\nbackend = "nwc"\nnwc_relay = "relay.example"\n'
                    b'wallet_id = "w1"\nmemo_template = "Thanks\x0b{name}"\n')
    assert read_settings_lenient(cfg) == {}
    return cfg


def test_a_preferences_save_over_an_unreadable_file_is_refused(tmp_path):
    cfg = _broken_config(tmp_path)
    before = cfg.read_bytes()
    ok, err = serve_mod.handle_save_preferences({"memo_template": ["Hi"]}, cfg)
    assert not ok and "Could not read config file" in err and "Nothing changed" in err
    assert "Fix or delete the file" in err
    assert cfg.read_bytes() == before            # backend, wallet_id, nwc_relay kept


def test_connecting_blink_over_an_unreadable_file_writes_nothing(tmp_path):
    cfg, kf = _broken_config(tmp_path), tmp_path / "kesa.key.enc"
    before = cfg.read_bytes()
    _, res = serve_mod.handle_setup({"api_key": _KEY, "wallet_id": "w2", "backend": "blink",
                                     "api_url": "https://api.blink.sv/graphql",
                                     "password": _PW}, cfg, kf)
    assert res["ok"] is False and "Nothing changed" in res["error"]
    assert not kf.exists() and cfg.read_bytes() == before


def test_connecting_nwc_over_an_unreadable_file_writes_nothing(tmp_path):
    cfg, kf = _broken_config(tmp_path), tmp_path / "kesa.key.enc"
    before = cfg.read_bytes()
    _, wallet, _ = world()
    _, res = serve_mod.handle_setup({"backend": "nwc", "nwc_uri": wallet.uri(),
                                     "password": _PW}, cfg, kf)
    assert res["ok"] is False and "Nothing changed" in res["error"]
    assert not kf.exists() and cfg.read_bytes() == before


def test_the_write_itself_refuses_an_unreadable_file(tmp_path):
    # Also where nothing checked first (the file broke between check and write).
    cfg = _broken_config(tmp_path)
    before = cfg.read_bytes()
    with pytest.raises(serve_mod.ConfigError):
        serve_mod._write_config_values(cfg, {"backend": "blink", "wallet_id": "w2"})
    assert cfg.read_bytes() == before


def test_a_failed_config_write_leaves_the_old_file_whole(tmp_path, monkeypatch):
    cfg = _nwc_config(tmp_path)
    before = cfg.read_bytes()

    def locked(_src, _dst):
        raise PermissionError(32, "being used by another process")

    monkeypatch.setattr(os, "replace", locked)
    monkeypatch.setattr(csv_io.time, "sleep", lambda _s: None)
    ok, err = serve_mod.handle_save_preferences({"memo_template": ["Hi"]}, cfg)
    assert not ok and err == "Could not write the config file."
    assert cfg.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["kesa.toml"]   # no temp left


def test_concurrent_saves_keep_both_and_the_wallet_settings(tmp_path, monkeypatch):
    # Settings' save and a connect at the same moment: each reads, merges and
    # writes. Slow the read so both would read before either writes; the lock
    # makes the second wait for the first.
    cfg = _nwc_config(tmp_path)
    real = config_mod._load_file

    def slow_read(path):
        data = real(path)
        time.sleep(0.1)
        return data

    monkeypatch.setattr(config_mod, "_load_file", slow_read)
    errors = []

    def save_prefs():
        ok, err = serve_mod.handle_save_preferences(
            {"memo_template": ["Cheers {name}"], "wait_seconds": ["3"]}, cfg)
        if not ok:
            errors.append(err)

    def save_relay():
        try:
            serve_mod._write_config_values(cfg, {"nwc_relay": "relay2.example"})
        except Exception as exc:                 # pragma: no cover - reported below
            errors.append(repr(exc))

    threads = [threading.Thread(target=save_prefs), threading.Thread(target=save_relay)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not errors
    flat = flatten_settings(load_settings_file(cfg))
    assert flat["backend"] == "nwc"
    assert flat["nwc_relay"] == "relay2.example"             # the connect's value
    assert flat["memo_template"] == "Cheers {name}"          # and the save's
    assert flat["wait_seconds"] == 3


# --------------------------------------------------------------------------- #
# From the review of these fixes                                              #
# --------------------------------------------------------------------------- #
def test_a_failed_final_report_write_is_always_said(tmp_path, monkeypatch):
    # An early write fails (said once), later ones work, then the final one
    # fails: the report may still show the run as going on, so say it again.
    real, calls = runner.write_report, []

    def flaky(path, records, **kw):
        calls.append(kw)
        if any(r.status == "sending" for r in records) and len(calls) < 6 \
                or not kw["running"]:
            raise PermissionError(13, "denied")
        return real(path, records, **kw)

    monkeypatch.setattr(runner, "write_report", flaky)
    said = []
    _, s = runner.run(_rows(("a@blink.sv", 10), ("b@blink.sv", 11)), _TwoStep(),
                      tmp_path / "x.results.csv", fee_buffer=0, confirm=True,
                      report=True, progress=said.append)
    assert s.paid == 2
    notes = [m for m in said if "Couldn't update the report file" in m]
    assert len(notes) == 2 and "may be out of date" in notes[-1]


def test_after_one_failure_report_writes_try_once_but_the_final_one_tries_fully(
        tmp_path, monkeypatch):
    real, tries = runner.write_report, []

    def first_fails(path, records, **kw):
        tries.append(kw.get("tries"))
        if len(tries) == 1:
            raise PermissionError(13, "denied")
        return real(path, records, **kw)

    monkeypatch.setattr(runner, "write_report", first_fails)
    runner.run(_rows(("a@blink.sv", 10), ("b@blink.sv", 11)), _TwoStep(),
               tmp_path / "x.results.csv", fee_buffer=0, confirm=True, report=True)
    assert tries[0] is None                          # full tries before any failure
    assert tries[1] == 1                             # once while failing
    assert set(tries[2:]) == {None}                  # it worked: full tries again


def test_while_report_writes_keep_failing_each_tries_once(tmp_path, monkeypatch):
    real, tries = runner.write_report, []

    def locked_until_the_end(path, records, **kw):
        tries.append(kw.get("tries"))
        if kw["running"]:
            raise PermissionError(13, "denied")
        return real(path, records, **kw)

    monkeypatch.setattr(runner, "write_report", locked_until_the_end)
    runner.run(_rows(("a@blink.sv", 10), ("b@blink.sv", 11)), _TwoStep(),
               tmp_path / "x.results.csv", fee_buffer=0, confirm=True, report=True)
    assert tries[0] is None and set(tries[1:-1]) == {1} and tries[-1] is None


def test_a_dry_run_whose_report_cant_be_written_still_shows_the_plan(tmp_path,
                                                                     monkeypatch):
    def broken(*_a, **_kw):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(runner, "write_report", broken)
    plan, summary = runner.run(_rows(("a@blink.sv", 10)), _TwoStep(),
                               tmp_path / "x.results.csv", fee_buffer=0,
                               confirm=False, report=True)
    assert summary is None and len(plan.items) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing")
def test_a_real_reader_holding_the_file_is_a_clean_failure(tmp_path):
    # Python's open() doesn't share delete, so os.replace can't swap the file.
    target = tmp_path / "x.report.html"
    target.write_bytes(b"old")
    with open(target, "rb"):
        with pytest.raises(PermissionError):
            write_file_atomic(target, b"new", tries=1)
    assert target.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["x.report.html"]
    write_file_atomic(target, b"new", tries=1)       # free again: written
    assert target.read_bytes() == b"new"


def test_a_config_file_in_use_is_waited_out(tmp_path, monkeypatch):
    cfg = _nwc_config(tmp_path)
    real, calls = serve_mod.load_settings_file, []

    def busy_twice(path):
        calls.append(1)
        if len(calls) <= 2:
            raise serve_mod.ConfigError("Could not read config file") from \
                PermissionError(13, "denied")
        return real(path)

    monkeypatch.setattr(serve_mod, "load_settings_file", busy_twice)
    monkeypatch.setattr(serve_mod.time, "sleep", lambda _s: None)
    ok, err = serve_mod.handle_save_preferences({"memo_template": ["Hi"]}, cfg)
    assert ok, err
    flat = flatten_settings(real(cfg))
    assert flat["backend"] == "nwc" and flat["memo_template"] == "Hi"


def test_a_config_file_that_stays_in_use_never_says_delete_it(tmp_path, monkeypatch):
    cfg = _nwc_config(tmp_path)
    before = cfg.read_bytes()

    def busy(path):
        raise serve_mod.ConfigError("Could not read config file") from \
            PermissionError(13, "denied")

    monkeypatch.setattr(serve_mod, "load_settings_file", busy)
    monkeypatch.setattr(serve_mod.time, "sleep", lambda _s: None)
    ok, err = serve_mod.handle_save_preferences({"memo_template": ["Hi"]}, cfg)
    assert not ok and "try again in a moment" in err and "delete" not in err
    assert cfg.read_bytes() == before


@pytest.mark.parametrize("ch, named", [("\x0b", "U+000B"), ("\t", "a tab"),
                                       ("‮", "U+202E")])
def test_the_memo_refusal_names_the_character(tmp_path, ch, named):
    ok, err = serve_mod.handle_save_preferences({"memo_template": [f"Hi{ch}"]},
                                                _nwc_config(tmp_path))
    assert not ok and f"({named})" in err


def test_a_key_ending_in_a_line_break_is_never_written():
    text = dump_settings({"evil\n": "a", "good": "b"})
    assert "evil" not in text and 'good = "b"' in text


def test_a_wallet_id_that_cant_be_saved_writes_neither_file(tmp_path):
    cfg, kf = _nwc_config(tmp_path), tmp_path / "kesa.key.enc"
    before = cfg.read_bytes()
    _, res = serve_mod.handle_setup({"api_key": _KEY, "wallet_id": "w\ud800",
                                     "backend": "blink",
                                     "api_url": "https://api.blink.sv/graphql",
                                     "password": _PW}, cfg, kf)
    assert res == {"ok": False, "error": "A setting has text that can't be saved. "
                                         "Nothing changed."}
    assert not kf.exists() and cfg.read_bytes() == before
