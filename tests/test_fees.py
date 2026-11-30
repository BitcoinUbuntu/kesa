"""The hybrid fee buffer: one helper, used by the CLI and the GUI alike.

Buffer = per_payment sats x payments sent this run + percent% of the total sent,
integer maths, rounded up, never negative. The runner's precheck (balance >=
total + buffer, fail closed) is unchanged; it just receives the computed int.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from conftest import FakeBackend, reviewed, stand_in_key

import kesa.cli as cli
import kesa.serve as serve_mod
from kesa.config import ConfigError, load_config
from kesa.csv_io import ResultRecord, read_payouts, write_results
from kesa.fees import (SAFE_FEE_PER_PAYMENT, SAFE_FEE_PERCENT, FeeBuffer, fee_buffer_for,
                       format_percent, low_buffer_warning, min_safe_buffer,
                       parse_percent, policy_from_config, resolve_fee_buffer)
from kesa.models import ResolveResult
from kesa.planner import build_plan, format_plan
from kesa.runner import PreflightError, run
from kesa.serve import RunManager, handle_review, handle_send

_PAYOUT = (
    "address,amount_sats,memo,id\n"
    "a@blink.sv,21,first,r1\n"
    "b@blink.sv,50,second,r2\n"
    "c@blink.sv,100,third,r3\n"   # 3 payments, 171 sats
)
# Default hybrid for that batch: 3 x 10 + ceil(1% of 171 = 1.71) = 30 + 2 = 32.
_NEED = 171 + 32

_ENV = ("KESA_FEE_BUFFER", "KESA_FEE_PER_PAYMENT", "KESA_FEE_PERCENT",
        "BLINK_API_KEY", "BLINK_WALLET_ID")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


def _csv(tmp_path, text=_PAYOUT):
    p = tmp_path / "in.csv"
    p.write_text(text, encoding="utf-8")
    return p


# --------------------------------------------------------------------------- #
# The helper.                                                                 #
# --------------------------------------------------------------------------- #
def test_defaults_are_10_per_payment_plus_1_percent():
    assert fee_buffer_for(3, 63) == 31            # 30 + ceil(0.63)
    assert fee_buffer_for(1, 63) == 11
    assert fee_buffer_for(3, 171) == 32


def test_zero_batch_needs_no_buffer():
    assert fee_buffer_for(0, 0) == 0
    assert fee_buffer_for(0, 0, 50, 5) == 0


def test_large_batch():
    assert fee_buffer_for(500, 10_000_000) == 5_000 + 100_000
    assert fee_buffer_for(1, 2_100_000_000_000_000, 10, "0.01") == 10 + 210_000_000_000


def test_percent_part_rounds_up_never_down():
    assert fee_buffer_for(0, 100, 0, 1) == 1      # exact
    assert fee_buffer_for(0, 101, 0, 1) == 2      # 1.01 -> 2
    assert fee_buffer_for(0, 1, 0, 1) == 1        # 0.01 -> 1
    assert fee_buffer_for(0, 1, 0, "0.001") == 1  # any fraction rounds up
    assert fee_buffer_for(0, 1000, 0, "0.1") == 1


def test_percent_is_exact_not_float():
    # 0.1 as a float is not exactly a tenth; the helper must not over/under-shoot.
    assert fee_buffer_for(0, 1000, 0, 0.1) == 1
    assert fee_buffer_for(0, 3000, 0, 0.3) == 9
    assert fee_buffer_for(0, 1000, 0, Decimal("12.5")) == 125


def test_percent_edges():
    assert fee_buffer_for(2, 500, 10, 0) == 20     # 0% -> per-payment part only
    assert fee_buffer_for(2, 500, 0, 100) == 500   # 100% -> the whole total
    assert fee_buffer_for(2, 500, 0, 0) == 0
    for bad in (-1, "100.01", "abc", "", "nan", "inf", None, True):
        with pytest.raises(ValueError):
            fee_buffer_for(1, 100, 10, bad)


def test_bad_inputs_refused_never_negative():
    for kw in ({"n_payments": -1, "total_sats": 1}, {"n_payments": 1, "total_sats": -1},
               {"n_payments": 1.5, "total_sats": 1}, {"n_payments": True, "total_sats": 1}):
        with pytest.raises(ValueError):
            fee_buffer_for(**kw)
    for bad in (-1, "1.5", "x", True):
        with pytest.raises(ValueError):
            fee_buffer_for(1, 1, bad, 1)


def test_format_percent_and_basis():
    assert format_percent(1) == "1"
    assert format_percent("0.50") == "0.5"
    assert format_percent(10) == "10"
    assert format_percent("100") == "100"
    assert parse_percent(0.1) == Decimal("0.1")
    assert FeeBuffer().basis() == "10/payment + 1%"
    assert FeeBuffer(per_payment=1000, percent=Decimal("0.5")).basis() == "1,000/payment + 0.5%"
    assert FeeBuffer(flat=500).basis() == "flat"


def test_counts_only_rows_sent_this_run(tmp_path):
    rows = read_payouts(_csv(tmp_path))
    prior = {
        "r1": ResultRecord(row=rows[0], status="paid"),      # not sent again
        "r2": ResultRecord(row=rows[1], status="unknown"),   # held, not sent
    }
    plan = build_plan(rows, backend=None, prior=prior, resolve=False)
    assert FeeBuffer().for_plan(plan) == 10 + 1               # only c (100 sats)
    be = FakeBackend(resolves={"c@blink.sv": ResolveResult(ok=False, detail="404")})
    plan = build_plan(rows, be, prior=None, resolve=True)    # c invalid
    assert FeeBuffer().for_plan(plan) == 20 + 1               # a + b = 71 sats


def test_resolve_fee_buffer():
    plan = build_plan([], backend=None, resolve=False)
    assert resolve_fee_buffer(500, plan) == 500
    assert resolve_fee_buffer(FeeBuffer(), plan) == 0
    for bad in (-1, True, "500", 1.5, None):
        with pytest.raises(ValueError):
            resolve_fee_buffer(bad, plan)


# --------------------------------------------------------------------------- #
# Config + migration of the old flat key.                                     #
# --------------------------------------------------------------------------- #
def test_policy_from_config():
    assert policy_from_config({}) == FeeBuffer()
    assert policy_from_config({"fee_per_payment": 5, "fee_percent": 0.5}) == \
        FeeBuffer(per_payment=5, percent=Decimal("0.5"))
    # Only the old key: kept as a flat buffer, exactly as before.
    assert policy_from_config({"fee_buffer": 500}) == FeeBuffer(flat=500)
    # Either new key present: the old key is ignored.
    assert policy_from_config({"fee_buffer": 500, "fee_percent": 2}).flat is None
    for bad in ({"fee_buffer": -1}, {"fee_per_payment": "x"}, {"fee_percent": 101}):
        with pytest.raises(ValueError):
            policy_from_config(bad)


def test_load_config_hybrid_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = load_config()
    assert cfg.fee_policy == FeeBuffer()


def test_load_config_old_key_is_flat(tmp_path):
    p = tmp_path / "kesa.toml"
    p.write_text("[kesa]\nfee_buffer = 500\n", encoding="utf-8")
    assert load_config(str(p)).fee_policy == FeeBuffer(flat=500)


def test_load_config_env_and_override(tmp_path, monkeypatch):
    p = tmp_path / "kesa.toml"
    p.write_text("[kesa]\nfee_per_payment = 5\nfee_percent = 2\n", encoding="utf-8")
    assert load_config(str(p)).fee_policy == FeeBuffer(per_payment=5, percent=Decimal(2))
    monkeypatch.setenv("KESA_FEE_PERCENT", "0.25")
    assert load_config(str(p)).fee_policy == FeeBuffer(per_payment=5, percent=Decimal("0.25"))
    monkeypatch.setenv("KESA_FEE_BUFFER", "700")
    assert load_config(str(p)).fee_policy.flat == 700
    assert load_config(str(p), fee_buffer_override=0).fee_policy.flat == 0


def test_load_config_env_hybrid_beats_old_file_key(tmp_path, monkeypatch):
    p = tmp_path / "kesa.toml"
    p.write_text("fee_buffer = 500\n", encoding="utf-8")
    monkeypatch.setenv("KESA_FEE_PER_PAYMENT", "20")
    assert load_config(str(p)).fee_policy == FeeBuffer(per_payment=20)


def test_load_config_rejects_bad_values(tmp_path, monkeypatch):
    p = tmp_path / "kesa.toml"
    p.write_text("fee_percent = 150\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(str(p))
    p.write_text("", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(str(p), fee_buffer_override=-5)
    monkeypatch.setenv("KESA_FEE_BUFFER", "-1")
    with pytest.raises(ConfigError):
        load_config(str(p))


# --------------------------------------------------------------------------- #
# The runner: the precheck receives the computed int.                         #
# --------------------------------------------------------------------------- #
def test_runner_precheck_uses_hybrid(tmp_path):
    rows = read_payouts(_csv(tmp_path))
    be = FakeBackend(balance_sats=_NEED - 1)
    with pytest.raises(PreflightError) as exc:
        run(rows, be, tmp_path / "r.csv", fee_buffer=FeeBuffer(), confirm=True)
    assert be.pay_calls == []
    assert "32 fee buffer" in str(exc.value)
    be = FakeBackend(balance_sats=_NEED)
    _, summary = run(rows, be, tmp_path / "r2.csv", fee_buffer=FeeBuffer(), confirm=True)
    assert summary.paid == 3


def test_runner_buffer_ignores_paid_and_held_rows(tmp_path):
    rows = read_payouts(_csv(tmp_path))
    out = tmp_path / "r.csv"
    write_results(out, [ResultRecord(row=rows[0], status="paid"),
                        ResultRecord(row=rows[1], status="unknown"),
                        ResultRecord(row=rows[2])])
    be = FakeBackend(balance_sats=100 + 10)             # one short of 100 + (10 + 1)
    with pytest.raises(PreflightError):
        run(rows, be, out, fee_buffer=FeeBuffer(), confirm=True)
    assert be.pay_calls == []
    be = FakeBackend(balance_sats=100 + 11)             # only c is sent: 10 + 1
    _, summary = run(rows, be, out, fee_buffer=FeeBuffer(), confirm=True)
    assert summary.paid == 1 and len(be.pay_calls) == 1


def test_runner_refuses_negative_or_bad_buffer(tmp_path):
    rows = read_payouts(_csv(tmp_path))
    for bad in (-1, None, "10"):
        be = FakeBackend()
        with pytest.raises(PreflightError):
            run(rows, be, tmp_path / "r.csv", fee_buffer=bad, confirm=True)
        assert be.pay_calls == []


def test_format_plan_shows_basis(tmp_path):
    plan = build_plan(read_payouts(_csv(tmp_path)), backend=None, resolve=False)
    text = format_plan(plan, live=False, fee_buffer=32, fee_basis="10/payment + 1%")
    assert "32 sats held back (10/payment + 1%)" in text


# --------------------------------------------------------------------------- #
# The CLI: hybrid by default, --fee-buffer / KESA_FEE_BUFFER flat override.    #
# --------------------------------------------------------------------------- #
def _cli_live(tmp_path, monkeypatch, balance, *extra):
    monkeypatch.chdir(tmp_path)
    stand_in_key(monkeypatch, tmp_path)
    monkeypatch.setenv("BLINK_WALLET_ID", "w1")
    be = FakeBackend(balance_sats=balance)
    monkeypatch.setattr(cli, "build_backend", lambda config: be)
    rc = cli.main(["pay", str(_csv(tmp_path)), "--confirm", "--no-resolve", *extra])
    return rc, be


def test_cli_live_uses_hybrid(tmp_path, monkeypatch, capsys):
    rc, be = _cli_live(tmp_path, monkeypatch, _NEED - 1)
    assert rc == 3 and be.pay_calls == []
    assert f"need {_NEED}" in capsys.readouterr().err


def test_cli_live_hybrid_enough(tmp_path, monkeypatch, capsys):
    rc, be = _cli_live(tmp_path, monkeypatch, _NEED)
    assert rc == 0 and len(be.pay_calls) == 3
    assert "32 sats held back (10/payment + 1%)" in capsys.readouterr().out


def test_cli_flat_override(tmp_path, monkeypatch):
    rc, be = _cli_live(tmp_path, monkeypatch, 171, "--fee-buffer", "0")
    assert rc == 0 and len(be.pay_calls) == 3


def test_cli_env_flat_override(tmp_path, monkeypatch):
    monkeypatch.setenv("KESA_FEE_BUFFER", "1000")
    rc, be = _cli_live(tmp_path, monkeypatch, _NEED)
    assert rc == 3 and be.pay_calls == []


def test_cli_negative_override_refused(tmp_path, monkeypatch):
    rc, be = _cli_live(tmp_path, monkeypatch, 10_000, "--fee-buffer", "-50")
    assert rc == 2 and be.pay_calls == []


def test_cli_dry_run_prints_hybrid(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["pay", str(_csv(tmp_path)), "--no-resolve"]) == 0
    assert "32 sats held back (10/payment + 1%)" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# The GUI: prefs, settings, summary, send.                                    #
# --------------------------------------------------------------------------- #
def test_prefs_default_to_hybrid(tmp_path):
    prefs = serve_mod.load_prefs(tmp_path / "kesa.toml")
    assert (prefs["fee_per_payment"], prefs["fee_percent"], prefs["fee_buffer"]) == (10, "1", None)
    assert serve_mod._fee_policy(prefs) == FeeBuffer()
    assert serve_mod._fee_policy(None) == FeeBuffer()     # never a 0 buffer


def test_prefs_old_key_keeps_working_then_migrates_on_save(tmp_path):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text('[kesa]\nwallet_id = "w1"\nfee_buffer = 500\n', encoding="utf-8")
    prefs = serve_mod.load_prefs(cfg)
    assert prefs["fee_buffer"] == 500
    assert serve_mod._fee_policy(prefs) == FeeBuffer(flat=500)
    page = serve_mod.render_settings_page(cfg, tmp_path / "k.enc", prefs)
    assert "Now a flat 500 sats" in page
    ok, err = serve_mod.handle_save_preferences(
        {"fee_per_payment": ["10"], "fee_percent": ["1"]}, cfg)
    assert ok, err
    text = cfg.read_text(encoding="utf-8")
    assert "fee_buffer" not in text and 'wallet_id = "w1"' in text
    prefs = serve_mod.load_prefs(cfg)
    assert prefs["fee_buffer"] is None
    assert serve_mod._fee_policy(prefs) == FeeBuffer()
    assert "Now a flat" not in serve_mod.render_settings_page(cfg, tmp_path / "k.enc", prefs)


def test_prefs_malformed_values_fall_back(tmp_path):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text('fee_per_payment = "x"\nfee_percent = 0.5\n', encoding="utf-8")
    prefs = serve_mod.load_prefs(cfg)
    assert (prefs["fee_per_payment"], prefs["fee_percent"]) == (10, "0.5")
    cfg.write_text('fee_buffer = "junk"\n', encoding="utf-8")
    assert serve_mod._fee_policy(serve_mod.load_prefs(cfg)) == FeeBuffer()


@pytest.mark.parametrize("per,pct,ok", [
    ("0", "0", True), ("25", "2.5", True), ("10", "100", True), ("10", "0.01", True),
    ("-1", "1", False), ("1.5", "1", False), ("x", "1", False), ("", "1", False),
    ("10", "-0.1", False), ("10", "100.5", False), ("10", "abc", False),
    ("10", "nan", False), ("10", "", False),
])
def test_settings_save_validates(tmp_path, per, pct, ok):
    cfg = tmp_path / "kesa.toml"
    good, err = serve_mod.handle_save_preferences(
        {"fee_per_payment": [per], "fee_percent": [pct]}, cfg)
    assert good is ok
    if not ok:
        assert "fee buffer" in err.lower() and not cfg.exists()


def test_settings_save_round_trips_decimal_percent(tmp_path):
    cfg = tmp_path / "kesa.toml"
    assert serve_mod.handle_save_preferences(
        {"fee_per_payment": ["5"], "fee_percent": ["0.1"]}, cfg)[0]
    prefs = serve_mod.load_prefs(cfg)
    assert (prefs["fee_per_payment"], prefs["fee_percent"]) == (5, "0.1")
    assert serve_mod._fee_policy(prefs) == FeeBuffer(per_payment=5, percent=Decimal("0.1"))


def test_settings_page_fields_and_hints(tmp_path):
    page = serve_mod.render_settings_page(tmp_path / "kesa.toml", tmp_path / "k.enc",
                                          serve_mod.load_prefs(tmp_path / "kesa.toml"))
    assert "Fee buffer per payment (sats)" in page and "Fee buffer (% of total)" in page
    assert 'name="fee_per_payment"' in page and 'value="10"' in page
    assert 'name="fee_percent"' in page and 'value="1"' in page
    assert "—" not in page                      # no em dashes


def test_review_summary_shows_figure_and_basis(tmp_path):
    cfg = tmp_path / "kesa.toml"
    prefs = serve_mod.load_prefs(cfg)
    _, page = handle_review({"payout_csv": [_PAYOUT]}, cfg, tmp_path / "k.enc", prefs)
    assert "32 sats (10/payment + 1%)" in page
    assert f"{_NEED:,} sats" in page                  # Needed
    assert "routing fees" in page                     # the note stays


def test_review_summary_shows_a_custom_hybrid_basis(tmp_path):
    status, page = handle_review({"payout_csv": [_PAYOUT]}, tmp_path / "kesa.toml",
                                 tmp_path / "k.enc", {"fee_buffer": None,
                                                      "fee_per_payment": 5,
                                                      "fee_percent": "2"})
    assert status == 200
    assert "19 sats (5/payment + 2%)" in page         # 15 + ceil(3.42)


def test_review_summary_flat(tmp_path):
    cfg = tmp_path / "kesa.toml"
    _, page = handle_review({"payout_csv": [_PAYOUT]}, cfg, tmp_path / "k.enc",
                            {"fee_buffer": 500})
    assert "500 sats (flat)" in page


def _send(tmp_path, prefs, balance):
    be = FakeBackend(balance_sats=balance)
    mgr = RunManager(synchronous=True)
    form = {"payout_csv": [_PAYOUT], "password": ["pw"], "confirm": ["send"]}
    handle_send(reviewed(form, tmp_path / "kesa.toml"), tmp_path / "kesa.toml",
                tmp_path / "k.enc", prefs, mgr,
                backend_builder=lambda *a, **k: be)
    return mgr, be


def test_gui_send_precheck_uses_hybrid(tmp_path):
    prefs = serve_mod.load_prefs(tmp_path / "kesa.toml")
    mgr, be = _send(tmp_path, prefs, _NEED - 1)
    assert mgr.state == "error" and be.pay_calls == []
    assert "need 203," in mgr.error_message      # 171 + the 32 buffer
    mgr, be = _send(tmp_path, prefs, _NEED)
    assert mgr.state == "done" and len(be.pay_calls) == 3


def test_gui_send_without_prefs_still_holds_a_buffer(tmp_path):
    mgr, be = _send(tmp_path, None, _NEED - 1)        # was 0 before; now the default 32
    assert mgr.state == "error" and be.pay_calls == []
    mgr, be = _send(tmp_path, None, _NEED)
    assert mgr.state == "done" and len(be.pay_calls) == 3


def test_percent_decimal_places_capped():
    assert parse_percent("0.0001") == Decimal("0.0001")
    assert parse_percent("1.50000") == Decimal("1.5")     # trailing zeros are fine
    for bad in ("0.00001", "1e-400", "1e-99999999", "1.00000000000000001"):
        with pytest.raises(ValueError):
            parse_percent(bad)


def test_runner_malformed_policy_is_a_preflight_error(tmp_path):
    be = FakeBackend()
    with pytest.raises(PreflightError):
        run(read_payouts(_csv(tmp_path)), be, tmp_path / "r.csv",
            fee_buffer=FeeBuffer(per_payment="abc"), confirm=True)
    assert be.pay_calls == []


@pytest.mark.parametrize("bad", ['fee_percent = "5%"', "fee_per_payment = 50.5",
                                 'fee_buffer = "5000 sats"'])
def test_gui_refuses_send_on_malformed_fee_setting(tmp_path, bad):
    cfg = tmp_path / "kesa.toml"
    cfg.write_text(bad + "\n", encoding="utf-8")
    prefs = serve_mod.load_prefs(cfg)
    assert prefs["fee_error"]
    built = []
    mgr = RunManager(synchronous=True)
    form = {"payout_csv": [_PAYOUT], "password": ["pw"], "confirm": ["send"]}
    status, page = handle_send(reviewed(form, cfg), cfg, tmp_path / "k.enc", prefs, mgr,
                               backend_builder=lambda *a, **k: built.append(1))
    assert status == 200 and "valid" in page and "Nothing was sent" in page
    assert built == [] and mgr.state != "running"      # no key unlocked, no run
    settings = serve_mod.render_settings_page(cfg, tmp_path / "k.enc", prefs)
    assert "isn&rsquo;t valid" in settings
    ok, err = serve_mod.handle_save_preferences(
        {"fee_per_payment": ["10"], "fee_percent": ["1"]}, cfg)
    assert ok, err
    assert not serve_mod.load_prefs(cfg)["fee_error"]


# --------------------------------------------------------------------------- #
# Minimum safe buffer: a warning only, never a block.                         #
# --------------------------------------------------------------------------- #
# For _PAYOUT: 3 x 10 + ceil(0.5% of 171 = 0.855) = 31.
_SAFE = 31


def test_min_safe_buffer_estimate():
    assert (SAFE_FEE_PER_PAYMENT, SAFE_FEE_PERCENT) == (10, Decimal("0.5"))
    assert min_safe_buffer(3, 171) == _SAFE
    assert min_safe_buffer(0, 0) == 0
    assert min_safe_buffer(1, 1_000_000) == 10 + 5_000
    # The default hybrid is never below it, so the default never warns.
    for n, total in ((1, 1), (3, 171), (500, 10_000_000), (7, 999_999)):
        assert fee_buffer_for(n, total) >= min_safe_buffer(n, total)


def test_warning_only_when_below():
    assert low_buffer_warning(_SAFE, 3, 171) is None
    assert low_buffer_warning(_SAFE + 100, 3, 171) is None
    assert low_buffer_warning(0, 0, 0) is None                # nothing to send
    msg = low_buffer_warning(5, 3, 171)
    assert msg == "Fee buffer 5 sats looks low for this run \u2013 about 31 sats is safer."
    assert "\u2014" not in msg


def test_cli_dry_run_warns_on_low_flat_override(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["pay", str(_csv(tmp_path)), "--no-resolve", "--fee-buffer", "5"]) == 0
    out = capsys.readouterr().out
    assert "WARNING: Fee buffer 5 sats looks low for this run" in out
    assert cli.main(["pay", str(_csv(tmp_path)), "--no-resolve"]) == 0
    assert "looks low" not in capsys.readouterr().out


def test_low_buffer_never_blocks_a_send(tmp_path, monkeypatch):
    # A low flat buffer warns but the run goes ahead when the precheck passes.
    rc, be = _cli_live(tmp_path, monkeypatch, 171 + 5, "--fee-buffer", "5")
    assert rc == 0 and len(be.pay_calls) == 3
    (tmp_path / "app").mkdir()        # the app elsewhere: its own runs/ (same folder = resumed)
    mgr, be = _send(tmp_path / "app", {"fee_buffer": 5}, 171 + 5)
    assert mgr.state == "done" and len(be.pay_calls) == 3


def test_low_buffer_precheck_still_fails_closed(tmp_path):
    mgr, be = _send(tmp_path, {"fee_buffer": 5}, 171 + 4)
    assert mgr.state == "error" and be.pay_calls == []


def test_gui_warning_line_on_review(tmp_path):
    cfg = tmp_path / "kesa.toml"
    low = {"fee_buffer": None, "fee_per_payment": 1, "fee_percent": "0"}  # 3 sats
    _, review = handle_review({"payout_csv": [_PAYOUT]}, cfg, tmp_path / "k.enc", low)
    line = "Fee buffer 3 sats looks low for this run \u2013 about 31 sats is safer."
    assert review.count(line) == 1 and 'class="banner warn"' in review
    _, ok_page = handle_review({"payout_csv": [_PAYOUT]}, cfg, tmp_path / "k.enc",
                               serve_mod.load_prefs(cfg))
    assert "looks low" not in ok_page
