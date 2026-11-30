"""Payout and roster files from someone else can't smuggle in spreadsheet
formulas, hidden characters or look-alike addresses, and a malformed file is a
plain error, never a crash. Checked where a file comes in; a payout that
already has a run always opens (it must still resume)."""

from __future__ import annotations

import pytest

from kesa import runs
from kesa import serve as serve_mod
from kesa.csv_io import CsvError, check_new_rows, load_results, parse_payouts
from kesa.split import SplitError, read_roster


def _check(text):
    check_new_rows(parse_payouts(text))


def _row(**cells):
    row = {"address": "a@blink.sv", "amount_sats": "21", "name": "", "memo": "", "id": ""}
    row.update(cells)
    cols = ("address", "amount_sats", "name", "memo", "id")
    return ("address,amount_sats,name,memo,id\n"
            + ",".join('"' + row[c].replace('"', '""') + '"' for c in cols) + "\n")


@pytest.mark.parametrize("column,value", [
    ("memo", '=HYPERLINK("http://x.example","click")'), ("memo", "=1+1"),
    ("memo", "@SUM(A1)"), ("memo", "+cmd|' /C calc'!A0"), ("memo", "-1+cmd|x"),
    ("name", "=1+1"), ("id", "@x(1)"),
])
def test_cells_a_spreadsheet_would_run_are_refused(column, value):
    with pytest.raises(CsvError, match="formula"):
        _check(_row(**{column: value}))


@pytest.mark.parametrize("column,value", [
    ("name", "@glenn"), ("name", "+27821234567"), ("memo", "- bonus"),
    ("memo", "-"), ("id", "+1"), ("memo", "@team thanks"),
])
def test_handles_phone_numbers_and_dashes_are_fine(column, value):
    _check(_row(**{column: value}))


@pytest.mark.parametrize("bad", ["‮", "‎", "⁦", "\x07"])
def test_reordering_or_control_characters_are_refused(bad):
    with pytest.raises(CsvError, match="hidden or control"):
        _check(_row(memo=f"h{bad}i"))
    with pytest.raises(CsvError, match="hidden or control"):
        _check(_row(name=f"Al{bad}ice"))


@pytest.mark.parametrize("bad", ["‮", "​", "‍", "­"])
def test_an_address_allows_no_hidden_character_at_all(bad):
    with pytest.raises(CsvError, match="hidden or control"):
        _check(_row(address=f"alice{bad}@blink.sv"))


def test_names_with_joiners_and_emoji_are_fine():
    # Persian with a zero-width non-joiner; an emoji built with a joiner.
    _check(_row(name="می‌خوام", memo="\U0001F469‍\U0001F4BB thanks"))


def test_look_alike_letters_in_an_address_are_refused():
    with pytest.raises(CsvError, match="outside plain ASCII"):
        _check(_row(address="аlice@blink.sv"))    # a Cyrillic "а"


def test_ordinary_text_still_reads():
    rows = parse_payouts("name,address,amount_sats,memo,id\n"
                         "Sipho Ndlovu,sipho@blink.sv,21,Thanks for June – well done!,r-1\n"
                         "Zoë,zoe@walletofsatoshi.com,50,Prize (1st),r-2\n")
    check_new_rows(rows)
    assert [r.name for r in rows] == ["Sipho Ndlovu", "Zoë"]


def test_a_mistyped_address_still_opens():
    # An old payout with a typo must open (to resume it or move the row out);
    # sending fails it safely.
    rows = parse_payouts("address,amount_sats\ntypo@blinksv,21\n")
    check_new_rows(rows)
    assert rows[0].address == "typo@blinksv"


def test_a_payout_that_already_has_a_run_always_opens(tmp_path):
    # Written before these checks: its memo now counts as a formula. Its run
    # must still resume, so Review opens it.
    cfg = tmp_path / "kesa.toml"
    text = "address,amount_sats,memo,id\na@blink.sv,21,=old memo,r1\n"
    rp = runs.results_path_for_payout(cfg, text)
    rp.parent.mkdir(parents=True)
    rp.write_text("address,amount_sats,memo,id,status\na@blink.sv,21,=old memo,r1,\n",
                  encoding="utf-8")
    status, _page = serve_mod.handle_review({"payout_csv": [text]}, cfg,
                                            tmp_path / "kesa.key.enc", {})
    assert status == 200
    status, page = serve_mod.handle_review(
        {"payout_csv": [text.replace("r1", "r2")]}, cfg, tmp_path / "kesa.key.enc", {})
    assert status == 400 and "formula" in page             # a NEW one is refused


def test_kesa_pay_refuses_a_new_payout_with_formula_text(tmp_path, monkeypatch, capsys):
    from kesa import cli
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kesa.toml").write_text("", encoding="utf-8")
    (tmp_path / "p.csv").write_text("address,amount_sats,memo\na@blink.sv,21,=1+1\n",
                                    encoding="utf-8")
    monkeypatch.setattr(cli, "build_backend", lambda c: pytest.fail("no backend"))
    assert cli.main(["pay", "p.csv", "--no-resolve"]) == 2
    assert "formula" in capsys.readouterr().err


def test_a_roster_gets_the_same_checks(tmp_path):
    p = tmp_path / "team.csv"
    p.write_text("name,address\n=cmd,a@blink.sv\n", encoding="utf-8")
    with pytest.raises(SplitError, match="formula"):
        read_roster(p)
    p.write_text("name,address\nAl‮ice,a@blink.sv\n", encoding="utf-8")
    with pytest.raises(SplitError, match="hidden or control"):
        read_roster(p)
    p.write_text("name,address\n@sipho,a@blink.sv\n", encoding="utf-8")
    assert read_roster(p)[0].name == "@sipho"


def test_an_oversized_field_is_a_plain_error_not_a_crash(tmp_path):
    huge = "x" * 200_000
    with pytest.raises(CsvError, match="couldn't be read as CSV"):
        parse_payouts(f'address,amount_sats,memo\na@blink.sv,21,"{huge}\n')
    rp = tmp_path / "r.results.csv"
    rp.write_text(f'address,amount_sats,memo,status\na@blink.sv,21,"{huge}",paid\n',
                  encoding="utf-8")
    with pytest.raises(CsvError, match="couldn't be read as CSV"):
        load_results(rp)
    p = tmp_path / "team.csv"
    p.write_text(f'address,name\na@blink.sv,"{huge}\n', encoding="utf-8")
    with pytest.raises(SplitError, match="couldn't be read as CSV"):
        read_roster(p)


def test_no_route_skips_the_new_payout_checks(tmp_path):
    cfg, kf = tmp_path / "kesa.toml", tmp_path / "kesa.key.enc"
    text = "address,amount_sats,memo\na@blink.sv,21,=HYPERLINK(1)\n"
    status, page = serve_mod.handle_review({"payout_csv": [text], "new_payout": ["1"]},
                                           cfg, kf, {})
    assert status == 400 and "formula" in page
    status, page = serve_mod.handle_send(
        {"payout_csv": [text], "confirm": ["send"], "password": ["x" * 12]},
        cfg, kf, {}, serve_mod.RunManager(synchronous=True))
    assert status == 400 and "formula" in page
