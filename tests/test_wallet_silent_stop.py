"""A wallet that stops answering stops the run; a Blink send needs its wallet ID.

Both from the Fable audit (17 Dec 2026). A run never stopped for an unknown
outcome, so a wallet that went silent part way turned every remaining row into
a held row (each needing Give up or a 30-day wait). Now UNKNOWNS_IN_A_ROW sends
in a row with no answer stop it: the rest stay unsent for a resume. One unknown
still never stops a run (a slow route to one person).

The app built a Blink backend with no wallet ID when kesa.toml was missing or
unreadable, and Review offered Send. Now neither happens. Fakes only: no
network, no real wallet.
"""
from __future__ import annotations

import pytest

from conftest import FakeBackend
from kesa import runner
from kesa import serve as serve_mod
from kesa.backends.blink import _pick_wallet
from kesa.csv_io import load_results, read_payouts
from kesa.keystore import write_keyfile
from kesa.models import Outcome, PayResult
from kesa.models import UNKNOWNS_IN_A_ROW, WALLET_SILENT_NOTE
from kesa.report import report_path_for, short_note
from kesa.runner import run

PEOPLE = [f"p{i}@blink.sv" for i in range(1, 9)]


def _payout(tmp_path):
    f = tmp_path / "payout.csv"
    f.write_text("address,amount_sats\n" + "".join(f"{a},{10 + i}\n"
                                                    for i, a in enumerate(PEOPLE)),
                 encoding="utf-8")
    return read_payouts(str(f))


class GoesSilent(FakeBackend):
    """Pays until ``after`` sends, then never answers (outcome unknown)."""

    def __init__(self, after=None, unknown_for=(), **kw):
        super().__init__(**kw)
        self.after, self.unknown_for = after, set(unknown_for)

    def pay(self, address, amount_sats, memo="", known_tx_ids=frozenset()):
        res = super().pay(address, amount_sats, memo, known_tx_ids)
        silent = self.after is not None and len(self.pay_calls) > self.after
        if silent or address in self.unknown_for:
            # Worded as Blink and NWC word it.
            return PayResult(outcome=Outcome.UNKNOWN,
                             error="Outcome unknown after 'ReadTimeout'. Check your wallet.")
        return res


def _statuses(out):
    return [r.status for r in load_results(out).values()]


def test_a_wallet_that_goes_silent_stops_the_run_after_two(tmp_path):
    rows, out = _payout(tmp_path), tmp_path / "res.csv"
    be = GoesSilent(after=3)
    lines = []
    _plan, summary = run(rows, be, out, fee_buffer=0, confirm=True, progress=lines.append)
    assert UNKNOWNS_IN_A_ROW == 2
    assert _statuses(out) == ["paid"] * 3 + ["unknown"] * 2 + [""] * 3
    assert len(be.pay_calls) == 5                      # nothing asked after the stop
    assert summary.wallet_silent and summary.stopped_unsent == 3
    recs = list(load_results(out).values())
    assert WALLET_SILENT_NOTE in recs[4].error and WALLET_SILENT_NOTE not in recs[3].error
    assert any("2 payments in a row got no answer from the wallet" in l for l in lines)
    assert any("got no answer from the wallet – check them, then resume" in l
               for l in summary.as_lines())


def test_the_report_says_why_the_run_stopped(tmp_path):
    rows, out = _payout(tmp_path), tmp_path / "res.csv"
    run(rows, GoesSilent(after=3), out, fee_buffer=0, confirm=True)
    recs = list(load_results(out).values())
    assert short_note(recs[3].error) == "No clear answer from the wallet."
    assert short_note(recs[4].error) == f"No clear answer from the wallet. {WALLET_SILENT_NOTE}"
    page = report_path_for(out).read_text(encoding="utf-8")
    assert page.count("got no answer from the wallet") == 1


def test_a_stop_on_the_last_rows_promises_no_resume(tmp_path):
    rows, out = _payout(tmp_path), tmp_path / "res.csv"
    lines = []
    _plan, summary = run(rows, GoesSilent(after=6), out, fee_buffer=0, confirm=True,
                         progress=lines.append)
    assert _statuses(out) == ["paid"] * 6 + ["unknown"] * 2
    assert not summary.stopped_unsent
    assert not any(WALLET_SILENT_NOTE in r.error for r in load_results(out).values())
    assert not any("resume to send the rest" in l for l in lines)
    assert not any("stopped" in l for l in summary.as_lines())


def test_once_the_wallet_answers_a_resume_sends_only_the_rest(tmp_path):
    rows, out = _payout(tmp_path), tmp_path / "res.csv"
    run(rows, GoesSilent(after=3), out, fee_buffer=0, confirm=True)
    back = FakeBackend()
    run(rows, back, out, fee_buffer=0, confirm=True, resolve=False)
    assert [c["address"] for c in back.pay_calls] == PEOPLE[5:]   # held rows never resent
    assert _statuses(out) == ["paid"] * 3 + ["unknown"] * 2 + ["paid"] * 3


def test_one_unknown_never_stops_the_run(tmp_path):
    rows, out = _payout(tmp_path), tmp_path / "res.csv"
    _plan, summary = run(rows, GoesSilent(unknown_for={PEOPLE[2]}), out, fee_buffer=0,
                         confirm=True)
    assert _statuses(out).count("paid") == 7 and not summary.wallet_silent


def test_a_payment_between_two_unknowns_resets_the_count(tmp_path):
    rows, out = _payout(tmp_path), tmp_path / "res.csv"
    _plan, summary = run(rows, GoesSilent(unknown_for={PEOPLE[1], PEOPLE[3], PEOPLE[5]}),
                         out, fee_buffer=0, confirm=True)
    assert _statuses(out) == ["paid", "unknown", "paid", "unknown", "paid", "unknown",
                              "paid", "paid"]
    assert not summary.wallet_silent


def test_a_definite_failure_also_resets_the_count(tmp_path):
    rows, out = _payout(tmp_path), tmp_path / "res.csv"
    be = GoesSilent(unknown_for={PEOPLE[1], PEOPLE[3]},
                    pays={PEOPLE[2]: PayResult(outcome=Outcome.FAILURE, error="no route")})
    _plan, summary = run(rows, be, out, fee_buffer=0, confirm=True)
    assert _statuses(out)[:5] == ["paid", "unknown", "failed", "unknown", "paid"]
    assert not summary.wallet_silent


# --------------------------------------------------------------------------- #
# A Blink send needs its wallet ID                                            #
# --------------------------------------------------------------------------- #
PASSWORD = "correct horse battery"


@pytest.mark.parametrize("settings", [None, 'backend = "blink"\n', "this is = not toml [\n"],
                         ids=["no-settings-file", "no-wallet-id", "unreadable"])
def test_the_app_builds_no_blink_backend_without_a_wallet_id(tmp_path, settings):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    if settings is not None:
        cfg.write_text(settings, encoding="utf-8")
    write_keyfile(kf, "blink_test_not_real", PASSWORD)
    with pytest.raises(serve_mod.SendError, match="No wallet ID is saved"):
        serve_mod.build_send_backend(PASSWORD, cfg, kf)


def test_review_offers_no_send_without_a_wallet_id(tmp_path):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    cfg.write_text('backend = "blink"\n', encoding="utf-8")
    write_keyfile(kf, "blink_test_not_real", PASSWORD)
    _code, page = serve_mod.handle_review(
        {"payout_csv": ["address,amount_sats\r\na@blink.sv,21\r\n"]}, cfg, kf, {"fee_buffer": 0})
    assert 'action="/send"' not in page and "Connect a wallet</a> to send" in page


def test_blink_reads_no_wallet_but_the_one_named():
    listed = {"data": {"me": {"defaultAccount": {"wallets": [
        {"id": "usd-1", "walletCurrency": "USD"}, {"id": "btc-1", "walletCurrency": "BTC"}]}}}}
    assert _pick_wallet(listed, "btc-1")["id"] == "btc-1"
    assert _pick_wallet(listed, "") is None and _pick_wallet(listed, None) is None
    assert _pick_wallet(listed, "usd-1") is None
