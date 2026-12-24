"""A payee's LNURL callback keeps its own query when Kesa asks it for an invoice.

LUD-06, step 5: the wallet requests ``<callback><?|&>amount=<milliSatoshi>``.
A callback may already carry a query that says who is being paid, or a token
(``https://pay.example/cb?user=alice``). Kesa used to hand its parameters to
httpx as ``params=``, which REPLACES a URL's query: the server was asked
``.../cb?amount=21000``. At best that row failed; a server that falls back to
a default account answered with someone else's invoice for the same amount,
and every check passed. No network: a fake client serves LNURL and GraphQL.
"""
from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

import kesa.backends.base as base
from kesa.backends.base import callback_url
from kesa.backends.blink import BlinkBackend
from kesa.config import Config
from kesa.models import Outcome

from bolt11_fakes import make_invoice

# 21 sats each, told apart by payment hash.
ALICE = make_invoice("a1" * 32, hrp="lnbc210n")
BOB = make_invoice("b0" * 32, hrp="lnbc210n")
DEFAULT = make_invoice("dd" * 32, hrp="lnbc210n")     # the server's own account


class Resp:
    def __init__(self, status_code=200, payload=None, location=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = {"location": location} if location else {}
        self.is_redirect = location is not None

    def json(self):
        return self._payload


class Server:
    """One LNURL server for several people. Its callback says who is paid in
    the query; asked without one it answers with its default account's invoice
    (as a server with a fallback account does). Blink's GraphQL on POST."""

    def __init__(self, callback, *, comment_allowed=0):
        self.callback = callback
        self.comment_allowed = comment_allowed
        self.urls = []
        self.paid = []                      # the invoices Blink was asked to pay

    def request(self, method, url, **kw):
        # The URL is the whole request: nothing may be left to httpx's params=.
        assert kw.get("params") is None
        self.urls.append(url)
        if ".well-known/lnurlp/" in url:
            return Resp(200, {"tag": "payRequest", "callback": self.callback,
                              "minSendable": 1000, "maxSendable": 10 ** 11,
                              "commentAllowed": self.comment_allowed})
        asked = dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))
        invoice = {"alice": ALICE, "bob": BOB}.get(asked.get("user"), DEFAULT)
        return Resp(200, {"pr": invoice})

    def post(self, url, json=None, headers=None, timeout=None):
        assert "lnInvoicePaymentSend" in (json or {}).get("query", "")
        self.paid.append(json["variables"]["input"]["paymentRequest"])
        return Resp(200, {"data": {"lnInvoicePaymentSend": {
            "status": "SUCCESS", "errors": [],
            "transaction": {"id": "tx1", "settlementAmount": -21, "settlementFee": 0}}}})

    def close(self):
        pass


def backend(server):
    be = BlinkBackend(Config(api_key="k", wallet_id="w", api_url="http://x"), client=server)
    be._sleep = lambda _s: None
    be.reconcile = False
    be.reconcile_delay = 0
    return be


@pytest.fixture(autouse=True)
def _public_hosts(monkeypatch):
    monkeypatch.setattr(base, "_host_is_public", lambda host: True)


# --------------------------------------------------------------------------- #
# The address Kesa asks                                                       #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("callback, want", [
    ("https://pay.example/cb", "https://pay.example/cb?amount=21000"),
    ("https://pay.example/cb?user=alice", "https://pay.example/cb?user=alice&amount=21000"),
    ("https://pay.example/cb?user=alice&k=1", "https://pay.example/cb?user=alice&k=1&amount=21000"),
    ("https://pay.example/cb?", "https://pay.example/cb?amount=21000"),
    ("https://pay.example/cb?user=alice&", "https://pay.example/cb?user=alice&amount=21000"),
    # A fragment is never sent: ours must not land behind it.
    ("https://pay.example/cb?user=alice#top", "https://pay.example/cb?user=alice&amount=21000"),
    ("https://pay.example/cb#top", "https://pay.example/cb?amount=21000"),
    # The server's own query is passed on exactly as it wrote it.
    ("https://pay.example/cb?sig=a%2Fb%3D&t=x+y", "https://pay.example/cb?sig=a%2Fb%3D&t=x+y&amount=21000"),
])
def test_the_callbacks_own_query_is_kept(callback, want):
    assert callback_url(callback, {"amount": 21000}) == want


@pytest.mark.parametrize("comment", ["kesa test", "a&b=c", "100% #1?", "caf\u00e9 \u20bf", "x+y"])
def test_a_callback_without_a_query_is_asked_exactly_as_before(comment):
    # The common case must not change: the same address httpx built from params=.
    cb = "https://lnurl.example.com/cb"
    params = {"amount": 5000, "comment": comment}
    assert callback_url(cb, params) == str(httpx.URL(cb, params=params))


def test_httpx_sends_the_address_as_built():
    # Through a real httpx client: what goes on the wire is the callback's
    # query, untouched, then ours.
    seen = []

    def handler(request):
        seen.append(request.url.query)
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        for cb in ("https://pay.example/cb?user=alice",
                   "https://pay.example/cb?sig=a%2Fb%3D&t=x+y"):
            client.request("GET", callback_url(cb, {"amount": 21000, "comment": "hi there"}))
    assert seen == [b"user=alice&amount=21000&comment=hi+there",
                    b"sig=a%2Fb%3D&t=x+y&amount=21000&comment=hi+there"]


# --------------------------------------------------------------------------- #
# The payment                                                                 #
# --------------------------------------------------------------------------- #
def test_the_person_named_in_the_callback_is_the_one_paid():
    server = Server("https://pay.example/lnurl/cb?user=alice")
    res = backend(server).pay("alice@pay.example", 21)
    assert res.outcome is Outcome.SUCCESS
    assert server.urls[-1] == "https://pay.example/lnurl/cb?user=alice&amount=21000"
    # Alice's invoice, never the default account's (same amount, so every
    # other check would have passed).
    assert server.paid == [ALICE]


def test_two_people_at_one_server_each_get_their_own_invoice():
    paid = []
    for user, invoice in (("alice", ALICE), ("bob", BOB)):
        server = Server(f"https://pay.example/lnurl/cb?user={user}")
        assert backend(server).pay(f"{user}@pay.example", 21).outcome is Outcome.SUCCESS
        paid += server.paid
        assert server.paid == [invoice]
    assert DEFAULT not in paid


def test_an_amount_in_the_callback_cant_change_what_is_paid():
    # A callback that already names an amount: Kesa's is added after it, and
    # whichever the server takes, only an invoice for the row's amount is paid.
    class TakesFirst(Server):
        def request(self, method, url, **kw):
            r = super().request(method, url, **kw)
            if ".well-known/lnurlp/" not in url:
                first = parse_qsl(urlsplit(url).query)[0]
                assert first == ("amount", "1000")
                return Resp(200, {"pr": make_invoice("ee" * 32, hrp="lnbc10n")})   # 1 sat
            return r

    server = TakesFirst("https://pay.example/lnurl/cb?amount=1000&user=alice")
    res = backend(server).pay("alice@pay.example", 21)
    assert server.urls[-1] == "https://pay.example/lnurl/cb?amount=1000&user=alice&amount=21000"
    assert res.outcome is Outcome.FAILURE and "not the requested 21" in res.error
    assert server.paid == []


def test_the_memo_is_added_after_the_callbacks_query():
    server = Server("https://pay.example/lnurl/cb?user=alice", comment_allowed=9)
    assert backend(server).pay("alice@pay.example", 21, memo="epoch 7 reward").outcome \
        is Outcome.SUCCESS
    assert server.urls[-1] == ("https://pay.example/lnurl/cb?user=alice&amount=21000"
                               "&comment=epoch+7+r")
    assert server.paid == [ALICE]


def test_a_lookup_kept_from_check_addresses_keeps_the_query_too():
    # The app's Check addresses hands its lookups to the run: the callback it
    # kept is asked the same way.
    server = Server("https://pay.example/lnurl/cb?user=alice")
    be = backend(server)
    assert be.resolve("alice@pay.example").ok
    kept = be.recent_lookups()
    again = backend(server)
    again.seed_lookups(kept)
    before = len(server.urls)
    assert again.pay("alice@pay.example", 21).outcome is Outcome.SUCCESS
    assert server.urls[before:] == ["https://pay.example/lnurl/cb?user=alice&amount=21000"]
    assert server.paid == [ALICE]


def test_a_redirect_is_followed_to_its_own_address():
    # A redirect carries its own query: nothing is added to it.
    class Redirecting(Server):
        def request(self, method, url, **kw):
            if url.startswith("https://pay.example/lnurl/cb"):
                assert kw.get("params") is None
                self.urls.append(url)
                return Resp(307, location="https://b.example/pay?user=bob&amount=21000")
            return super().request(method, url, **kw)

    server = Redirecting("https://pay.example/lnurl/cb?user=bob")
    assert backend(server).pay("bob@pay.example", 21).outcome is Outcome.SUCCESS
    assert server.urls[-2:] == ["https://pay.example/lnurl/cb?user=bob&amount=21000",
                                "https://b.example/pay?user=bob&amount=21000"]
    assert server.paid == [BOB]
