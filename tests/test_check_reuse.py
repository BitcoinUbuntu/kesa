"""The app's Check addresses lookups are reused by the send that follows, so
each payee's server gets one lookup per row instead of two.

Offline: _host_is_public is patched True and a fake client serves the LUD-16
lookups, the callbacks (each a fresh invoice) and Blink's GraphQL send. The
lookups are kept in the serve process's memory only (CheckedLookups); a form
can never supply one.
"""
from __future__ import annotations

import itertools

import pytest
from conftest import reviewed
from test_blink_invoice import FakeResp, _ok_invoice_send, make_backend
from bolt11_fakes import make_invoice

import kesa.backends as backends
import kesa.backends.base as base
import kesa.serve as serve_mod
from kesa.backends.base import CheckedLookups, lookup_is_fresh
from kesa.csv_io import load_results
from kesa.models import PayoutRow, ResolveResult
from kesa.planner import build_plan
from kesa.runner import run
from kesa.serve import RunManager, handle_review, handle_send

LNURLP = ".well-known/lnurlp/"


@pytest.fixture(autouse=True)
def _public_hosts(monkeypatch):
    monkeypatch.setattr(base, "_host_is_public", lambda host: True)


@pytest.fixture
def clock(monkeypatch):
    """A monotonic clock the test moves by hand."""
    t = [1000.0]
    monkeypatch.setattr(base.time, "monotonic", lambda: t[0])
    return t


class Payees:
    """Every payee's LUD-16 server: a lookup names a callback on the same host;
    each callback answers a fresh 21-sat invoice (a new hash each time)."""

    def __init__(self, failing=()):
        self.failing = set(failing)       # exact users whose lookup is a 404
        self.gets = []
        self.posts = []
        self._n = itertools.count(1)

    def request(self, method, url, **kwargs):
        self.gets.append({"url": url, "params": kwargs.get("params")})
        if LNURLP in url:
            user = url.rsplit("/", 1)[1]
            if user in self.failing:
                return FakeResp(404, {})
            host = url.split("/")[2]
            return FakeResp(200, {"tag": "payRequest",
                                  "callback": f"https://{host}/cb/{user}",
                                  "minSendable": 1000, "maxSendable": 10**11})
        return FakeResp(200, {"pr": make_invoice(f"{next(self._n):064x}")})

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append((json or {}).get("query", ""))
        return FakeResp(200, _ok_invoice_send())

    def close(self):
        pass

    def lookups(self):
        return [g["url"].split(LNURLP, 1)[1] + "@" + g["url"].split("/")[2]
                for g in self.gets if LNURLP in g["url"]]

    def callbacks(self):
        return [g for g in self.gets if LNURLP not in g["url"]]


def _payout(*addresses):
    return ("address,amount_sats,memo,id\n"
            + "".join(f"{a},21,m,r{i}\n" for i, a in enumerate(addresses, 1)))


def _form(**kw):
    return {k: [v] for k, v in kw.items()}


def _backend(client):
    be = make_backend(client)
    be.balance = lambda: 10_000_000
    return be


def _check(tmp_path, csv_text, client, monkeypatch, store):
    """Press Check addresses on Review (a key-less backend on ``client``)."""
    monkeypatch.setattr(backends, "build_backend", lambda cfg: make_backend(client))
    status, page = handle_review(_form(payout_csv=csv_text, resolve="1"),
                                 tmp_path / "kesa.toml", tmp_path / "kesa.key.enc",
                                 {"fee_buffer": 0}, lookups=store)
    assert status == 200
    return page


def _send(tmp_path, csv_text, client, store, extra=None):
    """Send it (the unlock stubbed with a backend on ``client``)."""
    cfg = tmp_path / "kesa.toml"
    mgr = RunManager(synchronous=True)
    form = reviewed(_form(payout_csv=csv_text, password="pw", confirm="send",
                          **(extra or {})), cfg)
    result, _ = handle_send(form, cfg, tmp_path / "kesa.key.enc", {"fee_buffer": 0}, mgr,
                            backend_builder=lambda *a, **k: _backend(client),
                            lookups=store)
    assert result == "redirect", _
    assert mgr.state == "done", mgr.error_message
    return load_results(serve_mod.runs_mod.results_path_for_payout(cfg, csv_text))


# --------------------------------------------------------------------------- #
# End to end: Check addresses, then Send                                      #
# --------------------------------------------------------------------------- #
def test_check_then_send_looks_each_address_up_once(tmp_path, monkeypatch):
    client = Payees()
    store = CheckedLookups()
    csv_text = _payout("a@x.com", "b@y.com", "c@z.com")
    _check(tmp_path, csv_text, client, monkeypatch, store)
    assert client.lookups() == ["a@x.com", "b@y.com", "c@z.com"]
    assert len(store) == 3
    recs = _send(tmp_path, csv_text, client, store)
    assert [r.status for r in recs.values()] == ["paid"] * 3
    # No second lookup: the plan and the invoice requests reused the check's.
    assert client.lookups() == ["a@x.com", "b@y.com", "c@z.com"]
    assert len(client.callbacks()) == 3
    assert sum("lnInvoicePaymentSend" in q for q in client.posts) == 3


def test_without_a_check_a_send_looks_up_as_before(tmp_path):
    client = Payees()
    csv_text = _payout("a@x.com", "b@y.com")
    recs = _send(tmp_path, csv_text, client, CheckedLookups())
    assert [r.status for r in recs.values()] == ["paid"] * 2
    assert client.lookups() == ["a@x.com", "b@y.com"]      # the plan's, reused once


def test_no_reuse_once_the_check_is_too_old(tmp_path, monkeypatch, clock):
    client = Payees()
    store = CheckedLookups()
    csv_text = _payout("a@x.com", "b@y.com")
    _check(tmp_path, csv_text, client, monkeypatch, store)
    clock[0] += base.RESOLVE_REUSE_SECONDS + 1
    _send(tmp_path, csv_text, client, store)
    assert client.lookups() == ["a@x.com", "b@y.com"] * 2


def test_reuse_just_inside_the_window(tmp_path, monkeypatch, clock):
    client = Payees()
    store = CheckedLookups()
    csv_text = _payout("a@x.com")
    _check(tmp_path, csv_text, client, monkeypatch, store)
    clock[0] += base.RESOLVE_REUSE_SECONDS - 1
    _send(tmp_path, csv_text, client, store)
    assert client.lookups() == ["a@x.com"]


def test_one_check_feeds_one_send(tmp_path, monkeypatch, clock):
    # A send takes the lookups it uses; a later send (or resume) of the same
    # address looks it up afresh: the payee may have broken since.
    client = Payees()
    store = CheckedLookups()
    _check(tmp_path, _payout("a@x.com", "b@y.com"), client, monkeypatch, store)
    clock[0] += 100
    _send(tmp_path, _payout("a@x.com"), client, store)
    assert client.lookups() == ["a@x.com", "b@y.com"]            # a reused
    assert set(store.fresh_for(["a@x.com", "b@y.com"])) == {"b@y.com"}
    _send(tmp_path, _payout("a@x.com", "c@z.com").replace("r1", "s1"), client, store)
    assert client.lookups() == ["a@x.com", "b@y.com", "a@x.com", "c@z.com"]


def test_reuse_counts_from_the_check_not_the_send(tmp_path, clock):
    # The plan reuses a lookup made 290 s ago; by the second row's invoice
    # request it is over 300 s old (counted from the check), so that row is
    # looked up again rather than reused on the strength of the plan's use.
    class Slow(Payees):
        def request(self, method, url, **kwargs):
            r = super().request(method, url, **kwargs)
            if LNURLP not in url:
                clock[0] += 20                   # each invoice takes 20 s
            return r
    client = Slow()
    be = _backend(client)
    at = clock[0] - 290
    lk = {a: (at, ResolveResult(ok=True, detail="ok", min_sats=1, max_sats=10**8,
                                callback=f"https://{a.split('@')[1]}/cb/{a.split('@')[0]}"))
          for a in ("a@x.com", "b@y.com")}
    rows = [PayoutRow(address="a@x.com", amount_sats=21, memo="", row_id="r1"),
            PayoutRow(address="b@y.com", amount_sats=21, memo="", row_id="r2")]
    out = tmp_path / "res.csv"
    run(rows, be, out, fee_buffer=0, confirm=True, lookups=lk)
    assert [r.status for r in load_results(out).values()] == ["paid", "paid"]
    assert client.lookups() == ["b@y.com"]       # a reused; b too old by then


def test_a_reused_callback_that_fails_is_looked_up_once_afresh(tmp_path):
    # A seeded callback may have carried a short-lived token: as with a run's
    # own lookups, a refused invoice means one fresh lookup and one more ask.
    client = Payees()
    be = _seeded(client, callback="https://x.com/cb/stale")
    real = client.request

    def request(method, url, **kwargs):
        if "/cb/stale?" in url:
            client.gets.append({"url": url})
            return FakeResp(200, {"status": "ERROR", "reason": "expired"})
        return real(method, url, **kwargs)
    client.request = request
    pr, why = be.resolve_to_bolt11("a@x.com", 21)
    assert pr and not why
    assert client.lookups() == ["a@x.com"]
    assert [g["url"] for g in client.callbacks()] == ["https://x.com/cb/stale?amount=21000",
                                                      "https://x.com/cb/a?amount=21000"]


def test_a_check_of_a_paid_payout_keeps_nothing(tmp_path, monkeypatch):
    client = Payees()
    store = CheckedLookups()
    csv_text = _payout("a@x.com")
    _send(tmp_path, csv_text, client, store)                     # paid
    _check(tmp_path, csv_text, client, monkeypatch, store)       # nothing to look up
    assert client.lookups() == ["a@x.com"]
    assert len(store) == 0


def test_a_failed_check_is_never_reused_and_drops_an_earlier_success(tmp_path, monkeypatch):
    client = Payees()
    store = CheckedLookups()
    csv_text = _payout("a@x.com", "b@y.com")
    _check(tmp_path, csv_text, client, monkeypatch, store)
    assert set(store.fresh_for(["a@x.com", "b@y.com"])) == {"a@x.com", "b@y.com"}
    client.failing = {"b"}
    _check(tmp_path, csv_text, client, monkeypatch, store)    # b now fails
    assert set(store.fresh_for(["a@x.com", "b@y.com"])) == {"a@x.com"}
    # The payee fixed it: a send of b alone looks it up, not the old success.
    client.failing = set()
    before = len(client.lookups())
    _send(tmp_path, _payout("b@y.com"), client, store)
    assert client.lookups()[before:] == ["b@y.com"]


def test_another_spelling_of_an_address_is_not_reused(tmp_path, monkeypatch):
    # A server may treat "Alice@" and "alice@" as two payees.
    client = Payees()
    store = CheckedLookups()
    _check(tmp_path, _payout("Alice@x.com"), client, monkeypatch, store)
    _send(tmp_path, _payout("alice@x.com"), client, store)
    assert client.lookups() == ["Alice@x.com", "alice@x.com"]
    assert client.callbacks()[0]["url"] == "https://x.com/cb/alice?amount=21000"


def test_a_case_twin_in_one_check_is_not_kept(tmp_path, monkeypatch):
    # The planner answers "alice@" from "Alice@"'s lookup within one plan; the
    # store keeps only the spelling that was really asked.
    client = Payees()
    store = CheckedLookups()
    _check(tmp_path, _payout("Alice@x.com", "alice@x.com"), client, monkeypatch, store)
    assert set(store.fresh_for(["Alice@x.com", "alice@x.com"])) == {"Alice@x.com"}


def test_nothing_about_a_lookup_is_taken_from_the_form(tmp_path):
    # A posted form naming a callback (in any field) changes nothing: the run
    # looks the address up itself and asks only that server's callback.
    client = Payees()
    csv_text = _payout("a@x.com")
    evil = {"lookups": '{"a@x.com": [0, {"callback": "https://evil.example/cb"}]}',
            "callback": "https://evil.example/cb",
            "checked": "{}"}
    _send(tmp_path, csv_text, client, CheckedLookups(), extra=evil)
    assert client.lookups() == ["a@x.com"]
    assert [g["url"] for g in client.callbacks()] == ["https://x.com/cb/a?amount=21000"]
    assert not any("evil" in g["url"] for g in client.gets)


def test_send_uses_the_process_store_by_default(tmp_path, monkeypatch):
    client = Payees()
    csv_text = _payout("a@x.com")
    _check(tmp_path, csv_text, client, monkeypatch, None)    # the module's store
    assert len(serve_mod._CHECKED_LOOKUPS) == 1
    _send(tmp_path, csv_text, client, None)
    assert client.lookups() == ["a@x.com"]


def test_a_check_that_cannot_run_keeps_nothing(tmp_path, monkeypatch):
    store = CheckedLookups()

    def boom(cfg):
        raise RuntimeError("no backend")
    monkeypatch.setattr(backends, "build_backend", boom)
    handle_review(_form(payout_csv=_payout("a@x.com"), resolve="1"),
                  tmp_path / "kesa.toml", tmp_path / "kesa.key.enc", {}, lookups=store)
    assert len(store) == 0


# --------------------------------------------------------------------------- #
# Every invoice check still runs on a reused lookup                           #
# --------------------------------------------------------------------------- #
def _seeded(client, callback="https://x.com/cb/a", **kw):
    be = _backend(client)
    res = ResolveResult(ok=True, detail="ok", min_sats=1, max_sats=10**8,
                        callback=callback, **kw)
    be.seed_lookups({"a@x.com": (base.time.monotonic(), res)})
    return be


def test_a_seeded_lookup_still_checks_the_invoice_amount():
    class Wrong(Payees):
        def request(self, method, url, **kwargs):
            r = super().request(method, url, **kwargs)
            if LNURLP not in url:
                return FakeResp(200, {"pr": make_invoice("ab" * 32, hrp="lnbc100n")})
            return r
    be = _seeded(Wrong())
    pr, why = be.resolve_to_bolt11("a@x.com", 21)
    assert pr is None and "not the requested 21" in why


def test_a_seeded_lookup_still_needs_https_and_a_public_host(monkeypatch):
    client = Payees()
    be = _seeded(client, callback="http://x.com/cb/a")
    pr, _ = be.resolve_to_bolt11("a@x.com", 21)
    # The plain-http callback is never asked; a fresh lookup gives a good one.
    assert pr and all(g["url"].startswith("https://") for g in client.gets)
    monkeypatch.setattr(base, "_host_is_public", lambda host: host != "x.com")
    pr, why = _seeded(Payees()).resolve_to_bolt11("a@x.com", 21)
    assert pr is None


def test_a_seeded_lookup_never_pays_a_used_hash(tmp_path):
    # The runner's own "hash not reused" guard still applies with seeded lookups.
    class Same(Payees):
        def request(self, method, url, **kwargs):
            self.gets.append({"url": url})
            if LNURLP in url:
                return FakeResp(200, {"tag": "payRequest", "callback": "https://x.com/cb",
                                      "minSendable": 1000, "maxSendable": 10**11})
            return FakeResp(200, {"pr": make_invoice("cd" * 32)})
    client = Same()
    be = _backend(client)
    now = base.time.monotonic()
    res = ResolveResult(ok=True, detail="ok", min_sats=1, max_sats=10**8,
                        callback="https://x.com/cb")
    rows = [PayoutRow(address="a@x.com", amount_sats=21, memo="", row_id="r1"),
            PayoutRow(address="b@x.com", amount_sats=21, memo="", row_id="r2")]
    out = tmp_path / "res.csv"
    run(rows, be, out, fee_buffer=0, confirm=True,
        lookups={"a@x.com": (now, res), "b@x.com": (now, res)})
    statuses = [r.status for r in load_results(out).values()]
    assert statuses.count("paid") == 1
    assert sum("lnInvoicePaymentSend" in q for q in client.posts) == 1


# --------------------------------------------------------------------------- #
# The plan, the backend seed and the store                                    #
# --------------------------------------------------------------------------- #
class _Counting:
    def __init__(self):
        self.asked = []

    def resolve(self, address):
        self.asked.append(address)
        return ResolveResult(ok=True, detail="ok", min_sats=1, max_sats=10**6,
                             callback="https://x/cb")


def _rows(*pairs):
    return [PayoutRow(address=a, amount_sats=n, memo="", row_id=f"r{i}")
            for i, (a, n) in enumerate(pairs, 1)]


def test_plan_reuse_still_checks_the_amount_limits():
    be = _Counting()
    small = ResolveResult(ok=True, detail="ok", min_sats=50, max_sats=60, callback="https://x/cb")
    plan = build_plan(_rows(("a@x.com", 10), ("b@x.com", 70), ("c@x.com", 55)), be,
                      reuse=lambda a: small)
    assert be.asked == []
    assert [it.valid for it in plan.items] == [False, False, True]
    assert "below min 50" in plan.items[0].reason
    assert "above max 60" in plan.items[1].reason


def test_plan_reuse_ignores_a_failure_or_an_error():
    be = _Counting()

    def reuse(address):
        if address == "a@x.com":
            return ResolveResult(ok=False, detail="no")
        if address == "b@x.com":
            raise RuntimeError("odd")
        return None
    plan = build_plan(_rows(("a@x.com", 10), ("b@x.com", 10), ("c@x.com", 10)), be,
                      reuse=reuse)
    assert be.asked == ["a@x.com", "b@x.com", "c@x.com"]
    assert all(it.valid for it in plan.items)


def test_seed_never_replaces_a_backends_own_lookup_and_drops_bad_ones(clock):
    be = _backend(Payees())
    be.resolve("a@x.com")
    own = be.reusable_lookup("a@x.com")
    good = ResolveResult(ok=True, detail="ok", callback="https://x.com/other")
    be.seed_lookups({
        "a@x.com": (clock[0], good),                                 # own kept
        "b@x.com": (clock[0], ResolveResult(ok=False, detail="no")),  # failure
        "c@x.com": (clock[0] - base.RESOLVE_REUSE_SECONDS, good),    # too old
        "d@x.com": (clock[0], ResolveResult(ok=True, detail="ok")),  # no callback
        "e@x.com": ("soon", good),                                   # junk time
        "f@x.com": (clock[0] - 10, good),
    })
    assert be.reusable_lookup("a@x.com") is own
    for a in ("b@x.com", "c@x.com", "d@x.com", "e@x.com"):
        assert be.reusable_lookup(a) is None
    assert be.reusable_lookup("f@x.com").callback == "https://x.com/other"
    clock[0] += base.RESOLVE_REUSE_SECONDS - 10
    assert be.reusable_lookup("f@x.com") is None      # counted from the original time


def test_store_keeps_only_successes_it_was_asked_about(clock):
    store = CheckedLookups()
    ok = ResolveResult(ok=True, detail="ok", callback="https://x/cb")
    store.record(["a@x.com"], {"a@x.com": (clock[0], ok), "z@x.com": (clock[0], ok),
                               "b@x.com": (clock[0], ResolveResult(ok=False))})
    assert set(store.fresh_for(["a@x.com", "z@x.com", "b@x.com"])) == {"a@x.com"}


def test_store_hands_out_copies():
    store = CheckedLookups()
    ok = ResolveResult(ok=True, detail="ok", callback="https://x/cb")
    store.record(["a@x.com"], {"a@x.com": (base.time.monotonic(), ok)})
    got = store.fresh_for(["a@x.com"])["a@x.com"][1]
    got.callback = "https://evil/cb"
    ok.callback = "https://evil/cb"
    assert store.fresh_for(["a@x.com"])["a@x.com"][1].callback == "https://x/cb"


def test_store_drops_expired_entries_and_is_bounded(clock):
    store = CheckedLookups(max_entries=3)
    ok = ResolveResult(ok=True, detail="ok", callback="https://x/cb")
    for i in range(5):
        store.record([f"u{i}@x.com"], {f"u{i}@x.com": (clock[0] - 10 + i, ok)})
    assert len(store) == 3                              # the oldest two dropped
    assert set(store.fresh_for([f"u{i}@x.com" for i in range(5)])) == {
        "u2@x.com", "u3@x.com", "u4@x.com"}
    clock[0] += base.RESOLVE_REUSE_SECONDS + 5
    assert store.fresh_for(["u4@x.com"]) == {}
    assert len(store) == 0                              # expired ones are gone


def test_lookup_is_fresh_bounds():
    assert lookup_is_fresh(100.0, now=100.0)
    assert lookup_is_fresh(100.0, now=100.0 + base.RESOLVE_REUSE_SECONDS - 0.001)
    assert not lookup_is_fresh(100.0, now=100.0 + base.RESOLVE_REUSE_SECONDS)
    assert not lookup_is_fresh(100.0, now=99.0)         # from the future: never


# --------------------------------------------------------------------------- #
# The CLI is unchanged                                                        #
# --------------------------------------------------------------------------- #
def test_cli_pay_never_uses_the_apps_lookups(tmp_path, monkeypatch):
    from kesa import cli
    client = Payees()
    # The app's store holds a fresh lookup of this very address...
    serve_mod._CHECKED_LOOKUPS.record(
        ["a@x.com"], {"a@x.com": (base.time.monotonic(),
                                  ResolveResult(ok=True, detail="ok", min_sats=1,
                                                max_sats=10**8,
                                                callback="https://x.com/cb/a"))})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "build_backend", lambda cfg: _backend(client))
    csv = tmp_path / "in.csv"
    csv.write_text(_payout("a@x.com"), encoding="utf-8")
    assert cli.main(["pay", str(csv)]) == 0             # a dry run
    # ...but the CLI looks it up itself, as before.
    assert client.lookups() == ["a@x.com"]


def test_cli_source_never_passes_lookups():
    import inspect
    from kesa import cli
    assert "lookups" not in inspect.getsource(cli)


# --------------------------------------------------------------------------- #
# Audit hardening                                                             #
# --------------------------------------------------------------------------- #
def test_store_refuses_a_lookup_the_wall_clock_says_is_old(monkeypatch):
    # A sleep or hibernate the monotonic clock may not count: the wall clock
    # still ages the kept lookup.
    store = CheckedLookups()
    ok = ResolveResult(ok=True, detail="ok", callback="https://x/cb")
    wall = [5_000_000.0]
    monkeypatch.setattr(base.time, "time", lambda: wall[0])
    store.record(["a@x.com"], {"a@x.com": (base.time.monotonic(), ok)})
    assert set(store.fresh_for(["a@x.com"])) == {"a@x.com"}
    wall[0] += base.RESOLVE_REUSE_SECONDS + 1
    assert store.fresh_for(["a@x.com"]) == {}
    store.record(["a@x.com"], {"a@x.com": (base.time.monotonic(), ok)})
    wall[0] -= 3600                                   # the wall clock went back
    assert store.fresh_for(["a@x.com"]) == {}


def test_a_long_callback_is_never_kept_or_seeded():
    store = CheckedLookups()
    long_cb = "https://x/cb?" + "t" * base.MAX_REUSED_CALLBACK_CHARS
    big = ResolveResult(ok=True, detail="ok", callback=long_cb)
    now = base.time.monotonic()
    store.record(["a@x.com"], {"a@x.com": (now, big)})
    assert len(store) == 0
    be = _backend(Payees())
    be.seed_lookups({"a@x.com": (now, big)})
    assert be.reusable_lookup("a@x.com") is None


def test_a_check_that_fails_partway_forgets_its_rows(tmp_path, monkeypatch):
    client = Payees()
    store = CheckedLookups()
    csv_text = _payout("a@x.com", "b@y.com")
    _check(tmp_path, csv_text, client, monkeypatch, store)
    assert len(store) == 2

    real = serve_mod.build_plan

    def boom(*a, **k):
        if k.get("resolve"):                  # the check's plan, not Review's
            raise RuntimeError("check broke")
        return real(*a, **k)
    monkeypatch.setattr(serve_mod, "build_plan", boom)
    status, page = handle_review(_form(payout_csv=_payout("a@x.com"), resolve="1"),
                                 tmp_path / "kesa.toml", tmp_path / "kesa.key.enc",
                                 {"fee_buffer": 0}, lookups=store)
    assert status == 200
    assert set(store.fresh_for(["a@x.com", "b@y.com"])) == {"b@y.com"}
