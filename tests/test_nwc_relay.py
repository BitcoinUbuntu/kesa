"""The relay connection (kesa/backends/relay.py) against a local websocket
server on 127.0.0.1. TLS is swapped for a pass-through here (the TLS context
itself is base._tls_context, tested with the Blink connection); the websocket
handshake, framing, pings, limits and time limits are the real code."""

from __future__ import annotations

import json
import socket
import threading

import pytest
from wsproto import ConnectionType, WSConnection
from wsproto.events import (AcceptConnection, CloseConnection, Message, Ping, Pong,
                            RejectConnection, Request, TextMessage)

from kesa.backends import relay as relay_mod
from kesa.backends.relay import MAX_MESSAGE, RelayConnection, RelayError


class _NoTLS:
    def wrap_socket(self, sock, server_hostname=None):
        assert server_hostname == "relay.test"
        return sock


class Server:
    """A one-connection websocket server running ``script(ws, send, recv)``."""

    def __init__(self, script, reject=False):
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.got = []
        self.request = None
        self.script, self.reject = script, reject
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        conn, _ = self.listener.accept()
        conn.settimeout(5)
        ws = WSConnection(ConnectionType.SERVER)

        def send(event):
            conn.sendall(ws.send(event))

        def events():
            data = conn.recv(65536)
            if not data:
                return None
            ws.receive_data(data)
            return list(ws.events())
        try:
            while True:
                evs = events()
                req = next((e for e in evs or [] if isinstance(e, Request)), None)
                if req is not None:
                    self.request = req
                    if self.reject:
                        send(RejectConnection(status_code=403))
                        return
                    send(AcceptConnection())
                    break

            def recv():
                while True:
                    evs = events()
                    if evs is None:
                        return None
                    for e in evs:
                        if isinstance(e, TextMessage):
                            self.got.append(json.loads(e.data))
                            return self.got[-1]
                        if isinstance(e, Pong):
                            self.got.append("pong")
                            return "pong"
            self.script(send, recv)
        except Exception:
            pass
        finally:
            conn.close()
            self.listener.close()

    def client(self, **kw) -> RelayConnection:
        return RelayConnection(f"wss://relay.test:{self.port}/v1", tls_context=_NoTLS,
                               open_socket=lambda h, p, t: socket.create_connection(
                                   ("127.0.0.1", p), timeout=t), **kw)


def _text(obj) -> Message:
    return Message(data=json.dumps(obj))


def test_handshake_send_and_receive():
    def script(send, recv):
        msg = recv()
        send(_text(["EOSE", msg[1]]))
        send(_text(["NOTICE", "hi"]))
    srv = Server(script)
    c = srv.client()
    c.open()
    assert srv.request.target == "/v1" and srv.request.host == f"relay.test:{srv.port}"
    assert not srv.request.extensions                 # no compression offered
    c.send(["REQ", "s1", {"kinds": [23195]}])
    assert c.recv(5) == ["EOSE", "s1"]
    assert c.recv(5) == ["NOTICE", "hi"]
    c.close()


def test_pings_are_answered_and_junk_is_skipped():
    def script(send, recv):
        send(Ping(payload=b"x"))
        assert recv() == "pong"
        send(Message(data="not json"))
        send(_text({"not": "a list"}))
        send(_text([1, 2]))
        send(_text(["OK", "id", True, ""]))
    srv = Server(script)
    c = srv.client()
    c.open()
    assert c.recv(5) == ["OK", "id", True, ""]


def test_a_quiet_relay_times_out_to_none():
    gate = threading.Event()

    def script(send, recv):
        gate.wait(5)
    srv = Server(script)
    c = srv.client()
    c.open()
    assert c.recv(0.3) is None
    gate.set()


def test_messages_before_a_close_are_still_read_then_it_raises():
    def script(send, recv):
        send(_text(["EVENT", "s", {"id": "x"}]))
        send(CloseConnection(code=1000))
    srv = Server(script)
    c = srv.client()
    c.open()
    assert c.recv(5) == ["EVENT", "s", {"id": "x"}]
    with pytest.raises(RelayError):
        c.recv(5)
    assert c.closed


def test_an_oversized_message_ends_the_connection():
    def script(send, recv):
        send(Message(data="[" + '"x",' * (MAX_MESSAGE // 4) + '"y"]'))
    srv = Server(script)
    c = srv.client()
    c.open()
    with pytest.raises(RelayError, match="too much"):
        c.recv(5)
    assert c.closed


def test_a_refused_handshake_raises():
    srv = Server(lambda send, recv: None, reject=True)
    with pytest.raises(RelayError, match="refused"):
        srv.client().open()


def test_a_dead_port_raises_a_plain_error():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    c = RelayConnection(f"wss://relay.test:{port}", tls_context=_NoTLS,
                        open_socket=lambda h, p, t: socket.create_connection(
                            ("127.0.0.1", p), timeout=t), connect_timeout=2)
    with pytest.raises(RelayError):
        c.open()


def test_sending_on_a_closed_connection_raises():
    c = RelayConnection("wss://relay.test")
    with pytest.raises(RelayError):
        c.send(["REQ"])


@pytest.mark.parametrize("url", ["ws://relay.test", "https://relay.test", "wss://u:p@relay.test"])
def test_only_wss_relays(url):
    with pytest.raises(RelayError):
        RelayConnection(url)


def test_no_proxy_or_environment_is_consulted(monkeypatch):
    # The TCP connection is made by hand to the relay's own address: proxy
    # variables are never read.
    seen = []
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:9")

    def fake_getaddrinfo(host, port, type=0):
        seen.append((host, port))
        raise OSError("stop here")
    monkeypatch.setattr(relay_mod.socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(RelayError):
        RelayConnection("wss://relay.getalby.com/v1").open()
    assert seen == [("relay.getalby.com", 443)]
