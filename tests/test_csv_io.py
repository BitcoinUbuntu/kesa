from __future__ import annotations

import pytest

from kesa.csv_io import (CsvError, ResultRecord, collect_tx_ids, load_results,
                            read_payouts, write_results)
from kesa.models import PayoutRow


def _write(tmp_path, text):
    p = tmp_path / "in.csv"
    p.write_text(text, encoding="utf-8")
    return p


def test_reads_basic_columns(tmp_path):
    p = _write(tmp_path, "address,amount_sats,memo,id\nx@blink.sv,21,hi,r1\n")
    rows = read_payouts(p)
    assert len(rows) == 1
    assert rows[0].address == "x@blink.sv"
    assert rows[0].amount_sats == 21
    assert rows[0].memo == "hi"
    assert rows[0].row_id == "r1"
    assert rows[0].key() == "r1"


def test_flexible_headers_and_aliases(tmp_path):
    p = _write(tmp_path, "Lightning Address,Amount,Reference\nx@blink.sv,1000,note\n")
    rows = read_payouts(p)
    assert rows[0].address == "x@blink.sv"
    assert rows[0].amount_sats == 1000
    assert rows[0].memo == "note"


def test_amount_with_thousands_separator(tmp_path):
    p = _write(tmp_path, "address,amount_sats\nx@blink.sv,\"1,234\"\n")
    rows = read_payouts(p)
    assert rows[0].amount_sats == 1234


def test_blank_lines_skipped(tmp_path):
    p = _write(tmp_path, "address,amount_sats\nx@blink.sv,21\n\n,\n")
    rows = read_payouts(p)
    assert len(rows) == 1


def test_missing_address_column_errors(tmp_path):
    p = _write(tmp_path, "foo,bar\n1,2\n")
    with pytest.raises(CsvError):
        read_payouts(p)


def test_non_integer_amount_errors(tmp_path):
    p = _write(tmp_path, "address,amount_sats\nx@blink.sv,abc\n")
    with pytest.raises(CsvError):
        read_payouts(p)


def test_negative_amount_errors(tmp_path):
    p = _write(tmp_path, "address,amount_sats\nx@blink.sv,-5\n")
    with pytest.raises(CsvError):
        read_payouts(p)


def test_duplicate_id_errors(tmp_path):
    p = _write(tmp_path, "address,amount_sats,id\nx@blink.sv,21,dup\ny@blink.sv,22,dup\n")
    with pytest.raises(CsvError):
        read_payouts(p)


def test_line_number_key_fallback(tmp_path):
    p = _write(tmp_path, "address,amount_sats\nx@blink.sv,21\ny@blink.sv,22\n")
    rows = read_payouts(p)
    assert rows[0].key() == "#1"
    assert rows[1].key() == "#2"


def test_write_then_load_roundtrip(tmp_path):
    out = tmp_path / "res.csv"
    recs = [
        ResultRecord(row=PayoutRow("a@blink.sv", 21, "m", "r1", 1),
                     status="paid", tx_id="tx1", fee_sats="0",
                     settled_at="2026-11-24T00:00:00Z", error=""),
        ResultRecord(row=PayoutRow("b@blink.sv", 50, "m2", "r2", 2),
                     status="failed", error="no route"),
    ]
    write_results(out, recs)
    loaded = load_results(out)
    assert loaded["r1"].status == "paid"
    assert loaded["r1"].tx_id == "tx1"
    assert loaded["r2"].status == "failed"
    assert loaded["r2"].error == "no route"
    assert collect_tx_ids(recs) == {"tx1"}


def test_load_missing_file_returns_empty(tmp_path):
    assert load_results(tmp_path / "nope.csv") == {}


def test_write_is_atomic_no_tmp_left(tmp_path):
    out = tmp_path / "res.csv"
    write_results(out, [ResultRecord(row=PayoutRow("a@blink.sv", 1, "", "r1", 1), status="paid")])
    leftovers = [f for f in tmp_path.iterdir() if f.name != "res.csv"]
    assert leftovers == []
