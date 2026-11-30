"""The wait between payments: a setting (Settings, ``wait_seconds`` in
kesa.toml, ``kesa pay --wait``), default 0. A live run waits that long before
each payment after the first, before asking for its invoice. Nothing is
marked or sent before or during a wait. No network.
"""
from __future__ import annotations

import pytest
from conftest import FakeBackend, reviewed, stand_in_key
from test_provider_breaker import Provider, _payout

import kesa.cli as cli
import kesa.runner as runner_mod
import kesa.serve as serve_mod
from kesa.config import (DEFAULT_WAIT_SECONDS, MAX_WAIT_SECONDS, ConfigError, load_config,
                         parse_wait_seconds)
from kesa.csv_io import ResultRecord, load_results, write_results
from kesa.runner import PREFLIGHT_WAIT, PreflightError, run
from kesa.serve import RunManager, handle_send

_PAYOUT = ("address,amount_sats,memo,id\n"
           "a@blink.sv,21,,r1\n"
           "b@blink.sv,21,,r2\n"
           "c@blink.sv,21,,r3\n")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("KESA_WAIT_SECONDS", raising=False)


@pytest.fixture
def slept(monkeypatch):
    """Every wait the runner makes (seconds), never waited for real."""
    waits = []
    monkeypatch.setattr(runner_mod, "_sleep", lambda s, _stop: waits.append(s))
    return waits


# --------------------------------------------------------------------------- #
# The value                                                                   #
# --------------------------------------------------------------------------- #
def test_default_is_no_wait():
    assert DEFAULT_WAIT_SECONDS == 0


@pytest.mark.parametrize("good, n", [(0, 0), (3, 3), ("5", 5), (" 2 ", 2), (4.0, 4),
                                     (MAX_WAIT_SECONDS, MAX_WAIT_SECONDS)])
def test_whole_seconds_are_accepted(good, n):
    assert parse_wait_seconds(good) == n


@pytest.mark.parametrize("bad", [-1, "-2", "x", "", "1.5", 1.5, True, None,
                                 MAX_WAIT_SECONDS + 1, "1e3"])
def test_anything_else_is_refused(bad):
    with pytest.raises(ValueError):
        parse_wait_seconds(bad)


# --------------------------------------------------------------------------- #
# The runner                                                                  #
# --------------------------------------------------------------------------- #
class Recording(Provider):
    """Logs each wait, invoice request and payment in the order they happen."""

    def __init__(self, events, **kw):
        super().__init__(**kw)
        self.events = events

    def prepare(self, address, amount_sats, memo=""):
        self.events.append(("ask", address))
        return super().prepare(address, amount_sats, memo)

    def pay_prepared(self, prepared, address, amount_sats, known_tx_ids=frozenset()):
        self.events.append(("pay", address))
        return super().pay_prepared(prepared, address, amount_sats, known_tx_ids)


def test_waits_before_each_payment_after_the_first(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(runner_mod, "_sleep", lambda s, _stop: events.append(("wait", s)))
    rows = _payout(tmp_path, ["a@x.com", "b@y.com", "c@x.com"])
    _, s = run(rows, Recording(events), tmp_path / "r.csv", fee_buffer=0, confirm=True,
               wait_seconds=3)
    assert events == [("ask", "a@x.com"), ("pay", "a@x.com"),
                      ("wait", 3), ("ask", "b@y.com"), ("pay", "b@y.com"),
                      ("wait", 3), ("ask", "c@x.com"), ("pay", "c@x.com")]
    assert s.paid == 3


def test_no_wait_by_default(tmp_path, slept):
    rows = _payout(tmp_path, ["a@x.com", "b@x.com", "c@x.com"])
    _, s = run(rows, Provider(), tmp_path / "r.csv", fee_buffer=0, confirm=True)
    assert slept == [] and s.paid == 3


def test_a_dry_run_never_waits(tmp_path, slept):
    rows = _payout(tmp_path, ["a@x.com", "b@x.com"])
    run(rows, Provider(), tmp_path / "r.csv", fee_buffer=0, confirm=False, wait_seconds=5)
    assert slept == []


def test_nothing_is_marked_sending_during_the_wait(tmp_path, monkeypatch):
    out = tmp_path / "r.csv"
    seen = []

    def wait(_s, _stop):
        seen.append({r.row.address: r.status for r in load_results(out).values()})
    monkeypatch.setattr(runner_mod, "_sleep", wait)
    rows = _payout(tmp_path, ["a@x.com", "b@x.com"])
    run(rows, Provider(), out, fee_buffer=0, confirm=True, wait_seconds=2)
    assert seen == [{"a@x.com": "paid", "b@x.com": ""}]


def test_a_failed_invoice_counts_as_asking(tmp_path, slept):
    # The wait is between asks: a refused invoice was an ask too.
    rows = _payout(tmp_path, ["a@no.com", "b@x.com"])
    run(rows, Provider(refusing={"no.com"}), tmp_path / "r.csv", fee_buffer=0,
        confirm=True, wait_seconds=4)
    assert slept == [4]


def test_rows_not_asked_never_wait(tmp_path, slept):
    # Already paid, held and not-tried rows ask nobody, so nobody waits for them.
    rows = _payout(tmp_path, ["p@x.com", "h@x.com", "a@x.com", "b@x.com"])
    out = tmp_path / "r.csv"
    write_results(out, [ResultRecord(row=rows[0], status="paid", tx_id="t1"),
                        ResultRecord(row=rows[1], status="unknown"),
                        ResultRecord(row=rows[2]), ResultRecord(row=rows[3])])
    _, s = run(rows, Provider(), out, fee_buffer=0, confirm=True, wait_seconds=7)
    assert slept == [7]                       # only between a@ and b@
    assert s.paid == 2 and s.already_paid == 1 and s.held == 1


def test_not_tried_rows_never_wait(tmp_path, slept, monkeypatch):
    monkeypatch.setattr(runner_mod, "PROVIDER_REFUSALS_IN_A_ROW", 2)
    rows = _payout(tmp_path, ["a@no.com", "b@no.com", "c@no.com", "d@no.com"])
    _, s = run(rows, Provider(refusing={"no.com"}), tmp_path / "r.csv", fee_buffer=0,
               confirm=True, wait_seconds=1)
    assert slept == [1]                       # a@, wait, b@ trips it; c@ and d@ not asked
    assert s.not_tried == {"no.com": 2}


def test_the_app_is_told_while_it_waits(tmp_path):
    told = []
    rows = _payout(tmp_path, ["a@x.com", "b@x.com"])
    run(rows, Provider(), tmp_path / "r.csv", fee_buffer=0, confirm=True, wait_seconds=3,
        working=lambda i, t: told.append((i, t)))
    assert (1, "Waiting 3 s…") in told and (0, "Waiting 3 s…") not in told


@pytest.mark.parametrize("bad", [-1, "x", 1.5, True])
def test_a_bad_wait_refuses_before_anything(tmp_path, bad):
    be = Provider()
    rows = _payout(tmp_path, ["a@x.com"])
    out = tmp_path / "r.csv"
    with pytest.raises(PreflightError) as err:
        run(rows, be, out, fee_buffer=0, confirm=True, wait_seconds=bad)
    assert err.value.kind == PREFLIGHT_WAIT and "Nothing was sent" in str(err.value)
    assert be.prepares == [] and be.pays == [] and not out.exists()


def test_a_one_step_backend_waits_too(tmp_path, slept):
    be = FakeBackend()
    rows = _payout(tmp_path, ["a@x.com", "b@x.com"])
    run(rows, be, tmp_path / "r.csv", fee_buffer=0, confirm=True, wait_seconds=2)
    assert slept == [2] and len(be.pay_calls) == 2


# --------------------------------------------------------------------------- #
# Config and the command line                                                 #
# --------------------------------------------------------------------------- #
def test_config_reads_the_file_then_env_then_flag(tmp_path, monkeypatch):
    cfg = tmp_path / "kesa.toml"
    assert load_config(str(cfg) if cfg.exists() else None).wait_seconds == 0
    cfg.write_text("[kesa]\nwait_seconds = 4\n", encoding="utf-8")
    assert load_config(str(cfg)).wait_seconds == 4
    monkeypatch.setenv("KESA_WAIT_SECONDS", "6")
    assert load_config(str(cfg)).wait_seconds == 6
    assert load_config(str(cfg), wait_override=0).wait_seconds == 0


@pytest.mark.parametrize("bad", ['wait_seconds = -1', 'wait_seconds = "soon"',
                                 'wait_seconds = 2.5'])
def test_config_refuses_a_bad_wait(tmp_path, bad):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text(bad + "\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Wait between payments"):
        load_config(str(cfg))


def test_cli_refuses_a_negative_wait(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kesa.toml").write_text("", encoding="utf-8")
    p = tmp_path / "in.csv"
    p.write_text(_PAYOUT, encoding="utf-8")
    rc = cli.main(["pay", str(p), "--wait", "-3", "--no-resolve"])
    assert rc == 2 and "Wait between payments" in capsys.readouterr().err


def _cli_live(monkeypatch, tmp_path, cfg_text, *extra):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text('wallet_id = "w1"\n' + cfg_text, encoding="utf-8")
    p = tmp_path / "in.csv"
    p.write_text(_PAYOUT, encoding="utf-8")
    be = FakeBackend()
    monkeypatch.setattr(cli, "build_backend", lambda _c: be)
    stand_in_key(monkeypatch, tmp_path)
    rc = cli.main(["pay", str(p), "--confirm", "--no-resolve", "--config", str(cfg),
                   "--fee-buffer", "0", *extra])
    return rc, be


def test_cli_waits_as_the_file_says(tmp_path, monkeypatch, slept, capsys):
    rc, be = _cli_live(monkeypatch, tmp_path, "wait_seconds = 2\n")
    assert rc == 0 and len(be.pay_calls) == 3
    assert slept == [2, 2]
    assert "Waiting 2 s before each payment after the first" in capsys.readouterr().out


def test_cli_flag_beats_the_file(tmp_path, monkeypatch, slept):
    rc, be = _cli_live(monkeypatch, tmp_path, "wait_seconds = 2\n", "--wait", "0")
    assert rc == 0 and len(be.pay_calls) == 3 and slept == []


def test_cli_dry_run_says_the_wait_and_never_waits(tmp_path, monkeypatch, slept, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kesa.toml").write_text("", encoding="utf-8")
    p = tmp_path / "in.csv"
    p.write_text(_PAYOUT, encoding="utf-8")
    monkeypatch.setattr(cli, "build_backend", lambda _c: FakeBackend())
    assert cli.main(["pay", str(p), "--no-resolve", "--wait", "5"]) == 0
    assert "Wait between payments: 5 s" in capsys.readouterr().out
    assert slept == []


# --------------------------------------------------------------------------- #
# The app: Settings, and the send                                             #
# --------------------------------------------------------------------------- #
def test_settings_shows_the_field_with_its_hint(tmp_path):
    cfg = tmp_path / "kesa.toml"
    page = serve_mod.render_settings_page(cfg, tmp_path / "k.enc", serve_mod.load_prefs(cfg))
    assert "Wait between payments (seconds)" in page
    assert 'name="wait_seconds"' in page and 'value="0"' in page
    assert "0 for none. For a very big payout, a minute or two, run overnight." in page
    assert 'href="/docs/safety#big"' in page


def test_settings_saves_and_reads_the_wait(tmp_path):
    cfg = tmp_path / "kesa.toml"
    ok, err = serve_mod.handle_save_preferences(
        {"fee_per_payment": ["10"], "fee_percent": ["1"], "wait_seconds": ["3"]}, cfg)
    assert ok, err
    assert "wait_seconds = 3" in cfg.read_text(encoding="utf-8")
    assert serve_mod.load_prefs(cfg)["wait_seconds"] == 3
    assert load_config(str(cfg)).wait_seconds == 3            # the CLI reads it too


def test_settings_without_the_field_saves_0(tmp_path):
    cfg = tmp_path / "kesa.toml"
    ok, _ = serve_mod.handle_save_preferences({"fee_per_payment": ["10"]}, cfg)
    assert ok and serve_mod.load_prefs(cfg)["wait_seconds"] == 0


@pytest.mark.parametrize("bad", ["-1", "abc", "2.5", "1e2", str(MAX_WAIT_SECONDS + 1)])
def test_settings_refuses_a_bad_wait(tmp_path, bad):
    cfg = tmp_path / "kesa.toml"
    ok, err = serve_mod.handle_save_preferences(
        {"fee_per_payment": ["10"], "fee_percent": ["1"], "wait_seconds": [bad]}, cfg)
    assert not ok and "Wait between payments" in err
    assert not cfg.exists()                                   # nothing written


def test_the_app_send_hands_the_wait_to_the_run(tmp_path, slept):
    cfg = tmp_path / "kesa.toml"
    serve_mod.handle_save_preferences({"wait_seconds": ["2"]}, cfg)
    be = FakeBackend()
    mgr = RunManager(synchronous=True)
    form = {"payout_csv": [_PAYOUT], "password": ["pw"], "confirm": ["send"]}
    handle_send(reviewed(form, cfg), cfg, tmp_path / "k.enc", serve_mod.load_prefs(cfg),
                mgr, backend_builder=lambda *a, **k: be)
    assert mgr.state == "done" and len(be.pay_calls) == 3
    assert slept == [2, 2]


def test_the_app_refuses_a_send_on_a_bad_wait_in_the_file(tmp_path):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text('wait_seconds = "later"\n', encoding="utf-8")
    prefs = serve_mod.load_prefs(cfg)
    assert prefs["wait_error"] and prefs["wait_seconds"] == 0
    built = []
    mgr = RunManager(synchronous=True)
    form = {"payout_csv": [_PAYOUT], "password": ["pw"], "confirm": ["send"]}
    status, page = handle_send(reviewed(form, cfg), cfg, tmp_path / "k.enc", prefs, mgr,
                               backend_builder=lambda *a, **k: built.append(1))
    assert status == 200 and "wait between payments" in page and "Nothing was sent" in page
    assert built == [] and mgr.state != "running"            # no key unlocked, no run
    assert "isn&rsquo;t valid" in serve_mod.render_settings_page(cfg, tmp_path / "k.enc",
                                                                 prefs)
