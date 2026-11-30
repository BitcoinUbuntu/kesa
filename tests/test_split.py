"""Tests for `kesa split`: the roster -> payout CSV builder.

Every split is pure computation. We prove exact-sum for even and weighted
splits (remainder included), memo templating, each validation rejection, and
that the output is a payout CSV `kesa pay` reads back without complaint.
"""

from __future__ import annotations

import re

import pytest

from kesa import cli
from kesa.csv_io import read_payouts
from kesa.split import (SplitError, build_payout, even_split,
                        find_duplicate_addresses, read_roster, weighted_split)


def _write(tmp_path, text, name="roster.csv"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


# -- even_split: exact sum + deterministic remainder ----------------------
def test_even_split_divides_evenly():
    assert even_split(100, 4) == [25, 25, 25, 25]


def test_even_split_remainder_to_first_k():
    parts = even_split(103, 4)
    assert parts == [26, 26, 26, 25]  # first 3 get the +1
    assert sum(parts) == 103


@pytest.mark.parametrize("pot,n", [(7, 3), (100, 7), (1_000_001, 9), (5, 5), (6, 5)])
def test_even_split_always_sums_to_pot(pot, n):
    parts = even_split(pot, n)
    assert sum(parts) == pot
    assert len(parts) == n
    assert all(p >= 1 for p in parts)
    # parts differ by at most one sat
    assert max(parts) - min(parts) <= 1


# -- weighted_split: exact sum + largest-remainder --------------------------
def test_weighted_split_basic_proportions():
    parts = weighted_split(100, [1, 1, 2])
    assert sum(parts) == 100
    assert parts == [25, 25, 50]


def test_weighted_split_remainder_largest_fraction_first():
    # ideals: 33.33, 33.33, 33.33 -> floors 33,33,33, 1 leftover sat.
    # tie on fractional part -> goes to the earliest index.
    parts = weighted_split(100, [1, 1, 1])
    assert sum(parts) == 100
    assert parts == [34, 33, 33]


@pytest.mark.parametrize("pot,weights", [
    (100, [1, 2, 3]),
    (7, [1, 1, 1]),
    (1_000_000, [5, 3, 1, 1]),
    (99, [0.5, 0.25, 0.25]),
    (1234, [10, 10, 10, 1]),
])
def test_weighted_split_always_sums_to_pot(pot, weights):
    parts = weighted_split(pot, weights)
    assert sum(parts) == pot
    assert len(parts) == len(weights)


def test_weighted_split_exact_at_huge_magnitude():
    # Beyond ~10^17 a float64 ideal share rounds and a naive split can sum to
    # pot+1. Exact rational arithmetic must still land on the pot precisely.
    pot = 10 ** 17 + 1
    weights = [1, 1, 1, 7, 13]
    parts = weighted_split(pot, weights)
    assert sum(parts) == pot
    assert len(parts) == len(weights)
    assert all(p >= 0 for p in parts)


def test_weighted_split_decimal_weights_are_exact():
    # 0.1 is not representable in float; Fraction("0.1") is exactly 1/10.
    pot = 1_000_000
    parts = weighted_split(pot, [0.1, 0.2, 0.7])
    assert sum(parts) == pot
    assert parts == [100_000, 200_000, 700_000]


def test_weighted_split_fuzz_sums_to_pot():
    import random
    rng = random.Random(20261125)
    for _ in range(2000):
        n = rng.randint(1, 25)
        weights = [rng.randint(1, 10_000) for _ in range(n)]
        pot = rng.randint(n, 10 ** 18)
        parts = weighted_split(pot, weights)
        assert sum(parts) == pot, (pot, weights, parts)
        assert len(parts) == n
        assert all(p >= 0 for p in parts)


# -- roster reading ---------------------------------------------------------
def test_read_roster_minimal(tmp_path):
    p = _write(tmp_path, "address\na@blink.sv\nb@blink.sv\n")
    rows = read_roster(p)
    assert [r.address for r in rows] == ["a@blink.sv", "b@blink.sv"]


def test_read_roster_aliases_and_optionals(tmp_path):
    p = _write(tmp_path,
               "Lightning Address,Name,Amount,Shares,id\n"
               "a@blink.sv,Alice,100,2,r1\n")
    rows = read_roster(p)
    assert rows[0].address == "a@blink.sv"
    assert rows[0].name == "Alice"
    assert rows[0].amount_sats == 100
    assert rows[0].weight == 2
    assert rows[0].row_id == "r1"


def test_read_roster_skips_blank_lines(tmp_path):
    p = _write(tmp_path, "address,amount_sats\na@blink.sv,21\n\n,\n")
    assert len(read_roster(p)) == 1


# -- payroll mode -----------------------------------------------------------
def test_payroll_passthrough(tmp_path):
    p = _write(tmp_path, "address,amount_sats\na@blink.sv,21\nb@blink.sv,50\n")
    lines = build_payout(read_roster(p))
    assert [(l.address, l.amount_sats) for l in lines] == [
        ("a@blink.sv", 21), ("b@blink.sv", 50)]


def test_payroll_missing_amount_rejected(tmp_path):
    p = _write(tmp_path, "address,amount_sats\na@blink.sv,21\nb@blink.sv,\n")
    with pytest.raises(SplitError, match="Payroll mode needs an amount"):
        build_payout(read_roster(p))


# -- memo templating --------------------------------------------------------
def test_memo_template_name_and_date(tmp_path):
    p = _write(tmp_path, "address,name,amount_sats\na@blink.sv,Alice,21\n")
    lines = build_payout(read_roster(p), memo_template="Payroll {date} - {name}",
                         date="2026-11-24")
    assert lines[0].memo == "Payroll 2026-11-24 - Alice"


def test_memo_template_uses_en_dash_not_em_dash(tmp_path):
    p = _write(tmp_path, "address,name,amount_sats\na@blink.sv,Alice,21\n")
    en_dash, em_dash = chr(0x2013), chr(0x2014)
    lines = build_payout(read_roster(p),
                         memo_template="Pay {name} " + en_dash + " {date}",
                         date="2026-11-24")
    assert en_dash in lines[0].memo      # en dash present
    assert em_dash not in lines[0].memo  # em dash absent


def test_memo_falls_back_to_roster_column(tmp_path):
    p = _write(tmp_path, "address,memo,amount_sats\na@blink.sv,thanks,21\n")
    lines = build_payout(read_roster(p))
    assert lines[0].memo == "thanks"


def test_memo_template_default_date_is_local_today(tmp_path):
    # {date} is the local date (as the app shows it), not UTC: between local
    # midnight and the UTC one the two differ.
    from datetime import datetime
    p = _write(tmp_path, "address,amount_sats\na@blink.sv,21\n")
    lines = build_payout(read_roster(p), memo_template="{date}")
    assert lines[0].memo == datetime.now().astimezone().date().isoformat()


# -- even split via build_payout -------------------------------------------
def test_build_even_split_exact_sum(tmp_path):
    p = _write(tmp_path, "address\na@blink.sv\nb@blink.sv\nc@blink.sv\n")
    lines = build_payout(read_roster(p), pot=100)
    assert sum(l.amount_sats for l in lines) == 100
    assert [l.amount_sats for l in lines] == [34, 33, 33]


def test_build_weighted_split_exact_sum(tmp_path):
    p = _write(tmp_path, "address,weight\na@blink.sv,1\nb@blink.sv,1\nc@blink.sv,2\n")
    lines = build_payout(read_roster(p), pot=100)
    assert [l.amount_sats for l in lines] == [25, 25, 50]
    assert sum(l.amount_sats for l in lines) == 100


# -- validation rejections --------------------------------------------------
def test_missing_file_rejected(tmp_path):
    with pytest.raises(SplitError, match="not found"):
        read_roster(tmp_path / "nope.csv")


def test_no_address_column_rejected(tmp_path):
    p = _write(tmp_path, "foo,bar\n1,2\n")
    with pytest.raises(SplitError, match="address column"):
        read_roster(p)


def test_empty_roster_rejected(tmp_path):
    p = _write(tmp_path, "address,amount_sats\n")
    with pytest.raises(SplitError, match="no data rows"):
        read_roster(p)


def test_blank_address_rejected(tmp_path):
    p = _write(tmp_path, "address,amount_sats\n,21\n")
    with pytest.raises(SplitError, match="missing address"):
        read_roster(p)


def test_non_integer_amount_rejected(tmp_path):
    p = _write(tmp_path, "address,amount_sats\na@blink.sv,12.5\n")
    with pytest.raises(SplitError, match="isn.t a whole number of sats"):
        read_roster(p)


def test_non_positive_amount_rejected(tmp_path):
    p = _write(tmp_path, "address,amount_sats\na@blink.sv,0\n")
    with pytest.raises(SplitError, match="must be positive"):
        read_roster(p)


def test_bad_weight_rejected(tmp_path):
    p = _write(tmp_path, "address,weight\na@blink.sv,heavy\n")
    with pytest.raises(SplitError, match="isn.t a number"):
        read_roster(p)


def test_non_positive_weight_rejected(tmp_path):
    p = _write(tmp_path, "address,weight\na@blink.sv,-1\n")
    with pytest.raises(SplitError, match="weight must be positive"):
        read_roster(p)


def test_duplicate_id_rejected(tmp_path):
    p = _write(tmp_path, "address,amount_sats,id\na@blink.sv,1,dup\nb@blink.sv,2,dup\n")
    with pytest.raises(SplitError, match="Duplicate id"):
        read_roster(p)


def test_pot_smaller_than_count_rejected(tmp_path):
    p = _write(tmp_path, "address\na@blink.sv\nb@blink.sv\nc@blink.sv\n")
    with pytest.raises(SplitError, match="smaller than the recipient count"):
        build_payout(read_roster(p), pot=2)


def test_non_positive_pot_rejected(tmp_path):
    p = _write(tmp_path, "address\na@blink.sv\n")
    with pytest.raises(SplitError, match="--pot must be positive"):
        build_payout(read_roster(p), pot=0)


def test_partial_weights_rejected(tmp_path):
    p = _write(tmp_path, "address,weight\na@blink.sv,1\nb@blink.sv,\n")
    with pytest.raises(SplitError, match="some do not"):
        build_payout(read_roster(p), pot=100)


def test_weighted_tiny_weight_starved_rejected(tmp_path):
    # pot 2, weights 1000:1 -> second recipient floors to 0 and gets no
    # remainder sat, so the split would emit a 0. Must be rejected.
    p = _write(tmp_path, "address,weight\na@blink.sv,1000\nb@blink.sv,1\n")
    with pytest.raises(SplitError, match="too small for this weight"):
        build_payout(read_roster(p), pot=2)


# -- end to end: split output is accepted by `kesa pay` ---------------------
def test_split_even_output_read_by_pay(tmp_path):
    roster = _write(tmp_path, "address,name\na@blink.sv,Alice\nb@blink.sv,Bob\n")
    out = tmp_path / "out.payout.csv"
    rc = cli.main(["split", str(roster), "--pot", "101", "--out", str(out),
                   "--memo", "Grant {date} - {name}", "--date", "2026-11-24"])
    assert rc == 0
    payout_rows = read_payouts(out)      # `kesa pay`'s own reader accepts it
    assert len(payout_rows) == 2
    assert sum(r.amount_sats for r in payout_rows) == 101
    assert payout_rows[0].amount_sats == 51 and payout_rows[1].amount_sats == 50
    assert payout_rows[0].memo == "Grant 2026-11-24 - Alice"


def test_split_payroll_output_read_by_pay(tmp_path):
    roster = _write(tmp_path, "address,amount_sats,id\na@blink.sv,21,r1\nb@blink.sv,50,r2\n")
    out = tmp_path / "out.payout.csv"
    rc = cli.main(["split", str(roster), "--out", str(out)])
    assert rc == 0
    payout_rows = read_payouts(out)
    # The roster's own ids survive under the payout id stamped on every row.
    pid = payout_rows[0].row_id[:20]
    assert re.fullmatch(r"p-\d{8}-\d{4}-[a-z0-9]{4}", pid)
    assert [(r.address, r.amount_sats, r.row_id) for r in payout_rows] == [
        ("a@blink.sv", 21, f"{pid}-r1"), ("b@blink.sv", 50, f"{pid}-r2")]


def test_split_dry_run_accepted_by_pay(tmp_path, capsys, monkeypatch):
    """The produced CSV passes `kesa pay` as a DRY RUN (no network, --no-resolve)."""
    monkeypatch.chdir(tmp_path)
    roster = _write(tmp_path, "address\na@blink.sv\nb@blink.sv\n")
    out = tmp_path / "out.payout.csv"
    cli.main(["split", str(roster), "--pot", "100", "--out", str(out)])
    capsys.readouterr()  # clear
    rc = cli.main(["pay", str(out), "--no-resolve"])
    dry = capsys.readouterr().out
    assert rc == 0
    assert "DRY RUN" in dry


# -- duplicate-address warning (warn, do not reject) ------------------------
def test_find_duplicate_addresses_case_insensitive():
    from kesa.split import PayoutLine
    lines = [
        PayoutLine("a@blink.sv", 10),
        PayoutLine("b@blink.sv", 20),
        PayoutLine("A@Blink.sv", 5),   # same person as line 1, different case
    ]
    dups = find_duplicate_addresses(lines)
    assert len(dups) == 1
    assert dups[0].address == "a@blink.sv"  # first-seen spelling
    assert dups[0].count == 2
    assert dups[0].total_sats == 15


def test_no_duplicates_returns_empty():
    from kesa.split import PayoutLine
    lines = [PayoutLine("a@blink.sv", 10), PayoutLine("b@blink.sv", 20)]
    assert find_duplicate_addresses(lines) == []


def test_duplicate_warning_payroll_mode_still_writes(tmp_path, capsys):
    roster = _write(tmp_path,
                    "address,amount_sats\na@blink.sv,21\nb@blink.sv,50\na@blink.sv,9\n")
    out = tmp_path / "out.payout.csv"
    rc = cli.main(["split", str(roster), "--out", str(out)])
    err = capsys.readouterr().err
    assert rc == 0                       # warning, not an error
    assert "WARNING" in err
    assert "a@blink.sv" in err
    assert "30 sats" in err              # 21 + 9 combined
    # output written, BOTH duplicate rows intact
    payout_rows = read_payouts(out)
    assert [(r.address, r.amount_sats) for r in payout_rows] == [
        ("a@blink.sv", 21), ("b@blink.sv", 50), ("a@blink.sv", 9)]


def test_duplicate_warning_split_mode(tmp_path, capsys):
    roster = _write(tmp_path, "address\na@blink.sv\nb@blink.sv\na@blink.sv\n")
    out = tmp_path / "out.payout.csv"
    rc = cli.main(["split", str(roster), "--pot", "99", "--out", str(out)])
    err = capsys.readouterr().err
    assert rc == 0
    assert "WARNING" in err and "a@blink.sv" in err
    assert len(read_payouts(out)) == 3   # both duplicate rows kept


def test_distinct_ids_dedup_behaviour_unchanged(tmp_path):
    # Distinct ids on distinct addresses stay fine; duplicate ids still hard-fail.
    ok = _write(tmp_path, "address,amount_sats,id\na@blink.sv,1,r1\nb@blink.sv,2,r2\n")
    assert len(read_roster(ok)) == 2
    bad = _write(tmp_path, "address,amount_sats,id\na@blink.sv,1,dup\nb@blink.sv,2,dup\n",
                 name="bad.csv")
    with pytest.raises(SplitError, match="Duplicate id"):
        read_roster(bad)


# -- default out path + no partial file on rejection ------------------------
def test_default_out_path(tmp_path):
    roster = _write(tmp_path, "address,amount_sats\na@blink.sv,21\n", name="r.csv")
    rc = cli.main(["split", str(roster)])
    assert rc == 0
    (out,) = tmp_path.glob("r.p-*.csv")              # named by its payout id
    assert re.fullmatch(r"r\.p-\d{8}-\d{4}-[a-z0-9]{4}\.csv", out.name)


def test_no_output_written_on_validation_error(tmp_path):
    roster = _write(tmp_path, "address,amount_sats\na@blink.sv,0\n", name="r.csv")
    rc = cli.main(["split", str(roster)])
    assert rc == 2
    assert [p.name for p in tmp_path.iterdir()] == ["r.csv"]


# --------------------------------------------------------------------------- #
# Stamping a payout id never stacks onto an earlier one.                      #
# --------------------------------------------------------------------------- #
def test_stamp_replaces_an_earlier_payout_id_and_keeps_own_refs():
    from kesa.split import PayoutLine, stamp_payout_id
    lines = [
        PayoutLine(address="a@blink.sv", amount_sats=21, memo="",
                   row_id="p-20261125-1832-gb23-1"),               # Kesa-built, reloaded
        PayoutLine(address="b@blink.sv", amount_sats=21, memo="",
                   row_id="p-20261125-1918-bevb-p-20261125-1832-gb23-2"),  # already stacked
        PayoutLine(address="c@blink.sv", amount_sats=21, memo="", row_id="EMP-042"),
        PayoutLine(address="d@blink.sv", amount_sats=21, memo="", row_id=""),
    ]
    ids = [l.row_id for l in stamp_payout_id(lines, "p-20261126-0900-zz99")]
    assert ids == ["p-20261126-0900-zz99-1", "p-20261126-0900-zz99-2",
                   "p-20261126-0900-zz99-EMP-042", "p-20261126-0900-zz99-4"]


def test_rebuilding_a_kesa_payout_through_the_builder_gets_one_clean_id():
    import kesa.serve as serve_mod
    original = ("address,amount_sats,memo,id\r\n"
                "payee1@blink.sv,21,,p-20261125-1832-gb23-1\r\n"
                "payee2@blink.sv,21,,p-20261125-1832-gb23-2\r\n")
    roster = "name,address,amount_sats,memo,id\n" + "".join(
        f",{a},{amt},,{rid}\n" for a, amt, _, rid in
        (r.split(",") for r in original.strip().split("\r\n")[1:]))
    lines, _ = serve_mod.build_payout_from_form(
        {"roster": [roster], "mode": ["payroll"]}, {}, payout_id="p-20261126-0900-zz99")
    assert [l.row_id for l in lines] == ["p-20261126-0900-zz99-1", "p-20261126-0900-zz99-2"]
