"""A small, synchronous Nostr relay connection (NIP-01 over a websocket).

Built on ``wsproto`` (a sans-I/O websocket library from the h11 authors; h11
is already here through httpcore), so this file owns the socket: what it
connects to, the TLS settings, and every time limit.

  * ``wss://`` only. The relay is the one in the user's own connection string
    (``nostr.relay_url_ok``). Its name is resolved here and each address is
    tried in turn; TLS checks the certificate against certifi's roots for that
    name (``base._tls_context``: TLS 1.2+, no SSLKEYLOGFILE).
  * Nothing from the environment steers it: no proxy variables, no system
    proxy, no certificate overrides.
  * No websocket extensions (no compression, so no decompression bombs). A
    message larger than MAX_MESSAGE ends the connection.
  * Every read has a deadline; a slow relay can't hold a call open.

What goes over it is signed and end-to-end encrypted between Kesa and the
wallet (NIP-47): a relay can drop, delay or replay events, but it can't read
or forge them. The connection secret itself never leaves this computer.
"""

from __future__ import annotations

import json
import socket
import ssl
import time
from typing import Callable, Optional
from urllib.parse import urlsplit

from wsproto import ConnectionType, WSConnection
from wsproto.events import (AcceptConnection, CloseConnection, Message, Ping,
                            RejectConnection, RejectData, Request, TextMessage,
                            BytesMessage)

from .base import _tls_context
from .nostr import relay_url_ok

MAX_MESSAGE = 256 * 1024          # one relay message; NWC replies are far smaller
CONNECT_TIMEOUT = 10.0            # seconds: TCP + TLS + the websocket handshake
_READ_CHUNK = 65536


class RelayError(Exception):
    """The relay connection failed or closed. Its message names no secret."""


class RelayRefused(RelayError):
    """The relay answered, and said no (a refused connection or subscription):
    asking again at once won't change its mind."""


class RelayConnection:
    """One websocket to one relay. ``send`` a NIP-01 message (a list), ``recv``
    the next one (a list) or None when ``timeout`` passes first."""

    def __init__(self, url: str, *, connect_timeout: float = CONNECT_TIMEOUT,
                 tls_context: Optional[Callable[[], ssl.SSLContext]] = None,
                 open_socket: Optional[Callable] = None):
        if not relay_url_ok(url):
            raise RelayError("Kesa only connects to a relay over wss://.")
        self.url = url
        parts = urlsplit(url)
        self.host = parts.hostname or ""
        self.port = parts.port or 443
        self._target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        self._connect_timeout = connect_timeout
        self._tls_context = tls_context or _tls_context
        self._open_socket = open_socket or _open_tcp
        self._sock = None
        self._ws: Optional[WSConnection] = None
        self._parts: list = []
        self._size = 0
        self._pending: list = []           # complete messages already read
        self.closed = True

    # -- lifecycle ---------------------------------------------------------
    def open(self) -> None:
        deadline = time.monotonic() + self._connect_timeout
        try:
            raw = self._open_socket(self.host, self.port, self._connect_timeout)
            try:
                raw.settimeout(max(0.1, deadline - time.monotonic()))
                sock = self._tls_context().wrap_socket(raw, server_hostname=self.host)
            except BaseException:
                raw.close()
                raise
        except (OSError, ssl.SSLError) as exc:
            raise RelayError(f"Couldn't connect to the relay ({type(exc).__name__}).") from exc
        self._sock = sock
        self._ws = WSConnection(ConnectionType.CLIENT)
        host = f"[{self.host}]" if ":" in self.host else self.host
        if self.port != 443:
            host = f"{host}:{self.port}"
        try:
            self._sock.sendall(self._ws.send(Request(host=host, target=self._target)))
            while True:
                events = self._read_events(deadline)
                for i, event in enumerate(events):
                    if isinstance(event, AcceptConnection):
                        self.closed = False
                        self._handle(events[i + 1:])    # anything sent right after
                        return
                    if isinstance(event, (RejectConnection, RejectData)):
                        raise RelayRefused("The relay refused the connection.")
        except RelayError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise RelayError(f"Couldn't connect to the relay ({type(exc).__name__}).") from exc

    def close(self) -> None:
        self.closed = True
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                if self._ws is not None:
                    sock.sendall(self._ws.send(CloseConnection(code=1000)))
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

    def _close_quietly(self) -> None:
        """The relay closed: answer its close frame and drop the socket."""
        try:
            if self._sock is not None and self._ws is not None:
                self._sock.sendall(self._ws.send(CloseConnection(code=1000)))
        except Exception:
            pass
        self._ws = None
        self.close()

    # -- messages ----------------------------------------------------------
    def send(self, message: list) -> None:
        """Send one NIP-01 message. Raises RelayError if it could not be
        written (it may or may not have reached the relay)."""
        if self.closed or self._sock is None:
            raise RelayError("The relay connection is closed.")
        data = json.dumps(message, separators=(",", ":"), ensure_ascii=False)
        try:
            self._sock.settimeout(self._connect_timeout)
            self._sock.sendall(self._ws.send(Message(data=data)))
        except Exception as exc:
            self.close()
            raise RelayError(f"The relay connection dropped ({type(exc).__name__}).") from exc

    def recv(self, timeout: float) -> Optional[list]:
        """The next message from the relay that is a JSON list, or None when
        ``timeout`` seconds pass first. Anything else it sends is skipped.
        Raises RelayError when the connection closes or misbehaves."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            while self._pending:
                text = self._pending.pop(0)
                try:
                    msg = json.loads(text)
                except (ValueError, RecursionError):   # junk, or nested too deep
                    continue
                if isinstance(msg, list) and msg and isinstance(msg[0], str):
                    return msg
            if self.closed or self._sock is None:
                raise RelayError("The relay connection is closed.")
            if time.monotonic() >= deadline:
                return None
            try:
                self._handle(self._read_events(deadline, quiet_timeout=True))
            except RelayError:
                self.close()
                raise

    def _handle(self, events: list) -> None:
        """Collect complete text messages and answer pings. A close from the
        relay ends the connection; messages that came before it are kept, so
        ``recv`` still returns them first."""
        for event in events:
            if isinstance(event, TextMessage):
                self._add_part(event.data)
                if event.message_finished:
                    self._pending.append("".join(self._parts))
                    self._parts, self._size = [], 0
            elif isinstance(event, BytesMessage):
                self._size += len(event.data)       # not NIP-01: dropped
                if self._size > MAX_MESSAGE:
                    self.close()
                    raise RelayError("The relay sent too much at once.")
                if event.message_finished:
                    self._parts, self._size = [], 0
            elif isinstance(event, Ping):
                try:
                    self._sock.sendall(self._ws.send(event.response()))
                except Exception as exc:
                    self.close()
                    raise RelayError("The relay connection dropped.") from exc
            elif isinstance(event, CloseConnection):
                self._close_quietly()
                return

    def _add_part(self, data: str) -> None:
        self._size += len(data)
        if self._size > MAX_MESSAGE:
            self.close()
            raise RelayError("The relay sent too much at once.")
        self._parts.append(data)

    def _read_events(self, deadline: float, quiet_timeout: bool = False) -> list:
        """Read once from the socket (until ``deadline``) and return the
        websocket events it completes. A timeout returns [] when
        ``quiet_timeout``, else raises RelayError."""
        left = deadline - time.monotonic()
        if left <= 0:
            if quiet_timeout:
                return []
            raise RelayError("The relay took too long to answer.")
        try:
            self._sock.settimeout(left)
            data = self._sock.recv(_READ_CHUNK)
        except (socket.timeout, TimeoutError):
            if quiet_timeout:
                return []
            raise RelayError("The relay took too long to answer.")
        except (OSError, ssl.SSLError) as exc:
            raise RelayError(f"The relay connection dropped ({type(exc).__name__}).") from exc
        if not data:
            raise RelayError("The relay closed the connection.")
        try:
            self._ws.receive_data(data)
            return list(self._ws.events())
        except Exception as exc:
            raise RelayError("The relay sent something that isn't a websocket.") from exc


def _open_tcp(host: str, port: int, timeout: float) -> socket.socket:
    """A TCP connection to ``host``: its addresses are looked up once and
    tried in turn, all within ``timeout`` seconds in total (a name with many
    unreachable addresses can't stretch one connect). Never a proxy."""
    deadline = time.monotonic() + timeout
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    last: Optional[Exception] = None
    for family, kind, proto, _name, addr in infos:
        # Never above the whole budget: on a coarse clock deadline - now can
        # come out a hair over ``timeout`` (0.6000000000000227 for 0.6).
        left = min(timeout, deadline - time.monotonic())
        if left <= 0:
            break
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(left)
            sock.connect(addr)
            return sock
        except OSError as exc:
            last = exc
            sock.close()
    raise last or TimeoutError("the relay took too long to answer")
