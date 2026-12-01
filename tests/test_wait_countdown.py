"""The wait between payments counts down on the live report.

The runner tells the report when the wait ends (``WaitText``); the page shows
the seconds left at render time, and its own script ticks them down from the
end time, finding the countdown afresh each time (the live update, or the
promo camera's swap, replaces the markup). No real-clock timing here: the
report's clock is replaced, and the runner's end time is checked against
bounds taken around the call.
"""
from __future__ import annotations

import re
import time
import types

import pytest
from test_provider_breaker import Provider, _payout

import kesa.report as report_mod
import kesa.runner as runner_mod
import kesa.serve as serve_mod
from kesa.csv_io import ResultRecord, write_results
from kesa.models import PayoutRow
from kesa.report import WaitText, render_report, work_html
from kesa.runner import run

T = 1_800_000_000.0


@pytest.fixture
def clock(monkeypatch):
    """The report's wall clock, fixed at T."""
    monkeypatch.setattr(report_mod, "time", types.SimpleNamespace(time=lambda: T))
    return T


def _recs(n=2):
    return [ResultRecord(row=PayoutRow(line_no=i + 2, address=f"r{i}@blink.sv",
                                       amount_sats=21, memo=""))
            for i in range(n)]


def _span(page: str) -> list:
    return re.findall(r'<span class="k-left" data-until="(\d+)">(\d+)</span>', page)


# --------------------------------------------------------------------------- #
# The runner                                                                  #
# --------------------------------------------------------------------------- #
def test_the_runner_says_when_the_wait_ends(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_mod, "_sleep", lambda s, _stop: None)
    told = []
    rows = _payout(tmp_path, ["a@x.com", "b@x.com"])
    before = time.time()
    run(rows, Provider(), tmp_path / "r.csv", fee_buffer=0, confirm=True, wait_seconds=40,
        working=lambda i, t: told.append((i, t)))
    after = time.time()
    waits = [(i, t) for i, t in told if str(t).startswith("Waiting")]
    assert waits == [(1, "Waiting 40 s…")]         # the same words as before
    text = waits[0][1]
    assert isinstance(text, WaitText)
    assert before + 40 <= text.until <= after + 40


def test_the_saved_live_report_counts_down_during_a_wait(tmp_path, monkeypatch):
    """`kesa pay` writes the live report file; it carries the countdown too."""
    pages = []
    out = tmp_path / "r.csv"

    def sleep(_s, _stop):
        pages.append(report_mod.report_path_for(out).read_text(encoding="utf-8"))
    monkeypatch.setattr(runner_mod, "_sleep", sleep)
    rows = _payout(tmp_path, ["a@x.com", "b@x.com"])
    run(rows, Provider(), out, fee_buffer=0, confirm=True, wait_seconds=40)
    assert len(pages) == 1
    spans = _span(pages[0])
    assert len(spans) == 2                          # the header and row 2
    assert {left for _, left in spans} <= {"39", "40"}
    final = report_mod.report_path_for(out).read_text(encoding="utf-8")
    assert 'class="k-left"' not in final and ">Waiting" not in final


# --------------------------------------------------------------------------- #
# The page                                                                    #
# --------------------------------------------------------------------------- #
def test_the_page_shows_the_seconds_left_and_the_end_time(clock):
    page = render_report(_recs(), input_name="x", live=True, running=True,
                         working=(1, WaitText("Waiting 40 s…", T + 33.2)))
    until = str(int((T + 33.2) * 1000))
    assert _span(page) == [(until, "34"), (until, "34")]
    # The header and the row read the same words, the number counting down.
    assert (f'Row 2: Waiting <span class="k-left" data-until="{until}">34</span> s…'
            in page)
    # One span inside the badge (a flex box): no gap around the number.
    assert (f'<span class="st sending"><span class="dot"></span><span>Waiting '
            f'<span class="k-left" data-until="{until}">34</span> s…</span></span>') in page


def test_without_the_script_the_text_still_reads_right(clock):
    page = render_report(_recs(), input_name="x", live=True, running=True,
                         working=(1, WaitText("Waiting 40 s…", T + 12)))
    text = re.sub(r"<[^>]+>", "", page)
    assert "Row 2: Waiting 12 s…" in text


def test_a_wait_that_has_ended_shows_zero_never_less(clock):
    page = render_report(_recs(), input_name="x", live=True, running=True,
                         working=(1, WaitText("Waiting 40 s…", T - 5)))
    assert [left for _, left in _span(page)] == ["0", "0"]


def test_no_countdown_once_the_run_is_not_running(clock):
    page = render_report(_recs(), input_name="x", live=True, running=False,
                         working=(1, WaitText("Waiting 40 s…", T + 30)))
    assert 'class="k-left"' not in page and "Waiting" not in page


def test_other_steps_are_plain_text(clock):
    page = render_report(_recs(), input_name="x", live=True, running=True,
                         working=(1, "Getting invoice 2 of 3…"))
    assert 'class="k-left"' not in page and "Row 2: Getting invoice 2 of 3…" in page


@pytest.mark.parametrize("text,until", [
    ("Waiting <b>40</b> s…", T + 9),
    ("Waiting…", T + 9),
    ("Waiting 40 s…", float("nan")),
    ("Waiting 40 s…", float("inf")),
])
def test_odd_wait_texts_are_escaped_and_never_break(clock, text, until):
    html = work_html(WaitText(text, until))
    assert "<b>" not in html
    if until != until or until == float("inf") or "40" not in text:
        assert "k-left" not in html


def test_the_script_finds_the_countdown_afresh_on_every_tick(clock):
    """It must not hold on to an element a swap replaces, and must run
    whether or not the page polls (the promo camera strips data-poll)."""
    page = render_report(_recs(), input_name="x", live=True, running=True,
                         working=(1, WaitText("Waiting 40 s…", T + 30)))
    script = page[page.index("<script>"):]
    count = script[script.index("var count=function"):script.index("if(b.hasAttribute('data-poll'))")]
    assert "querySelectorAll('.k-left[data-until]')" in count
    assert "timer=setTimeout(counting,count())" in count
    assert "MutationObserver(counting)" in count
    assert "addEventListener('visibilitychange',counting)" in count


# --------------------------------------------------------------------------- #
# The app                                                                     #
# --------------------------------------------------------------------------- #
def test_the_app_keeps_the_end_time_through_the_run_manager(tmp_path, clock):
    mgr = serve_mod.RunManager(synchronous=True)
    mgr._tell(1, WaitText("Waiting 40 s…", T + 20))
    rp = tmp_path / "r.csv"
    write_results(rp, _recs())
    page = serve_mod.render_report_page(rp, run_active=True, working=mgr.working)
    assert [left for _, left in _span(page)] == ["20", "20"]
