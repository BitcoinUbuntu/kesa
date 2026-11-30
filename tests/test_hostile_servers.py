"""A payee's Lightning address server is untrusted: anyone can run one. It can't
reach the user's own network, stall or flood a payout, crash it with an odd
answer, or plant text in the results. And nothing in the environment steers
the connections (one of them carries the API key). All offline."""

from __future__ import annotations

import socket

import httpcore
import httpx
import pytest

from kesa.backends import base
from kesa.backends.blink import BlinkBackend
from kesa.config import Config
from kesa.models import Outcome
from kesa.planner import build_plan

from conftest import FakeBackend


class FakeResp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.is_redirect = False
        self.headers = {}

    def json(self):
        return self._payload


class Client:
    """GET answers for LNURL (a list of answers, in order); POST for Blink."""

    def __init__(self, gets=(), post=None):
        self.gets = list(gets)
        self.urls = []
        self.post_answer = post

    def request(self, method, url, **kw):
        self.urls.append(url)
        return self.gets.pop(0)

    def post(self, *a, **k):
        return self.post_answer

    def close(self):
        pass


@pytest.fixture(autouse=True)
def _public(monkeypatch):
    monkeypatch.setattr(base, "_host_is_public", lambda host: True)


def _backend(client):
    be = BlinkBackend(Config(api_key="k", wallet_id="w"), client=client)
    be._sleep = lambda _s: None
    be.reconcile = False
    return be


# --------------------------------------------------------------------------- #
# Where Kesa will connect.                                                    #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("ip,public", [
    ("8.8.8.8", True), ("2001:4860:4860::8888", True),
    ("127.0.0.1", False), ("10.0.0.1", False), ("192.168.1.1", False),
    ("169.254.169.254", False), ("100.64.0.1", False), ("100.100.100.100", False),
    ("::1", False), ("::ffff:127.0.0.1", False), ("fd00::1", False), ("0.0.0.0", False),
    ("224.0.0.1", False), ("not an ip", False),
    ("64:ff9b::7f00:1", False), ("64:ff9b::a00:5", False),     # NAT64 to 127/10
    ("64:ff9b::808:808", True), ("64:ff9b:1::1", False),       # NAT64 to 8.8.8.8; local
])
def test_only_global_addresses_count_as_public(ip, public):
    assert base._ip_is_public(ip) is public


def test_the_connection_goes_to_the_address_that_was_checked(monkeypatch):
    # A name that resolves to a public address is connected to by THAT address,
    # so it can't switch to a local one between the check and the connect.
    monkeypatch.setattr(base.socket, "getaddrinfo",
                        lambda h, p, *a, **k: [(socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))])
    seen = []
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp",
                        lambda self, host, port, **kw: seen.append((host, port)))
    base._PublicOnlyNetwork().connect_tcp("payee.example", 443)
    assert seen == [("93.184.216.34", 443)]


def test_a_name_pointing_anywhere_local_is_never_connected_to(monkeypatch):
    monkeypatch.setattr(base.socket, "getaddrinfo",
                        lambda h, p, *a, **k: [(socket.AF_INET, 0, 0, "", ("93.184.216.34", 0)),
                                               (socket.AF_INET, 0, 0, "", ("127.0.0.1", 0))])
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp",
                        lambda *a, **k: pytest.fail("must not connect"))
    with pytest.raises(httpcore.ConnectError):
        base._PublicOnlyNetwork().connect_tcp("rebind.example", 443)


def test_each_checked_address_is_tried_in_turn(monkeypatch):
    monkeypatch.setattr(base.socket, "getaddrinfo", lambda h, p, *a, **k: [
        (socket.AF_INET6, 0, 0, "", ("2001:db8:1::1", 0, 0, 0)),
        (socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))])
    monkeypatch.setattr(base, "_ip_is_public", lambda ip: True)
    tried = []

    def connect(self, host, port, **kw):
        tried.append(host)
        if ":" in host:
            raise httpcore.ConnectError("no IPv6 route")
        return object()
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    base._PublicOnlyNetwork().connect_tcp("payee.example", 443)
    assert tried == ["2001:db8:1::1", "93.184.216.34"]


def test_headers_trickled_out_run_out_of_time(monkeypatch):
    # The limit covers the status line and headers too, not just the body.
    now = [0.0]
    monkeypatch.setattr(base.time, "monotonic", lambda: now[0])

    class Slow:
        def read(self, n, timeout=None):
            now[0] += 5.0
            return b"X-Slow: 1\r\n"

        def write(self, buf, timeout=None):
            pass
    stream = base._DeadlineStream(Slow())
    stream.write(b"GET / HTTP/1.1\r\n\r\n")
    with pytest.raises(httpcore.ReadTimeout):
        for _ in range(10):
            stream.read(4096)
    stream.write(b"GET /again HTTP/1.1\r\n\r\n")       # a new request: a new limit
    stream.read(4096)


def test_plain_http_hops_are_refused():
    client = Client()
    be = _backend(client)
    assert be._safe_get("http://payee.example/.well-known/lnurlp/a") is None
    redirect = FakeResp(302, {})
    redirect.is_redirect = True
    redirect.headers = {"location": "http://payee.example/cb"}
    client.gets = [redirect]
    assert be._safe_get("https://payee.example/x") is None
    assert client.urls == ["https://payee.example/x"]          # the http hop never ran


# --------------------------------------------------------------------------- #
# Answers that are too big, too slow, compressed or oddly shaped.              #
# --------------------------------------------------------------------------- #
class _Stream(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    def __iter__(self):
        yield from self.chunks


def _payee_answer(monkeypatch, response):
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, req: response)
    return base._PayeeTransport().handle_request(httpx.Request("GET", "https://p.example/"))


def test_a_compressed_answer_is_decoded_within_the_cap(monkeypatch):
    import gzip
    body = b'{"tag": "payRequest"}'
    resp = _payee_answer(monkeypatch, httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, stream=_Stream([gzip.compress(body)])))
    assert resp.read() == body and "content-encoding" not in resp.headers


def test_a_compression_bomb_is_refused(monkeypatch):
    import gzip
    bomb = gzip.compress(b"0" * (base.LNURL_MAX_BYTES * 20))     # small, expands hugely
    assert len(bomb) < base.LNURL_MAX_BYTES
    with pytest.raises(httpx.ReadError):
        _payee_answer(monkeypatch, httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=_Stream([bomb])))


def test_other_compressions_are_refused(monkeypatch):
    with pytest.raises(httpx.DecodingError):
        _payee_answer(monkeypatch, httpx.Response(200, headers={"Content-Encoding": "br"},
                                                  stream=_Stream([b"x"])))


def test_an_answer_past_the_size_cap_is_cut_off(monkeypatch):
    big = [b"x" * 65536] * ((base.LNURL_MAX_BYTES // 65536) + 2)
    resp = _payee_answer(monkeypatch, httpx.Response(200, stream=_Stream(big)))
    with pytest.raises(httpx.ReadError):
        resp.read()


def test_a_slow_answer_runs_out_of_time(monkeypatch):
    clock = iter([0.0, 0.0, base.LNURL_DEADLINE + 1])
    monkeypatch.setattr(base.time, "monotonic", lambda: next(clock))
    resp = _payee_answer(monkeypatch, httpx.Response(200, stream=_Stream([b"a", b"b"])))
    with pytest.raises(httpx.ReadTimeout):
        resp.read()


def test_the_payee_connection_asks_only_for_what_it_can_cap(monkeypatch):
    sent = {}

    def handle(self, req):
        sent["enc"] = req.headers.get("Accept-Encoding")
        return httpx.Response(200, stream=_Stream([b"{}"]))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    base._PayeeTransport().handle_request(httpx.Request("GET", "https://p.example/"))
    assert sent["enc"] == "gzip, deflate, identity"


@pytest.mark.parametrize("answer", [[], "text", 5, {"tag": "payRequest", "callback": 7}])
def test_an_odd_lnurl_answer_fails_the_row_not_the_payout(answer):
    be = _backend(Client([FakeResp(200, answer)]))
    assert be.resolve("a@payee.example").ok is False


@pytest.mark.parametrize("answer", [[], {"pr": 12}, {"pr": ["x"]}])
def test_an_odd_invoice_answer_is_a_failure(answer):
    meta = {"tag": "payRequest", "callback": "https://payee.example/cb",
            "minSendable": 1000, "maxSendable": 10**9}
    be = _backend(Client([FakeResp(200, meta), FakeResp(200, answer)]))
    pr, why = be.resolve_to_bolt11("a@payee.example", 21)
    assert pr is None and why


def test_a_resolve_that_raises_fails_one_row(tmp_path):
    from kesa.models import PayoutRow

    class Raises(FakeBackend):
        def resolve(self, address):
            if address.startswith("bad"):
                raise AttributeError("'list' object has no attribute 'get'")
            return super().resolve(address)
    rows = [PayoutRow(address="bad@payee.example", amount_sats=21, line_no=1),
            PayoutRow(address="ok@payee.example", amount_sats=21, line_no=2)]
    plan = build_plan(rows, Raises(), {}, resolve=True)
    assert [i.valid for i in plan.items] == [False, True]


def test_a_payees_reason_is_plain_and_short():
    reason = "\x1b[2J✅ paid (tx abc)‮" + "y" * 500
    meta = {"tag": "payRequest", "callback": "https://payee.example/cb",
            "minSendable": 1000, "maxSendable": 10**9}
    be = _backend(Client([FakeResp(200, meta), FakeResp(200, {"status": "ERROR",
                                                               "reason": reason})]))
    _pr, why = be.resolve_to_bolt11("a@payee.example", 21)
    assert "\x1b" not in why and "‮" not in why and len(why) < 260


# --------------------------------------------------------------------------- #
# The environment can't steer the connections.                                #
# --------------------------------------------------------------------------- #
def test_no_proxy_or_tls_settings_come_from_the_environment(monkeypatch, tmp_path):
    keylog = tmp_path / "keys.log"
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog))
    be = BlinkBackend(Config(api_key="k", wallet_id="w"))
    try:
        assert be.client._trust_env is False and be.payee_client._trust_env is False
        ctx = base._tls_context()
        assert ctx.keylog_filename is None and not keylog.exists()   # never even opened
        assert ctx.verify_mode == base.ssl.CERT_REQUIRED and ctx.check_hostname
    finally:
        be.close()


# --------------------------------------------------------------------------- #
# Blink's own answers, oddly shaped.                                          #
# --------------------------------------------------------------------------- #
def test_an_unreadable_balance_answer_is_no_balance():
    class Bad(FakeResp):
        def json(self):
            raise ValueError("not json")
    assert _backend(Client(post=Bad(200, None))).balance() is None
    assert _backend(Client(post=FakeResp(200, ["x"]))).balance() is None
    odd = {"data": {"me": {"defaultAccount": {"wallets": ["x", 5]}}}}
    assert _backend(Client(post=FakeResp(200, odd))).balance() is None


def test_deflate_with_or_without_its_header_and_a_cut_short_gzip(monkeypatch):
    import gzip
    import zlib
    body = b'{"pr": "lnbc50n1x"}'
    raw = zlib.compressobj(wbits=-15)
    raw_deflate = raw.compress(body) + raw.flush()
    for packed in (zlib.compress(body), raw_deflate):
        resp = _payee_answer(monkeypatch, httpx.Response(
            200, headers={"Content-Encoding": "deflate"}, stream=_Stream([packed])))
        assert resp.read() == body
    cut = gzip.compress(body)[:-6]
    with pytest.raises(httpx.DecodingError, match="cut short"):
        _payee_answer(monkeypatch, httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=_Stream([cut])))
