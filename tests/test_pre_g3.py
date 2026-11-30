"""Before the desktop app: one copy per port, local time, names kept, one Review.

Mock backends only: ZERO real sends, no real key.
"""

from __future__ import annotations

import pytest

import kesa.serve as serve_mod
from kesa.serve import PortInUse, build_server


# --------------------------------------------------------------------------- #
# A second copy can't take a port that's in use.                              #
# --------------------------------------------------------------------------- #
def test_a_second_server_on_the_same_port_fails_clearly(tmp_path):
    first = build_server(port=0, config_path=tmp_path / "kesa.toml")
    try:
        port = first.server_address[1]
        with pytest.raises(PortInUse) as exc:
            build_server(port=port, config_path=tmp_path / "kesa.toml")
        assert f"Port {port} is already in use" in str(exc.value)
        assert "--port" in str(exc.value)
    finally:
        first.server_close()


def test_kesa_serve_says_so_and_exits_2(tmp_path, capsys, monkeypatch):
    from kesa import cli
    first = build_server(port=0, config_path=tmp_path / "kesa.toml")
    try:
        port = first.server_address[1]
        rc = cli.main(["serve", "--config", str(tmp_path / "kesa.toml"), "--port", str(port)])
        assert rc == 2 and "already in use" in capsys.readouterr().err
    finally:
        first.server_close()


# --------------------------------------------------------------------------- #
# Local time on screen; files keep UTC.                                        #
# --------------------------------------------------------------------------- #
from datetime import datetime, timedelta, timezone             # noqa: E402

from kesa import timefmt                                       # noqa: E402

_T = datetime(2026, 11, 24, 18, 31, tzinfo=timezone.utc)


def _in_zone(monkeypatch, hours, minutes=0):
    tz = timezone(timedelta(hours=hours, minutes=minutes))
    monkeypatch.setattr(timefmt, "local", lambda when: (
        when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when).astimezone(tz))


def test_johannesburg_reads_its_own_time(monkeypatch):
    _in_zone(monkeypatch, 2)
    assert timefmt.zone(_T) == "UTC+2"
    # One format on screen: the date, then the time; the zone beside it.
    assert timefmt.stamp(_T) == "24 Nov 2026, 20:31 (UTC+2)"
    assert timefmt.day_time(_T) == "24 Nov 2026, 20:31"
    assert timefmt.hhmm(_T) == "20:31"


def test_other_zones_and_utc_itself(monkeypatch):
    _in_zone(monkeypatch, -5, -30)
    assert timefmt.zone(_T) == "UTC-5:30"
    _in_zone(monkeypatch, 0)
    assert timefmt.zone(_T) == "UTC" and timefmt.stamp(_T) == "24 Nov 2026, 18:31 (UTC)"


def test_late_utc_is_tomorrow_locally(monkeypatch):
    # 23:30 UTC is 01:30 the next day in Johannesburg: the date is local too.
    _in_zone(monkeypatch, 2)
    late = datetime(2026, 11, 24, 23, 30, tzinfo=timezone.utc)
    assert timefmt.stamp(late) == "25 Nov 2026, 01:30 (UTC+2)"


def test_the_results_file_keeps_utc(tmp_path, monkeypatch):
    # Display only: what is written into the results file stays UTC.
    _in_zone(monkeypatch, 2)
    from kesa.held import verdict_updates, OUTCOME_SENT
    up = verdict_updates(OUTCOME_SENT, "unknown", "", _T)
    assert "2026-11-24 18:31 UTC" in up["error"] and "20:31" not in up["error"]


# --------------------------------------------------------------------------- #
# Names stay with each row: builder -> payout CSV -> results -> Review/report.  #
# --------------------------------------------------------------------------- #
from kesa import runs                                          # noqa: E402
from kesa.csv_io import load_results                           # noqa: E402
from test_repeat_payouts import (_PAYOUT, _ROSTER, _build, _connect,   # noqa: E402
                                 _review, _send)


def test_built_payouts_keep_each_name(tmp_path):
    _, csv_text = _build()
    assert csv_text.splitlines()[0] == "name,address,amount_sats,memo,id"
    assert [r.name for r in serve_mod._rows_from_csv_text(csv_text)] == ["Alice", "Bob", "Carol"]


def test_review_report_and_results_show_the_names(tmp_path):
    cfg, kf = _connect(tmp_path)
    _, csv_text = _build()
    page = _review(cfg, kf, csv_text)
    assert '<div class="who">Alice</div>' in page and '<div class="who">Carol</div>' in page
    _send(cfg, kf, csv_text)
    rp = runs.results_path_for_payout(cfg, csv_text)
    assert rp.read_text(encoding="utf-8").splitlines()[0].startswith("name,address,")
    assert {r.row.name for r in load_results(rp).values()} == {"Alice", "Bob", "Carol"}
    report = serve_mod.render_report_page(rp, run_active=None)
    assert '<div class="who">Bob</div>' in report


def test_a_payout_without_names_is_written_exactly_as_before(tmp_path):
    cfg, kf = _connect(tmp_path)
    _send(cfg, kf, _PAYOUT)
    rp = runs.results_path_for_payout(cfg, _PAYOUT)
    assert rp.read_text(encoding="utf-8").splitlines()[0].startswith("address,amount_sats,memo,id,")


def test_a_corrected_name_is_the_same_payout_never_paid_again(tmp_path):
    # Names are shown, never part of which payout it is: fixing "Bob" to
    # "Robert" in the file reaches the same results file, so it resumes.
    cfg, kf = _connect(tmp_path)
    _, csv_text = _build()
    _send(cfg, kf, csv_text)
    renamed = csv_text.replace("Bob,", "Robert,")
    no_names = "\n".join(line.split(",", 1)[1] for line in csv_text.splitlines()) + "\n"
    rp = runs.results_path_for_payout(cfg, csv_text)
    for other in (renamed, no_names):
        assert runs.results_path_for_payout(cfg, other) == rp
        page = _review(cfg, kf, other)
        assert "<b>Already paid</b>" in page and 'action="/send"' not in page


# --------------------------------------------------------------------------- #
# Review fixes.                                                               #
# --------------------------------------------------------------------------- #
def test_a_time_written_into_the_results_file_says_its_zone(monkeypatch):
    from kesa import held
    _in_zone(monkeypatch, 2)
    expires = datetime(2026, 11, 25, 20, 0, tzinfo=timezone.utc)
    assert held._hhmm(expires.timestamp()) == "22:00 (UTC+2)"


def test_a_date_the_os_cant_convert_stays_in_utc():
    odd = datetime(1960, 1, 2, 3, 4, tzinfo=timezone.utc)
    # Windows' local-time conversion refuses it; shown in UTC, never raised.
    assert "1960" in timefmt.day_time(odd) and "1960" in timefmt.stamp(odd)
    from kesa.report import render_report
    from kesa.csv_io import ResultRecord
    from kesa.models import PayoutRow
    rec = ResultRecord(row=PayoutRow(address="a@blink.sv", amount_sats=1), status="paid",
                       settled_at="1960-01-02T03:04:00Z")
    assert "1960" in render_report([rec], input_name="x", live=True, running=False)


def test_no_recheck_once_rows_are_excluded(tmp_path):
    import json
    cfg, kf = _connect(tmp_path)
    rows = serve_mod._rows_from_csv_text(_PAYOUT)
    checked = json.dumps({rows[0].key(): "unresolvable address"})
    status, page = serve_mod.handle_review({"payout_csv": [_PAYOUT], "checked": [checked]},
                                           cfg, kf, {"fee_buffer": 0})
    assert status == 200 and "Check addresses" not in page
    assert 'name="checked"' in page                 # the exclusion rides on to /send


def test_kesa_split_keeps_names(tmp_path):
    from kesa import cli
    roster = tmp_path / "roster.csv"
    roster.write_text(_ROSTER, encoding="utf-8")
    out = tmp_path / "payout.csv"
    assert cli.main(["split", str(roster), "--out", str(out)]) == 0
    assert out.read_text(encoding="utf-8").splitlines()[0] == "name,address,amount_sats,memo,id"
