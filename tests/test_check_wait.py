"""Check with your wallet when the wallet is slow or never answers (29 Nov).

A Minibits row was held and Minibits never answers lookup_invoice. Each Check
held the run lock for the whole wallet wait, so every other click (Check or
"It didn't go out") was told "A run or another change is in progress", though
no run was going. Now:

  * the wallet wait runs WITHOUT the run lock; the lock is taken only to read
    the row before, and to re-read and write it after (no run may start and
    no row may change between the wallet's answer and the write);
  * a second Check, or a mark, of that row meanwhile is refused with "Still
    asking ..."; the GET page says so and has no form; the button shows it;
  * a refusal names a run only when a run is in flight;
  * NWC: a lookup the wallet got but didn't answer is asked once, not twice,
    and said in plain words; a resume of a row marked "It didn't go out" from
    such a wallet still holds it, and says the way out.
"""
from __future__ import annotations

import threading

import pytest

from kesa import held
from kesa.backends import nwc as nwc_mod
from kesa.csv_io import load_results
from kesa.models import Outcome, WalletStatus
from kesa.serve import (_APP_JS, RunManager, SendError, handle_check, handle_check_get,
                        handle_resolve)

from nwc_fakes import make_backend, world
from test_round1 import (H1, H2, _LATER, _PW, StatusOnly, _check_form,  # noqa: F401
                         held_run)

ROW_ID = "p-20261125-2100-abcd-1"
PAID = WalletStatus(outcome=Outcome.SUCCESS, tx_id="txA", fee_sats=0)


class SlowWallet(StatusOnly):
    """status() waits until the test lets it answer (the wallet wait)."""

    def __init__(self, ws, on_ask=None):
        super().__init__(ws)
        self.asked, self.answer = threading.Event(), threading.Event()
        self.on_ask = on_ask

    def status(self, h, amount_sats=None):
        self.calls.append((h, amount_sats))
        if self.on_ask:
            self.on_ask()
        self.asked.set()
        assert self.answer.wait(10), "the test never let the wallet answer"
        return self.ws


def _in_thread(fn):
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", fn()), daemon=True)
    t.start()
    return t, out


def _not_sent_form(rid):
    return {"run_id": [rid], "row": ["1"], "row_id": [ROW_ID], "address": ["a@blink.sv"],
            "amount": ["21"], "outcome": ["not-sent"], "confirm": ["checked"],
            "password": [_PW]}


def _status(rp):
    return load_results(rp)[ROW_ID].status


# --------------------------------------------------------------------------- #
# The wallet wait holds no lock; the row is guarded instead                   #
# --------------------------------------------------------------------------- #
def test_the_wallet_wait_holds_no_run_lock_and_refuses_a_second_check(held_run):
    cfg, kf, rp, rid = held_run
    mgr = RunManager(synchronous=True)
    be = SlowWallet(PAID)
    t, out = _in_thread(lambda: handle_check(_check_form(rid), cfg, kf, {}, mgr,
                                             backend_builder=lambda *a, **k: be,
                                             now=_LATER))
    assert be.asked.wait(10)
    try:
        # The run lock is free while the wallet is asked.
        with mgr.exclusive() as free:
            assert free
        # A second Check of the row: refused, no second wallet ask, no unlock,
        # and the page has no form to ask again.
        nob = lambda *a, **k: pytest.fail("no second check")  # noqa: E731
        _, page = handle_check(_check_form(rid), cfg, kf, {}, mgr, backend_builder=nob)
        assert "Still asking Blink about this payment" in page
        assert "try again in a minute" in page and 'action="/check"' not in page
        assert "A run" not in page
        # The page itself says so, and has no form to ask again.
        _, page = handle_check_get(cfg, rid, "1", {}, mgr)
        assert "Still asking Blink about this payment" in page
        assert 'action="/check"' not in page
        assert be.calls == [(H1, 21)]
    finally:
        be.answer.set()
        t.join(10)
    assert out["r"] == ("redirect", f"/report/{rid}")
    assert _status(rp) == "paid"
    # Once it ended, the row can be checked again.
    _, page = handle_check_get(cfg, rid, "1", {}, mgr)
    assert "Still asking" not in page


def test_a_mark_of_the_row_is_refused_while_its_check_waits(held_run):
    cfg, kf, rp, rid = held_run
    mgr = RunManager(synchronous=True)
    be = SlowWallet(PAID)
    t, out = _in_thread(lambda: handle_check(_check_form(rid), cfg, kf, {}, mgr,
                                             backend_builder=lambda *a, **k: be,
                                             now=_LATER))
    assert be.asked.wait(10)
    try:
        before = rp.read_bytes()
        _, page = handle_resolve(_not_sent_form(rid), cfg, kf, {}, mgr,
                                 password_check=lambda *a: True, now=_LATER)
        assert "Still asking Blink about this payment" in page
        assert rp.read_bytes() == before
    finally:
        be.answer.set()
        t.join(10)
    # The wallet said paid: that, never a "not sent" over it.
    assert out["r"][0] == "redirect" and _status(rp) == "paid"


def test_nwc_wording_names_your_wallet(held_run):
    cfg, kf, rp, rid = held_run
    mgr = RunManager(synchronous=True)
    prefs = {"wallet": "your wallet"}
    assert mgr.begin_check(rp, 1)
    try:
        _, page = handle_check(_check_form(rid), cfg, kf, prefs, mgr,
                               backend_builder=lambda *a, **k: pytest.fail("no"))
        assert "Still asking your wallet about this payment" in page
    finally:
        mgr.end_check(rp, 1)


def test_a_check_of_another_row_is_not_refused(held_run, tmp_path):
    cfg, kf, rp, rid = held_run
    mgr = RunManager(synchronous=True)
    assert mgr.begin_check(rp, 2)              # row 2 is being checked
    try:
        be = StatusOnly(PAID)
        r, _ = handle_check(_check_form(rid), cfg, kf, {}, mgr,
                            backend_builder=lambda *a, **k: be, now=_LATER)
        assert r == "redirect" and _status(rp) == "paid"
    finally:
        mgr.end_check(rp, 2)


# --------------------------------------------------------------------------- #
# Between the wallet's answer and the write                                   #
# --------------------------------------------------------------------------- #
def test_a_run_that_started_during_the_wait_blocks_the_write(held_run):
    cfg, kf, rp, rid = held_run
    mgr = RunManager(synchronous=True)
    before = rp.read_bytes()

    def run_starts():                       # as RunManager.start does
        assert mgr._lock.acquire(blocking=False)
        mgr.state = "running"

    be = StatusOnly(PAID)
    be_status = be.status
    be.status = lambda h, a=None: (run_starts(), be_status(h, a))[1]
    try:
        _, page = handle_check(_check_form(rid), cfg, kf, {}, mgr,
                               backend_builder=lambda *a, **k: be, now=_LATER)
    finally:
        mgr.state = "done"
        mgr._lock.release()
    assert "A run is in progress. Try again when it ends. Nothing changed." in page
    assert rp.read_bytes() == before and be.closed
    # The row is not left marked as being checked.
    assert not mgr.checking(rp, 1)


@pytest.mark.parametrize("change", ["sent again", "marked by hand"])
def test_a_row_changed_during_the_wait_is_not_written(held_run, change):
    cfg, kf, rp, rid = held_run
    mgr = RunManager(synchronous=True)

    def meanwhile():
        # Another process (the CLI, a resume's own wallet check) changes it.
        text = rp.read_text(encoding="utf-8")
        if change == "sent again":
            text = text.replace(H1, H2)
        else:
            text = text.replace(f"{ROW_ID},sending,", f"{ROW_ID},failed,")
        rp.write_text(text, encoding="utf-8", newline="")

    be = StatusOnly(PAID)
    be_status = be.status
    be.status = lambda h, a=None: (meanwhile(), be_status(h, a))[1]
    _, page = handle_check(_check_form(rid), cfg, kf, {}, mgr,
                           backend_builder=lambda *a, **k: be, now=_LATER)
    after = rp.read_bytes()
    assert ("Row 1 was sent again while Blink was asked. Nothing changed."
            if change == "sent again" else "Row 1 isn’t held (failed). Nothing changed.") in page
    assert _status(rp) == ("sending" if change == "sent again" else "failed")
    assert load_results(rp)[ROW_ID].tx_id == ""
    rp_bytes_again = rp.read_bytes()
    assert after == rp_bytes_again


def test_the_verdict_uses_the_row_as_it_is_after_the_wait(held_run):
    # The expiry read before the wait is not trusted: the row is re-read.
    cfg, kf, rp, rid = held_run
    mgr = RunManager(synchronous=True)
    failed = WalletStatus(outcome=Outcome.FAILURE)

    def later_expiry():
        text = rp.read_text(encoding="utf-8").replace("2026-11-25T21:10:00Z",
                                                      "2026-11-25T23:10:00Z")
        rp.write_text(text, encoding="utf-8", newline="")

    be = StatusOnly(failed)
    be_status = be.status
    be.status = lambda h, a=None: (later_expiry(), be_status(h, a))[1]
    _, page = handle_check(_check_form(rid), cfg, kf, {}, mgr,
                           backend_builder=lambda *a, **k: be, now=_LATER)
    assert "Check again after" in page and _status(rp) == "sending"


def test_every_way_out_ends_the_check(held_run):
    cfg, kf, rp, rid = held_run
    mgr = RunManager(synchronous=True)

    def wrong(*a, **k):
        raise SendError("Wrong password, or the key file could not be read.")

    _, page = handle_check(_check_form(rid), cfg, kf, {}, mgr, backend_builder=wrong)
    assert "Wrong password" in page and not mgr.checking(rp, 1)

    class Broken(StatusOnly):
        def status(self, h, amount_sats=None):
            raise RuntimeError("boom")

    be = Broken(PAID)
    _, page = handle_check(_check_form(rid), cfg, kf, {}, mgr,
                           backend_builder=lambda *a, **k: be)
    assert "Could not ask Blink" in page and be.closed and not mgr.checking(rp, 1)
    # Stale hash: refused before any wallet ask, and not left marked.
    _, page = handle_check(_check_form(rid, h=H2), cfg, kf, {}, mgr,
                           backend_builder=lambda *a, **k: pytest.fail("no"))
    assert "sent again" in page and not mgr.checking(rp, 1)


# --------------------------------------------------------------------------- #
# Refusals say what is really happening                                       #
# --------------------------------------------------------------------------- #
def test_refusals_name_a_run_only_when_one_is_in_flight(held_run):
    cfg, kf, rp, rid = held_run
    mgr = RunManager(synchronous=True)
    nob = lambda *a, **k: pytest.fail("no backend")  # noqa: E731
    with mgr.exclusive():                    # a short edit, no run
        _, check = handle_check(_check_form(rid), cfg, kf, {}, mgr, backend_builder=nob)
        _, mark = handle_resolve(_not_sent_form(rid), cfg, kf, {}, mgr,
                                 password_check=lambda *a: True)
    for page in (check, mark):
        assert "Another change is in progress. Try again in a moment." in page
        assert "A run" not in page
    with mgr.exclusive():
        mgr.state = "running"
        try:
            _, check = handle_check(_check_form(rid), cfg, kf, {}, mgr, backend_builder=nob)
            _, mark = handle_resolve(_not_sent_form(rid), cfg, kf, {}, mgr,
                                     password_check=lambda *a: True)
        finally:
            mgr.state = "idle"
    for page in (check, mark):
        assert "A run is in progress. Try again when it ends. Nothing changed." in page


def test_the_check_button_says_it_is_asking_and_submits_once(held_run):
    cfg, kf, rp, rid = held_run
    _, page = handle_check_get(cfg, rid, "1", {"wallet": "your wallet"},
                               RunManager(synchronous=True))
    assert 'data-busy="Asking your wallet…"' in page
    assert "function wireBusy()" in _APP_JS and "wireBusy();" in _APP_JS
    assert "if(sent){ e.preventDefault(); return; }" in _APP_JS


# --------------------------------------------------------------------------- #
# NWC: a wallet that doesn't answer lookups                                   #
# --------------------------------------------------------------------------- #
def _lookups(wallet):
    n = 0
    for ev in wallet.requests:
        _, req = wallet._decrypt(ev)
        n += (req or {}).get("method") == "lookup_invoice"
    return n


@pytest.fixture
def silent():
    clock, wallet, relay = world()
    be = make_backend(wallet, relay, clock)
    assert be.balance() is not None             # connected: info and methods known
    wallet.lookup_action = "silent"
    return clock, wallet, relay, be


def test_a_silent_lookup_is_asked_once_and_said_plainly(silent):
    clock, wallet, relay, be = silent
    start = clock.monotonic()
    ws = be.status("ab" * 32, 1000)
    assert ws.outcome is Outcome.UNKNOWN and not ws.not_found and not ws.knows_payment
    assert ws.detail == nwc_mod.NO_LOOKUP_ANSWER and ws.no_answer
    assert ws.detail == "Your wallet didn't answer the lookup."
    assert _lookups(wallet) == 1
    # One request's wait, not two.
    assert clock.monotonic() - start < 2 * be.request_timeout


def test_each_lookup_is_still_asked_once_and_an_answer_still_counts(silent):
    # No "stop asking" for the connection: a wallet that answers later is heard.
    clock, wallet, relay, be = silent
    be.status("ab" * 32, 1000)
    be.status("ab" * 32, 1000)
    wallet.lookup_action = "answer"
    ws = be.status("ab" * 32, 1000)
    assert ws.not_found and not ws.no_answer
    assert _lookups(wallet) == 3


def test_a_silent_lookup_during_a_run_holds_the_row_never_resends(silent):
    # The unclear payment's lookup goes unanswered: the row stays held.
    clock, wallet, relay, be = silent
    wallet.pay_action = "error:INTERNAL"
    p = wallet.invoice(21)
    res = be.pay_prepared(p, "a@wallet.test", 21)
    assert res.outcome is Outcome.UNKNOWN and "didn't answer the lookup" in res.error
    assert wallet.paid_count == 0 and sum(
        (wallet._decrypt(ev)[1] or {}).get("method") == "pay_invoice"
        for ev in wallet.requests) == 1


def test_get_balance_still_tries_twice_when_silent():
    # Only lookups give up after one silent try; other reads keep theirs.
    clock, wallet, relay = world()
    be = make_backend(wallet, relay, clock)
    assert be.balance() is not None
    wallet.balance_action = "silent"
    assert be.balance() is None
    asks = sum((wallet._decrypt(ev)[1] or {}).get("method") == "get_balance"
               for ev in wallet.requests)
    assert asks == 3                           # 1 earlier + 2 now


# --------------------------------------------------------------------------- #
# Resume of a row marked "It didn't go out", from a wallet that never answers #
# --------------------------------------------------------------------------- #
from test_nwc_audit_fixes import EXPIRED, LIVE, _Backend, _held  # noqa: E402
from kesa import backends  # noqa: E402
from kesa.models import NO_ANSWER_MARK  # noqa: E402
from kesa.runner import _confirm_not_sent  # noqa: E402
from kesa.serve import render_resolve_page  # noqa: E402

SILENT = WalletStatus(outcome=Outcome.UNKNOWN, detail=nwc_mod.NO_LOOKUP_ANSWER, no_answer=True)


@pytest.mark.parametrize("expires", [LIVE, EXPIRED])
def test_resume_holds_a_silent_wallets_row_and_names_the_way_out(expires):
    be = _Backend("nwc", "pub-1:client-1", SILENT)
    rec = _held(backends.wallet_ref(be), expires=expires)
    verdict, why = _confirm_not_sent(rec, 10, [], be)
    assert verdict == "hold"                     # silence is never proof
    assert NO_ANSWER_MARK in why and "some wallets never do" in why
    assert "Give up on it" in why and "pay this person in a new one" in why
    assert "Try again later" not in why


def test_resume_from_another_connection_that_is_silent_still_holds():
    be = _Backend("nwc", "pub-1:client-2", SILENT)
    rec = _held(backends.wallet_ref(_Backend("nwc", "pub-1:client-1", SILENT)))
    assert _confirm_not_sent(rec, 10, [], be)[0] == "hold"


def _row(error):
    return held.HeldRow(index=10, row_id="p-10", address="a@x.y", amount_sats=21, memo="",
                        status="unknown", error=error, payment_hash="ab" * 32)


def test_not_sent_page_warns_when_the_wallet_never_answered():
    page = render_resolve_page("e59a03ef89f8", _row(
        f"Outcome unknown after 'x' ({nwc_mod.NO_LOOKUP_ANSWER.rstrip('.')})."), "not-sent")
    assert "If it still doesn&rsquo;t, a resume can&rsquo;t confirm this and holds it again" in page
    assert 'href="/resolve/e59a03ef89f8/10?as=given-up">give up on it</a>' in page
    plain = render_resolve_page("e59a03ef89f8", _row("timed out"), "not-sent")
    assert "holds it again" not in plain
    assert "asks your wallet first" in plain
    sent = render_resolve_page("e59a03ef89f8", _row(nwc_mod.NO_LOOKUP_ANSWER), "sent")
    assert "holds it again" not in sent


# --------------------------------------------------------------------------- #
# Review and audit follow-ups                                                 #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("row,row_id,address,amount,words", [
    ("2", ROW_ID, "a@blink.sv", "21", "a payment in this run"),  # row 1, another number
    ("2", "p-20261125-2100-abcd-2", "b@blink.sv", "22", "a payment in this run"),
])
def test_no_mark_in_that_run_while_a_check_waits(held_run, row, row_id, address, amount, words):
    # mark_held_row finds a row by id, whatever the row number says: so while
    # any row of the run is being checked, no mark of that run goes through.
    cfg, kf, rp, rid = held_run
    mgr = RunManager(synchronous=True)
    be = SlowWallet(PAID)
    t, out = _in_thread(lambda: handle_check(_check_form(rid), cfg, kf, {}, mgr,
                                             backend_builder=lambda *a, **k: be,
                                             now=_LATER))
    assert be.asked.wait(10)
    try:
        before = rp.read_bytes()
        form = {**_not_sent_form(rid), "row": [row], "row_id": [row_id],
                "address": [address], "amount": [amount]}
        _, page = handle_resolve(form, cfg, kf, {}, mgr, password_check=lambda *a: True,
                                 now=_LATER)
        assert f"Still asking Blink about {words}" in page
        assert rp.read_bytes() == before
    finally:
        be.answer.set()
        t.join(10)
    assert out["r"][0] == "redirect" and _status(rp) == "paid"


def test_a_short_edit_at_answer_time_doesnt_lose_the_answer(held_run):
    cfg, kf, rp, rid = held_run
    mgr = RunManager(synchronous=True)
    held_lock, let_go = threading.Event(), threading.Event()

    def short_edit():
        with mgr.exclusive() as free:
            assert free
            held_lock.set()
            let_go.wait(5)

    be = StatusOnly(PAID)
    be_status = be.status

    def answer(h, a=None):
        t = threading.Thread(target=short_edit, daemon=True)
        t.start()
        assert held_lock.wait(5)
        threading.Timer(0.3, let_go.set).start()     # it ends in a moment
        return be_status(h, a)

    be.status = answer
    r, _ = handle_check(_check_form(rid), cfg, kf, {}, mgr,
                        backend_builder=lambda *a, **k: be, now=_LATER)
    assert r == "redirect" and _status(rp) == "paid"


def test_check_page_says_where_to_look_when_the_wallet_is_silent(held_run):
    cfg, kf, rp, rid = held_run
    before = rp.read_bytes()
    be = StatusOnly(SILENT)
    _, page = handle_check(_check_form(rid), cfg, kf, {"wallet": "your wallet"},
                           RunManager(synchronous=True),
                           backend_builder=lambda *a, **k: be, now=_LATER)
    assert ("Your wallet didn&#x27;t answer the lookup. Check this payment in your "
            "wallet&#x27;s history. Nothing changed.") in page
    assert rp.read_bytes() == before
