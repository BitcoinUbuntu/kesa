"""The NWC backend against a fake relay and a fake wallet service (offline).

The rules under test: SUCCESS only with a preimage that hashes to the
recorded payment hash; FAILURE only when the request never left or the wallet
refused before trying (or said PAYMENT_FAILED and its lookup agrees); every
other answer UNKNOWN; ONE pay_invoice publish per row, whatever happens.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os

import pytest

from kesa.backends import nostr
from kesa.backends.nwc import NO_LOOKUP_WARNING, REFUSED_BEFORE_SEND, NwcBackend
from kesa.config import Config
from kesa.csv_io import load_results
from kesa.models import Outcome, PayoutRow, PreparedPayment
from kesa.runner import PreflightError, run

from nwc_fakes import ALL_METHODS, RELAY_URL, make_backend, world


@pytest.fixture
def w():
    clock, wallet, relay = world()
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 1_000_000          # connects: info, get_info, balance
    return clock, wallet, relay, be


def _pay(be, wallet, amount=1000, known=frozenset()):
    p = wallet.invoice(amount)
    return p, be.pay_prepared(p, "bob@example.com", amount, known_tx_ids=known)


# --------------------------------------------------------------------------- #
# Success, and the request itself                                             #
# --------------------------------------------------------------------------- #
def test_success_needs_the_preimage_and_records_the_hash(w):
    clock, wallet, relay, be = w
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS
    assert res.tx_id == p.payment_hash
    assert res.fee_sats == 2                       # 1,500 msat, rounded up
    assert not res.reconciled
    assert relay.publishes_of("pay_invoice") == 1
    assert wallet.paid_count == 1


def test_the_request_is_signed_sealed_and_expires(w):
    clock, wallet, relay, be = w
    _pay(be, wallet)
    ev = [e for e in relay.published if e["kind"] == 23194][-1]
    assert nostr.verify_event(ev)
    assert ev["pubkey"] == wallet.client_pubkey
    assert nostr.tag_values(ev, "p") == [wallet.pubkey]
    assert nostr.tag_values(ev, "encryption") == ["nip44_v2"]
    assert int(nostr.tag_values(ev, "expiration")[0]) == ev["created_at"] + 60
    ck = nostr.nip44_conversation_key(wallet.secret, bytes.fromhex(ev["pubkey"]))
    req = json.loads(nostr.nip44_decrypt(ev["content"], ck))
    assert req["method"] == "pay_invoice" and set(req["params"]) == {"invoice"}
    assert wallet.client_secret.hex() not in json.dumps(ev)


def test_no_payment_hash_is_never_sent(w):
    clock, wallet, relay, be = w
    p = wallet.invoice(1000)
    res = be.pay_prepared(PreparedPayment(bolt11=p.bolt11, payment_hash=""), "b@x.y", 1000)
    assert res.outcome is Outcome.FAILURE
    assert relay.publishes_of("pay_invoice") == 0


def test_a_hash_already_recorded_on_another_row_is_held(w):
    clock, wallet, relay, be = w
    p = wallet.invoice(1000)
    res = be.pay_prepared(p, "b@x.y", 1000, known_tx_ids=frozenset({p.payment_hash}))
    assert res.outcome is Outcome.UNKNOWN


# --------------------------------------------------------------------------- #
# Wrong or missing proof                                                      #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("action", ["wrong_preimage", "no_preimage"])
def test_no_valid_proof_is_unknown(w, action):
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = action, None
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN
    assert "Check the wallet" in res.error
    assert relay.publishes_of("pay_invoice") == 1


def test_wrong_preimage_but_the_lookup_proves_it_settled(w):
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = "wrong_preimage", "settled"
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS and res.reconciled
    assert res.tx_id == p.payment_hash


def test_a_settled_lookup_without_proof_is_not_paid(w):
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = "silent", "settled"
    p = wallet.invoice(1000)
    wallet_pay = be.pay_prepared  # the lookup answers with a wrong preimage
    res = None
    wallet.invoices[p.bolt11]  # registered
    # Make lookup_invoice show a preimage that doesn't hash to the payment hash.
    orig = wallet._record

    def record(invoice, state):
        orig(invoice, state)
        h = wallet.invoices[invoice][0]
        wallet.payments[h]["lookup_preimage"] = os.urandom(32).hex()
    wallet._record = record
    res = wallet_pay(p, "b@x.y", 1000)
    assert res.outcome is Outcome.UNKNOWN


# --------------------------------------------------------------------------- #
# Error codes                                                                 #
# --------------------------------------------------------------------------- #
RACE_CODES = {"QUOTA_EXCEEDED", "INSUFFICIENT_BALANCE", "RATE_LIMITED"}


@pytest.mark.parametrize("code", sorted(REFUSED_BEFORE_SEND))
def test_refusals_before_sending_are_failures_once_the_wallet_has_no_record(w, code):
    clock, wallet, relay, be = w
    # Evidence that this wallet's lookup sees payments it made: a row it paid.
    paid_p, paid = _pay(be, wallet)
    from kesa import backends
    from kesa.csv_io import ResultRecord
    be.set_evidence([ResultRecord(row=PayoutRow(address="x@y.z", amount_sats=1000),
                                  status="paid", tx_id=paid.tx_id,
                                  payment_hash=paid_p.payment_hash,
                                  wallet=backends.wallet_ref(be))], [])
    relay.published.clear()
    wallet.pay_action = f"error:{code}"
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE
    assert REFUSED_BEFORE_SEND[code] in res.error
    assert relay.publishes_of("pay_invoice") == 1
    # Asked about it (not final on its own); for a refusal a repeated copy
    # could draw, once more to check its lookup sees payments it made.
    assert relay.publishes_of("lookup_invoice") == (2 if code in RACE_CODES else 1)
    # After a refusal that the rest would get too, nothing more is sent this run.
    p2, res2 = _pay(be, wallet)
    if code == "RATE_LIMITED":
        assert relay.publishes_of("pay_invoice") == 2
    else:
        assert res2.outcome is Outcome.FAILURE and res2.error.startswith("Not sent")
        assert relay.publishes_of("pay_invoice") == 1


@pytest.mark.parametrize("code", ["INTERNAL", "OTHER", "NOT_FOUND", "SOMETHING_NEW", "PAYMENT_FAILED"])
def test_unclear_codes_are_unknown_when_the_wallet_has_no_record(w, code):
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = f"error:{code}", None
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN
    assert relay.publishes_of("lookup_invoice") >= 1
    assert relay.publishes_of("pay_invoice") == 1


def test_payment_failed_confirmed_by_lookup_is_held_until_the_invoice_expires(w):
    # A wallet may say "failed" while the payment is still in flight: final
    # only once the invoice has expired (the rule for every wallet).
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = "error:PAYMENT_FAILED", "failed"
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN
    assert "refused here" in res.error and "retried after" in res.error


def test_payment_failed_confirmed_by_lookup_after_expiry_is_still_held(w):
    # Audit 29 Nov L1: the payee sets the expiry, so an expired invoice alone
    # doesn't make "failed" final; a day after the send does.
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = "error:PAYMENT_FAILED", "failed"
    p = wallet.invoice(1000)
    p.expires_at = int(clock.t) - 600                  # already expired
    res = be.pay_prepared(p, "bob@example.com", 1000)
    assert res.outcome is Outcome.UNKNOWN and "refused here" in res.error


def test_payment_failed_but_pending_is_unknown_after_several_looks(w):
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = "error:PAYMENT_FAILED", "pending"
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN
    assert "pending" in res.error.lower()
    assert relay.publishes_of("lookup_invoice") == be.lookup_tries
    assert relay.publishes_of("pay_invoice") == 1


@pytest.mark.parametrize("code", ["PAYMENT_FAILED", "INTERNAL"])
def test_an_error_but_the_wallet_shows_it_settled_is_paid(w, code):
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = f"error:{code}", "settled"
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS and res.reconciled


def test_internal_then_failed_lookup_is_still_unknown(w):
    # Only PAYMENT_FAILED + a failed lookup is final; INTERNAL never is.
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = "error:INTERNAL", "failed"
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN


def test_payment_failed_on_a_wallet_without_lookup_is_unknown():
    clock, wallet, relay = world(methods=("pay_invoice", "get_balance", "get_info"))
    be = make_backend(wallet, relay, clock)
    assert be.balance() is not None and be.warnings == [NO_LOOKUP_WARNING]
    wallet.pay_action = "error:PAYMENT_FAILED"
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN
    assert "can't look payments up" in res.error


# --------------------------------------------------------------------------- #
# Timeouts, drops, the relay                                                  #
# --------------------------------------------------------------------------- #
def test_no_reply_in_time_is_unknown(w):
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = "silent", None
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN
    assert relay.publishes_of("pay_invoice") == 1


def test_no_reply_but_the_wallet_shows_it_settled(w):
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = "silent", "settled"
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS and res.reconciled


def test_a_reply_after_the_deadline_is_too_late(w):
    clock, wallet, relay, be = w
    wallet.reply_delay = be.pay_timeout + 30
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN
    assert relay.publishes_of("pay_invoice") == 1


def test_relay_drop_mid_send_listens_again_and_never_republishes(w):
    clock, wallet, relay, be = w
    relay.drop_after_publish_once = True
    relay.deliver_late = 5.0                       # the reply comes after the reconnect
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS and not res.reconciled
    assert relay.publishes_of("pay_invoice") == 1
    assert wallet.paid_count == 1


def test_relay_drop_and_no_way_back_is_unknown(w):
    clock, wallet, relay, be = w
    relay.drop_after_publish_once = True
    wallet.pay_action, wallet.record_as = "silent", None
    real_open = relay.factory

    def factory(url):
        relay.down = True                          # every reconnect fails
        return real_open(url)
    be._relay_factory = factory
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN
    assert relay.publishes_of("pay_invoice") == 1


def test_a_failed_publish_write_is_never_a_failure(w):
    clock, wallet, relay, be = w
    relay.fail_publish_write = True                # it went out; the client can't tell
    p, res = _pay(be, wallet)
    relay.fail_publish_write = False
    # Kesa reconnected and listened again: the reply (or the lookup) proves it.
    assert res.outcome is Outcome.SUCCESS
    assert relay.publishes_of("pay_invoice") == 1
    assert wallet.paid_count == 1


def test_a_failed_publish_write_with_no_record_is_unknown(w):
    clock, wallet, relay, be = w
    relay.fail_publish_write = True
    wallet.pay_action, wallet.record_as = "silent", None
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN


def test_relay_unreachable_before_sending_is_a_failure(w):
    clock, wallet, relay, be = w
    be._drop()
    relay.down = True
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE
    assert "Nothing was sent" in res.error
    assert relay.publishes_of("pay_invoice") == 0


@pytest.mark.parametrize("flag", ["no_eose", "refuse_subs"])
def test_no_confirmed_subscription_means_nothing_is_published(w, flag):
    clock, wallet, relay, be = w
    setattr(relay, flag, True)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE
    assert relay.publishes_of("pay_invoice") == 0


def test_relay_refusing_the_event_is_unknown_not_failure(w):
    # The relay said OK false: it probably dropped it, but a relay can lie.
    clock, wallet, relay, be = w
    relay.ok_false = True
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN
    assert "relay refused" in res.error


# --------------------------------------------------------------------------- #
# Redelivery, duplicates, stale and hostile replies                           #
# --------------------------------------------------------------------------- #
def test_relay_redelivering_the_request_pays_once(w):
    clock, wallet, relay, be = w
    relay.redeliver_request = True
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS
    assert wallet.paid_count == 1 and relay.publishes_of("pay_invoice") == 1


def test_a_duplicate_reply_is_read_once_and_confuses_nothing_after(w):
    clock, wallet, relay, be = w
    wallet.pay_action = "dup"
    p1, r1 = _pay(be, wallet)
    wallet.pay_action = "pay"
    p2, r2 = _pay(be, wallet, amount=2000)
    assert r1.outcome is r2.outcome is Outcome.SUCCESS
    assert (r1.tx_id, r2.tx_id) == (p1.payment_hash, p2.payment_hash)
    assert relay.publishes_of("pay_invoice") == 2


def test_a_stale_reply_to_another_request_is_ignored(w):
    clock, wallet, relay, be = w
    wallet.pay_action = "stale_first"
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS


@pytest.mark.parametrize("action", ["bad_sig", "other_author"])
def test_unsigned_or_foreign_replies_are_never_trusted(w, action):
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = action, None
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN
    # A bad signature reaches Kesa and is dropped there; another author's
    # event doesn't even match the subscription (the forgery test pushes one).
    assert be.ignored_events >= (1 if action == "bad_sig" else 0)


@pytest.mark.parametrize("action", ["garbled", "both", "wrong_type"])
def test_unreadable_or_contradictory_replies_are_unknown(w, action):
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = action, None
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN


def test_a_hostile_relay_cannot_fake_a_payment(w):
    clock, wallet, relay, be = w
    wallet.pay_action, wallet.record_as = "silent", None
    forger = os.urandom(32)

    def forge(req):
        good = {"result_type": "pay_invoice", "error": None,
                "result": {"preimage": "00" * 32}}
        fake = wallet.reply(req, "nip44_v2", good, author=forger)
        unsigned = dict(fake, pubkey=wallet.pubkey)          # claims the wallet's key
        return ["junk", 42, None, {"kind": 23195}, fake, unsigned]
    relay.inject.append(forge)
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.UNKNOWN
    assert be.ignored_events >= 3


def test_an_old_payment_of_a_reused_invoice_is_not_this_rows(w):
    clock, wallet, relay, be = w
    p = wallet.invoice(1000)
    assert be.pay_prepared(p, "b@x.y", 1000).outcome is Outcome.SUCCESS
    clock.advance(3600)                            # an hour later, the same invoice again
    wallet.pay_action = "error:PAYMENT_FAILED"     # "already paid"
    res = be.pay_prepared(p, "b@x.y", 1000)
    assert res.outcome is Outcome.UNKNOWN
    assert "paid before this send" in res.error


# --------------------------------------------------------------------------- #
# lookup_invoice -> status()                                                  #
# --------------------------------------------------------------------------- #
def _recorded(wallet, state, amount=1000, **extra):
    p = wallet.invoice(amount)
    wallet._record(p.bolt11, state)
    wallet.payments[p.payment_hash].update(extra)
    return p


def test_status_settled_with_proof(w):
    clock, wallet, relay, be = w
    p = _recorded(wallet, "settled")
    ws = be.status(p.payment_hash, 1000)
    assert ws.outcome is Outcome.SUCCESS and ws.tx_id == p.payment_hash
    assert ws.fee_sats == 2 and ws.created_at == clock.t


@pytest.mark.parametrize("state,outcome", [("failed", Outcome.FAILURE),
                                           ("pending", Outcome.UNKNOWN),
                                           ("accepted", Outcome.UNKNOWN),
                                           ("expired", Outcome.UNKNOWN)])
def test_status_states(w, state, outcome):
    clock, wallet, relay, be = w
    p = _recorded(wallet, state)
    ws = be.status(p.payment_hash, 1000)
    assert ws.outcome is outcome and not ws.not_found


def test_status_not_found(w):
    clock, wallet, relay, be = w
    ws = be.status("ab" * 32, 1000)
    assert ws.outcome is Outcome.UNKNOWN and ws.not_found


@pytest.mark.parametrize("extra", [
    {"lookup_preimage": None},                     # settled, no proof
    {"lookup_preimage": "11" * 32},                # settled, wrong proof
    {"amount": 999_000},                           # a different amount
    {"extra": {"payment_hash": "cd" * 32}},        # about another payment
    {"extra": {"type": "incoming"}},               # an invoice, not a payment
])
def test_status_odd_settled_answers_stay_held(w, extra):
    clock, wallet, relay, be = w
    p = _recorded(wallet, "settled", **extra)
    ws = be.status(p.payment_hash, 1000)
    assert ws.outcome is Outcome.UNKNOWN and not ws.not_found


@pytest.mark.parametrize("action", ["error:NOT_IMPLEMENTED", "error:RESTRICTED",
                                    "error:INTERNAL", "silent"])
def test_status_when_the_wallet_cant_say(w, action):
    clock, wallet, relay, be = w
    p = _recorded(wallet, "settled")
    wallet.lookup_action = action
    ws = be.status(p.payment_hash, 1000)
    assert ws.outcome is Outcome.UNKNOWN and not ws.not_found


def test_status_without_lookup_method_or_hash():
    clock, wallet, relay = world(methods=("pay_invoice", "get_balance", "get_info"))
    be = make_backend(wallet, relay, clock)
    assert be.status("ab" * 32).outcome is Outcome.UNKNOWN
    assert be.status("not-a-hash").outcome is Outcome.UNKNOWN
    assert relay.publishes_of("lookup_invoice") == 0


# --------------------------------------------------------------------------- #
# Balance, budget, connecting                                                 #
# --------------------------------------------------------------------------- #
def test_balance_rounds_msat_down():
    clock, wallet, relay = world(balance_msat=1_000_999)
    assert make_backend(wallet, relay, clock).balance() == 1000


def test_budget_lower_than_balance_caps_the_precheck():
    clock, wallet, relay = world(methods=ALL_METHODS + ("get_budget",),
                                 budget_total_msat=50_000_000)
    wallet.budget_used = 20_000_500
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 29_999
    assert be.budget_sats == 29_999


def test_no_budget_set_means_no_cap():
    clock, wallet, relay = world(methods=ALL_METHODS + ("get_budget",))
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 1_000_000 and be.budget_sats is None


def test_unreadable_budget_fails_closed():
    clock, wallet, relay = world(methods=ALL_METHODS + ("get_budget",))
    wallet._get_budget = lambda ev, enc, params: wallet._ok(
        ev, enc, "get_budget", {"total_budget": "lots", "used_budget": 1})
    be = make_backend(wallet, relay, clock)
    assert be.balance() is None and "budget" in be.last_error


@pytest.mark.parametrize("action,words", [("error:UNAUTHORIZED", "recognise"),
                                          ("error:INTERNAL", "INTERNAL"),
                                          ("silent", "No answer")])
def test_balance_problems_fail_closed_with_a_reason(action, words):
    clock, wallet, relay = world()
    wallet.balance_action = action
    be = make_backend(wallet, relay, clock)
    assert be.balance() is None
    assert words in be.last_error


def test_missing_methods_are_named_plainly():
    clock, wallet, relay = world(methods=("get_balance", "get_info", "lookup_invoice"))
    be = make_backend(wallet, relay, clock)
    assert be.balance() is None
    assert "can't pay invoices" in be.last_error
    with pytest.raises(Exception, match="pay invoices"):
        be.check_connection()


def test_relay_down_when_connecting():
    clock, wallet, relay = world()
    relay.down = True
    be = make_backend(wallet, relay, clock)
    assert be.balance() is None and "relay.test" in be.last_error


@pytest.mark.parametrize("offset", [120, -400])
def test_a_wrong_clock_refuses_before_any_send(offset):
    clock, wallet, relay = world()
    wallet.clock_offset = offset
    be = make_backend(wallet, relay, clock)
    assert be.balance() is None and "clock" in be.last_error
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.FAILURE and "clock" in res.error
    assert relay.publishes_of("pay_invoice") == 0


def test_check_connection_reports_what_settings_shows():
    clock, wallet, relay = world()
    info = make_backend(wallet, relay, clock).check_connection()
    assert info["balance"] == 1_000_000 and info["relay"] == "relay.test"
    assert info["encryption"] == "nip44_v2" and info["warnings"] == []


# --------------------------------------------------------------------------- #
# Encryption negotiation                                                      #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("offered,chosen", [("nip44_v2 nip04", "nip44_v2"),
                                            ("nip04 nip44_v2", "nip44_v2"),
                                            ("nip04", "nip04"),
                                            (None, "nip04")])   # no tag = NIP-04 only
def test_nip44_by_default_nip04_only_when_nothing_newer(offered, chosen):
    clock, wallet, relay = world(encryption=offered)
    if chosen == "nip04":
        wallet.supports_only = {"nip04"}      # it can't read NIP-44
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 1_000_000
    assert be.encryption == chosen
    p, res = _pay(be, wallet)
    assert res.outcome is Outcome.SUCCESS


def test_no_info_event_tries_nip44_then_falls_back_to_nip04():
    clock, wallet, relay = world(info_event=False)
    wallet.supports_only = {"nip04"}
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 1_000_000 and be.encryption == "nip04"


def test_an_unknown_encryption_only_is_refused():
    clock, wallet, relay = world(encryption="nip99")
    be = make_backend(wallet, relay, clock)
    assert be.balance() is None and "encryption" in be.last_error


# --------------------------------------------------------------------------- #
# Through the runner: a batch, budget running out mid-way                     #
# --------------------------------------------------------------------------- #
class _Backend(NwcBackend):
    """The real NWC backend, with invoices from the fake wallet (prepare is
    the shared LUD-16 path, tested elsewhere)."""

    wallet = None

    def prepare(self, address, amount_sats, memo=""):
        return self.wallet.invoice(amount_sats), ""


def _runner_backend(clock, wallet, relay):
    be = _Backend(Config(backend="nwc", nwc_uri=wallet.uri()), relay_factory=relay.factory,
                  clock=clock)
    be.wallet = wallet
    be.lookup_delay = 1.0
    return be


def _rows(n, amount=1000):
    return [PayoutRow(address=f"p{i}@example.com", amount_sats=amount, row_id=f"r{i}",
                      line_no=i + 1) for i in range(n)]


def test_budget_exhausted_mid_batch(tmp_path):
    clock, wallet, relay = world(methods=ALL_METHODS + ("get_budget",),
                                 budget_total_msat=20_000_000)
    be = _runner_backend(clock, wallet, relay)
    spend = wallet._spend

    def other_app_spends_too(amount):
        spend(amount)
        wallet.budget_used += 9_000_000            # someone else used the same budget
    wallet._spend = other_app_spends_too
    out = tmp_path / "results.csv"
    plan, summary = run(_rows(4), be, out, fee_buffer=0, confirm=True, resolve=False,
                        report=False)
    statuses = [r.status for r in load_results(out).values()]
    assert statuses == ["paid", "paid", "failed", "failed"]
    errors = [r.error for r in load_results(out).values()]
    assert "budget is used up" in errors[2]
    assert errors[3].startswith("Not sent: the wallet refused an earlier payment")
    assert summary.paid == 2 and summary.failed == 2 and summary.unknown == 0
    assert relay.publishes_of("pay_invoice") == 3  # the 4th is never even asked


def test_a_budget_below_the_batch_is_refused_up_front(tmp_path):
    clock, wallet, relay = world(methods=ALL_METHODS + ("get_budget",),
                                 budget_total_msat=2_500_000)
    be = _runner_backend(clock, wallet, relay)
    with pytest.raises(PreflightError):
        run(_rows(3), be, tmp_path / "r.csv", fee_buffer=0, confirm=True, resolve=False,
            report=False)
    assert relay.publishes_of("pay_invoice") == 0


def test_held_row_is_settled_by_the_next_run_and_not_resent(tmp_path):
    clock, wallet, relay = world()
    be = _runner_backend(clock, wallet, relay)
    out = tmp_path / "results.csv"
    wallet.pay_action, wallet.record_as = "silent", "pending"
    run(_rows(1), be, out, fee_buffer=0, confirm=True, resolve=False, report=False)
    rec = list(load_results(out).values())[0]
    assert rec.status == "unknown" and rec.payment_hash
    wallet.payments[rec.payment_hash]["state"] = "settled"   # it went through later
    be2 = _runner_backend(clock, wallet, relay)
    plan, summary = run(_rows(1), be2, out, fee_buffer=0, confirm=True, resolve=False,
                        report=False)
    rec = list(load_results(out).values())[0]
    assert rec.status == "paid" and summary.wallet_paid == 1
    assert relay.publishes_of("pay_invoice") == 1


# --------------------------------------------------------------------------- #
# Secrets                                                                     #
# --------------------------------------------------------------------------- #
def test_the_secret_is_never_logged_or_shown(w, caplog):
    clock, wallet, relay, be = w
    secret = wallet.client_secret.hex()
    caplog.set_level(logging.DEBUG)
    wallet.pay_action, wallet.record_as = "silent", None
    _pay(be, wallet)
    wallet.pay_action = "error:INTERNAL"
    p, res = _pay(be, wallet)
    assert secret not in caplog.text and secret not in (res.error or "")
    assert secret not in repr(be.conn) and secret not in repr(be.config)
    assert be.relay_host == "relay.test" and RELAY_URL in be.conn.relays
