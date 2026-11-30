"""The 29 Nov audit's L5-L7 and I1-I10: a local client can't hold the closed
app open, silence can't push NWC down to NIP-04 (a NIP-04-only wallet still
works), the build installs only hash-checked files, and the smaller hardening
items. All offline: fake backends, a fake wallet and relay, temp folders."""

from __future__ import annotations

import http.client
import json
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from kesa import cli, desktop, keystore, serve as serve_mod, split
from kesa.backends import base, nostr
from kesa.backends.blink import BlinkBackend
from kesa.backends.nwc import KIND_INFO
from kesa.config import Config
from kesa.csv_io import CsvError, parse_payouts, parse_sats
from kesa.models import Outcome
from kesa.runlock import results_lock
from kesa.serve import HOST, RunManager, build_server

from conftest import app_cookie
from nwc_fakes import make_backend, world

ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- #
# L5: a slow local client can't hold the app open                             #
# --------------------------------------------------------------------------- #
@pytest.fixture
def httpd(tmp_path):
    server = build_server(port=0, config_path=tmp_path / "kesa.toml",
                          key_file=tmp_path / "kesa.key.enc")
    server.daemon_threads = False                 # as the desktop app runs it
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.closing = True
        for sock in list(server._conns):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        server.server_close()
        t.join(timeout=5)


def _connect(server) -> socket.socket:
    s = socket.create_connection((HOST, server.server_address[1]), timeout=5)
    return s


class _Drip:
    """A client that sends one header byte every ``every`` seconds, for ever."""

    def __init__(self, server, every=0.1):
        self.sock = _connect(server)
        self.every = every
        self.closed_by_server = threading.Event()
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        data = b"GET / HTTP/1.1\r\nX-Slow: " + b"a" * 10_000
        for b in data:
            if self._stop.wait(self.every):
                return
            try:
                self.sock.send(bytes([b]))
            except OSError:
                self.closed_by_server.set()
                return
        self.closed_by_server.set()

    def stop(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


def _wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def _states(server):
    with server._conns_cv:
        return sorted(server._conns.values())


def test_a_dripping_client_is_cut_off_at_the_request_deadline(httpd, monkeypatch):
    monkeypatch.setattr(serve_mod, "REQUEST_DEADLINE", 0.6)
    drip = _Drip(httpd)
    try:
        assert _wait_for(lambda: httpd.connection_count() == 1)
        t0 = time.monotonic()
        # Bytes keep arriving well inside the idle timeout, yet the request
        # as a whole is out of time: the server ends it.
        assert _wait_for(lambda: httpd.connection_count() == 0, timeout=5)
        assert time.monotonic() - t0 < 3
    finally:
        drip.stop()


def test_closing_drops_a_waiting_connection_when_no_run(httpd):
    drip = _Drip(httpd)
    try:
        assert _wait_for(lambda: _states(httpd) == ["waiting"])
        httpd.shutdown()
        t0 = time.monotonic()
        httpd.drop_waiting(0.2, lambda: True)
        assert _wait_for(lambda: httpd.connection_count() == 0, timeout=3)
        assert time.monotonic() - t0 < 3              # not the 60 s deadline
    finally:
        drip.stop()


def test_closing_drops_nothing_while_a_run_is_in_flight(httpd):
    sock = _connect(httpd)
    try:
        sock.send(b"GET /static/app.js HTTP/1.1\r\n")
        assert _wait_for(lambda: _states(httpd) == ["waiting"])
        httpd.shutdown()
        httpd.drop_waiting(0.2, lambda: False)        # a run is sending
        assert _states(httpd) == ["waiting"]          # left alone
        sock.send(f"Host: 127.0.0.1:{httpd.server_address[1]}\r\n\r\n".encode())
        assert sock.recv(64).startswith(b"HTTP/1.")   # and still answered
    finally:
        sock.close()


def test_a_request_being_handled_is_never_dropped(httpd):
    port = httpd.server_address[1]
    sock = _connect(httpd)
    try:
        sock.send((f"POST /settings HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                   f"Cookie: {app_cookie(port)}\r\n"
                   "Content-Type: application/x-www-form-urlencoded\r\n"
                   "Content-Length: 20\r\n\r\n0123456789").encode())
        assert _wait_for(lambda: _states(httpd) == ["busy"])
        httpd.shutdown()
        httpd.drop_waiting(0.2, lambda: True)
        assert _states(httpd) == ["busy"]
        sock.send(b"0123456789")                      # the rest of the body
        assert sock.recv(64).startswith(b"HTTP/1.")
    finally:
        sock.close()


def _closed(sock) -> bool:
    sock.settimeout(3)
    try:
        return sock.recv(16) == b""
    except (ConnectionResetError, ConnectionAbortedError):
        return True


def test_idle_sockets_cant_lock_the_window_out(httpd, monkeypatch):
    """At the cap, a new connection closes the oldest one that has waited a
    while for its request: a program holding idle sockets can't keep the
    window out."""
    monkeypatch.setattr(serve_mod, "EVICT_AFTER", 0.3)
    httpd.max_connections = 3
    idle = [_connect(httpd) for _ in range(3)]
    try:
        assert _wait_for(lambda: _states(httpd) == ["waiting"] * 3)
        time.sleep(0.4)
        status, _, _ = _req(httpd, "GET", "/static/app.js")    # the window's request
        assert status == 200
        assert _closed(idle[0])                              # the oldest made room
        assert _wait_for(lambda: httpd.connection_count() <= 3)   # once it has closed
    finally:
        for s in idle:
            s.close()


def test_a_flood_of_new_connections_is_refused_not_the_older_ones(httpd, monkeypatch):
    monkeypatch.setattr(serve_mod, "EVICT_AFTER", 30)
    httpd.max_connections = 2
    held = [_connect(httpd) for _ in range(2)]
    try:
        assert _wait_for(lambda: _states(httpd) == ["waiting"] * 2)
        fresh = _connect(httpd)
        assert _closed(fresh)                    # none has waited long: refused
        fresh.close()
        assert _states(httpd) == ["waiting"] * 2
    finally:
        for s in held:
            s.close()


def test_the_cap_never_cuts_a_request_being_handled(httpd):
    httpd.max_connections = 1
    port = httpd.server_address[1]
    busy = _connect(httpd)
    try:
        busy.send((f"POST /settings HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                   f"Cookie: {app_cookie(port)}\r\n"
                   "Content-Type: application/x-www-form-urlencoded\r\n"
                   "Content-Length: 20\r\n\r\n0123456789").encode())
        assert _wait_for(lambda: _states(httpd) == ["busy"])
        extra = _connect(httpd)
        assert _closed(extra)                                # refused, not the busy one
        extra.close()
        assert _states(httpd) == ["busy"]
        busy.send(b"0123456789")
        assert busy.recv(64).startswith(b"HTTP/1.")
    finally:
        busy.close()


def test_stop_server_is_not_held_by_a_dripping_client(tmp_path):
    rm = RunManager()
    server = build_server(port=0, config_path=tmp_path / "kesa.toml", run_manager=rm)
    server.daemon_threads = False
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    drip = _Drip(server)
    try:
        assert _wait_for(lambda: server.connection_count() == 1)
        t0 = time.monotonic()
        desktop.stop_server(server, rm, poll=0.01, grace=0.2)
        assert time.monotonic() - t0 < 5
    finally:
        drip.stop()


# --------------------------------------------------------------------------- #
# L6: a relay can't push NWC down to NIP-04 (and a NIP-04-only wallet works)  #
# --------------------------------------------------------------------------- #
def _encryptions(wallet):
    return [(nostr.tag_values(ev, "encryption") or ["nip04"])[0] for ev in wallet.requests]


@pytest.mark.parametrize("methods", [
    ("pay_invoice", "get_balance", "get_info", "lookup_invoice"),
    ("pay_invoice", "get_balance", "lookup_invoice"),     # no get_info: asked by balance
])
@pytest.mark.parametrize("unreadable", ["silent", "refuse"])
@pytest.mark.parametrize("offered", ["nip04", None])      # no tag means NIP-04
def test_a_nip04_only_wallet_is_asked_in_nip04_straight_away(methods, unreadable, offered):
    """Minibits: its signed info event offers only NIP-04, and it ignores a
    NIP-44 request. Kesa asks in NIP-04 from the start, connects and pays."""
    clock, wallet, relay = world(encryption=offered, methods=methods)
    wallet.supports_only = {"nip04"}
    wallet.unreadable_action = unreadable
    be = make_backend(wallet, relay, clock)
    assert be.check_connection()["encryption"] == "nip04"
    p = wallet.invoice(1)
    res = be.pay_prepared(p, "bob@example.com", 1)
    assert res.outcome is Outcome.SUCCESS and wallet.paid_count == 1
    assert set(_encryptions(wallet)) == {"nip04"}         # never a NIP-44 request


def test_a_wallet_offering_both_is_asked_in_nip44():
    clock, wallet, relay = world(encryption="nip04 nip44_v2")
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 1_000_000
    p = wallet.invoice(1000)
    assert be.pay_prepared(p, "bob@example.com", 1000).outcome is Outcome.SUCCESS
    assert be.encryption == "nip44_v2"
    assert set(_encryptions(wallet)) == {"nip44_v2"}


def test_an_encryption_tag_with_separate_values_is_read_in_full():
    clock, wallet, relay = world(encryption=None)
    wallet.info = lambda: nostr.sign_event(
        wallet.secret, KIND_INFO, [["encryption", "nip04", "nip44_v2"]],
        " ".join(wallet.methods), int(clock.t) - 60)
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 1_000_000
    assert be.encryption == "nip44_v2"
    assert set(_encryptions(wallet)) == {"nip44_v2"}


@pytest.mark.parametrize("action", ["wrong_preimage", "other_author", "no_preimage"])
def test_a_replayed_old_nip04_only_info_event_means_nip04_answers_still_proven(action):
    """The documented limit: a relay hands over an older info event (NIP-04
    only) for a wallet that now reads NIP-44 too. Kesa uses NIP-04; a payment
    still counts as paid only with the wallet's signed preimage."""
    clock, wallet, relay = world(encryption="nip04")      # the wallet reads both
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 1_000_000
    assert be.encryption == "nip04"
    p = wallet.invoice(1000)
    assert be.pay_prepared(p, "bob@example.com", 1000).outcome is Outcome.SUCCESS
    wallet.pay_action = action
    q = wallet.invoice(1000)
    assert be.pay_prepared(q, "bob@example.com", 1000).outcome is not Outcome.SUCCESS
    assert set(_encryptions(wallet)) == {"nip04"}


def test_a_replayed_nip04_info_event_for_a_nip44_only_wallet_moves_up():
    """The wallet has since dropped NIP-04 and refuses it: Kesa moves up to
    NIP-44 (never down) and connects."""
    clock, wallet, relay = world(encryption="nip04")
    wallet.supports_only = {"nip44_v2"}
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 1_000_000
    assert be.encryption == "nip44_v2"
    assert _encryptions(wallet)[0] == "nip04" and _encryptions(wallet)[-1] == "nip44_v2"


def test_a_replayed_nip04_info_event_for_a_silent_nip44_only_wallet_fails_plainly():
    clock, wallet, relay = world(encryption="nip04")
    wallet.supports_only = {"nip44_v2"}
    wallet.unreadable_action = "silent"
    be = make_backend(wallet, relay, clock)
    assert be.balance() is None
    assert "didn't answer" in be.last_error and "No answer from" not in be.last_error
    p = wallet.invoice(1000)
    res = be.pay_prepared(p, "bob@example.com", 1000)
    assert res.outcome is Outcome.FAILURE and "Nothing was sent" in res.error
    assert relay.publishes_of("pay_invoice") == 0


@pytest.mark.parametrize("offered,info_event", [("nip44_v2 nip04", True),
                                                ("nip44_v2", True),
                                                (None, False)])
def test_silence_on_nip44_never_downgrades_and_says_so_plainly(offered, info_event):
    """A wallet that ignores NIP-44 while its info event offers NIP-44 (or
    there is none): Kesa never switches to NIP-04 and says the wallet didn't
    answer, once, not as a failed balance read."""
    clock, wallet, relay = world(encryption=offered, info_event=info_event)
    wallet.supports_only = {"nip04"}
    wallet.unreadable_action = "silent"
    be = make_backend(wallet, relay, clock)
    assert be.balance() is None
    assert be.last_error.startswith("The wallet didn't answer over relay.test.")
    assert be.encryption == "nip44_v2"
    assert set(_encryptions(wallet)) == {"nip44_v2"}


@pytest.mark.parametrize("odd", [
    {"result_type": "info", "error": None, "result": {}},
    {"result_type": "get_info", "error": {"code": "OTHER", "message": "x"}, "result": {}},
])
def test_an_odd_nip04_answer_is_no_reason_to_move_up(odd):
    """A NIP-04-only wallet's sloppy get_info answer keeps NIP-04: only its
    own refusal of the encryption, or an unreadable answer, moves Kesa up."""
    clock, wallet, relay = world(encryption="nip04")
    wallet.supports_only = {"nip04"}
    wallet.unreadable_action = "silent"
    wallet._get_info = lambda ev, enc, params: [wallet.reply(ev, enc, odd)]
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 1_000_000
    assert be.encryption == "nip04"
    assert set(_encryptions(wallet)) == {"nip04"}


def test_a_nip44_only_wallet_answering_in_nip04_is_named_plainly():
    clock, wallet, relay = world(encryption="nip44_v2")
    wallet.supports_only = {"nip04"}                      # contradicts its info event
    be = make_backend(wallet, relay, clock)
    assert be.balance() is None
    assert be.last_error == "This wallet uses an encryption Kesa doesn't support."
    assert set(_encryptions(wallet)) == {"nip44_v2"}


def test_a_relay_that_fails_after_the_info_event_is_named_as_the_relay():
    clock, wallet, relay = world()
    be = make_backend(wallet, relay, clock)
    real = be._fetch_info

    def then_refuse():
        info = real()
        relay.refuse_subs = True
        return info
    be._fetch_info = then_refuse
    assert be.balance() is None
    assert be.last_error.startswith("Couldn't reach the wallet over relay.test (")
    assert relay.publishes_of("get_info") == 0


def test_an_odd_answer_the_wallet_sealed_with_nip44_is_no_reason_for_nip04():
    clock, wallet, relay = world(encryption="nip44_v2 nip04")
    wallet._get_info = lambda ev, enc, params: [wallet.reply(
        ev, enc, {"result_type": "get_balance", "error": None, "result": {}})]
    be = make_backend(wallet, relay, clock)
    assert be.balance() == 1_000_000
    assert be.encryption == "nip44_v2"
    assert set(_encryptions(wallet)) == {"nip44_v2"}


def test_a_wallet_offering_only_nip44_is_never_asked_with_nip04():
    clock, wallet, relay = world(encryption="nip44_v2")
    wallet.supports_only = {"nip04"}                      # contradicts its info event
    be = make_backend(wallet, relay, clock)
    assert be.balance() is None
    assert be.encryption == "nip44_v2"
    assert set(_encryptions(wallet)) == {"nip44_v2"}


# --------------------------------------------------------------------------- #
# L7 and I10: the build                                                       #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("name", ["build-requirements.txt", "build-setuptools.txt"])
def test_every_build_pin_carries_hashes(name):
    text = (ROOT / "packaging" / name).read_text(encoding="utf-8")
    if name == "build-setuptools.txt":
        assert "setuptools==" in text
    else:
        assert "setuptools==" not in text          # it comes first, from its own file
    entries = " ".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    entries = entries.replace("\\", " ").split()
    pins = [w for w in entries if "==" in w]
    assert pins
    hashes, pin = {}, None
    for w in entries:
        if "==" in w:
            pin = w
            hashes[pin] = 0
        else:
            assert w.startswith("--hash=sha256:") and len(w) == len("--hash=sha256:") + 64
            hashes[pin] += 1
    assert all(n >= 1 for n in hashes.values()), hashes


def test_the_release_build_installs_hash_checked_and_pins_inno_setup():
    wf = (ROOT / ".github" / "workflows" / "windows-app.yml").read_text(encoding="utf-8")
    setuptools_first = wf.index("--require-hashes --no-deps -r packaging/build-setuptools.txt")
    rest = wf.index("--require-hashes --no-deps --no-build-isolation "
                    "-r packaging/build-requirements.txt")
    assert setuptools_first < rest
    assert 'INNO_VERSION: "' in wf
    assert "choco install innosetup --version $env:INNO_VERSION" in wf
    assert "choco install innosetup --no-progress" not in wf


def test_the_app_folder_leaves_out_test_and_packaging_tools():
    spec = (ROOT / "packaging" / "kesa.spec").read_text(encoding="utf-8")
    line = next(l for l in spec.splitlines() if l.startswith("EXCLUDES ="))
    for name in ("_pytest", "pytest", "setuptools", "pkg_resources"):
        assert f'"{name}"' in line


# --------------------------------------------------------------------------- #
# I1, I2: the CSRF compare and caching                                        #
# --------------------------------------------------------------------------- #
def _req(server, method, path, headers=None, body=b""):
    port = server.server_address[1]
    conn = http.client.HTTPConnection(HOST, port, timeout=5)
    try:
        conn.request(method, path, body=body,
                     headers={"Host": f"127.0.0.1:{port}", **(headers or {})})
        r = conn.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    finally:
        conn.close()


def test_a_non_ascii_csrf_token_is_refused_not_a_crash(httpd):
    status, _, _ = _req(httpd, "POST", "/settings",
                        {"Content-Type": "application/x-www-form-urlencoded"},
                        b"csrf_token=%C3%A9&default_memo=x")
    assert status == 403
    status, _, _ = _req(httpd, "POST", "/api/setup",
                        {"Content-Type": "application/json", "X-Kesa-Token": "é"},
                        b"{}")
    assert status == 403


def test_pages_and_json_are_never_cached(httpd):
    for path in ("/", "/settings", "/runs"):
        status, headers, _ = _req(httpd, "GET", path)
        assert status == 200 and headers.get("cache-control") == "no-store", path
    status, headers, _ = _req(httpd, "POST", "/api/setup",
                              {"Content-Type": "application/json"}, b"{}")
    assert headers.get("content-type", "").startswith("application/json")
    assert headers.get("cache-control") == "no-store"


# --------------------------------------------------------------------------- #
# I3, I7: the key file                                                        #
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(not hasattr(subprocess, "CREATE_NO_WINDOW"), reason="Windows only")
def test_icacls_and_whoami_run_by_full_path(tmp_path, monkeypatch):
    ran = []

    class Done:
        returncode = 0
        stdout = '"me","S-1-5-21-1"'

    def fake_run(args, **kw):
        ran.append(args[0])
        return Done()
    monkeypatch.setattr(keystore.subprocess, "run", fake_run)
    f = tmp_path / "k"
    f.write_bytes(b"x")
    assert keystore._restrict_permissions(f) is True
    assert len(ran) == 2
    for exe in ran:
        assert Path(exe).is_absolute() and Path(exe).parent.name.lower() == "system32"
        assert Path(exe).is_file()
    assert [Path(e).name.lower() for e in ran] == ["whoami.exe", "icacls.exe"]


PASSWORD = "correct horse battery"


def test_a_short_salt_is_a_keystore_error(tmp_path):
    blob = json.loads(keystore.encrypt_credential("blink", "k-not-real", PASSWORD))
    import base64
    blob["salt"] = base64.b64encode(b"abc").decode()
    with pytest.raises(keystore.KeystoreError):
        keystore.decrypt_credential(json.dumps(blob).encode(), PASSWORD)


def test_rotate_reports_owner_only_and_the_cli_says_so(tmp_path, monkeypatch, capsys):
    path = tmp_path / "kesa.key.enc"
    keystore.write_credential(path, "blink", "k-not-real", PASSWORD)
    monkeypatch.setattr(keystore, "_restrict_permissions", lambda p: False)
    assert keystore.rotate_keyfile(path, PASSWORD, PASSWORD + "2") is False
    answers = iter([PASSWORD + "2", PASSWORD + "3", PASSWORD + "3"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(answers))

    class Args:
        key_file = str(path)
        config = None
    assert cli.cmd_key_rotate(Args()) == 0
    assert "couldn't confirm that only you can read" in capsys.readouterr().out
    assert keystore.read_credential(path, PASSWORD + "3").secret == "k-not-real"


def test_rotate_and_settings_never_interleave_on_the_key_file(tmp_path):
    path = tmp_path / "kesa.key.enc"
    keystore.write_credential(path, "blink", "k-not-real", PASSWORD)
    with results_lock(path):                      # another copy is changing it
        with pytest.raises(keystore.KeystoreError, match="another copy"):
            keystore.rotate_keyfile(path, PASSWORD, PASSWORD + "2")
        status, res = serve_mod.handle_change_password(
            {"current_password": PASSWORD, "password": PASSWORD + "2",
             "password2": PASSWORD + "2"}, path, RunManager())
        assert res["ok"] is False and "another copy" in res["error"]
    assert keystore.read_credential(path, PASSWORD).secret == "k-not-real"   # unchanged
    keystore.rotate_keyfile(path, PASSWORD, PASSWORD + "2")                  # free again
    assert keystore.read_credential(path, PASSWORD + "2").secret == "k-not-real"


# --------------------------------------------------------------------------- #
# I4, I6, I8: payee servers                                                   #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("ip", ["fec0::1", "::127.0.0.1", "::8.8.8.8",
                                "::ffff:0:127.0.0.1", "::ffff:0:808:808", "5f00::1",
                                "::1:0:0:1", "0:0:0:1::7f00:1"])
def test_odd_ipv6_ranges_are_not_public(ip):
    assert base._ip_is_public(ip) is False


def test_ordinary_ipv6_stays_public():
    assert base._ip_is_public("2606:4700:4700::1111") is True
    assert base._ip_is_public("::ffff:8.8.8.8") is True       # read as IPv4 first


def test_an_overlong_dns_label_is_just_not_public():
    assert base._public_ips("a" * 64 + ".example") == []
    assert base._public_ips("bad\x00name.example") == []


class _Resp:
    def __init__(self, status, text):
        self.status_code = status
        self._text = text
        self.is_redirect = False
        self.headers = {}

    def json(self):
        return json.loads(self._text)


class _Client:
    def __init__(self, answers):
        self.answers = list(answers)

    def request(self, method, url, **kw):
        return self.answers.pop(0)

    def close(self):
        pass


def _blink(answers, monkeypatch):
    monkeypatch.setattr(base, "_host_is_public", lambda host: True)
    be = BlinkBackend(Config(api_key="k", wallet_id="w"), client=_Client(answers))
    be._sleep = lambda _s: None
    be.reconcile = False
    return be


_META = ('{"tag":"payRequest","callback":"https://payee.example/cb",'
         '"minSendable":1000,"maxSendable":1000000000}')


@pytest.mark.parametrize("text", [
    '{"tag":"payRequest","callback":"https://payee.example/cb","minSendable":Infinity}',
    '{"tag":"payRequest","callback":"https://payee.example/cb","commentAllowed":-Infinity}',
])
def test_infinite_numbers_in_a_lookup_are_contained(text, monkeypatch):
    res = _blink([_Resp(200, text)], monkeypatch).resolve("a@payee.example")
    assert res.ok is True


def test_deeply_nested_json_is_an_invalid_answer(monkeypatch):
    deep = "[" * 200_000 + "]" * 200_000
    res = _blink([_Resp(200, deep)], monkeypatch).resolve("a@payee.example")
    assert res.ok is False and "invalid" in res.detail
    be = _blink([_Resp(200, _META), _Resp(200, deep)], monkeypatch)
    pr, why = be.resolve_to_bolt11("a@payee.example", 21)
    assert pr is None and "invalid" in why


@pytest.mark.parametrize("prefix", ["lntb", "lntbs", "lnbcrt", "lnsb"])
def test_a_test_network_invoice_is_refused(prefix, monkeypatch):
    pr = f"{prefix}210n1pqqqqqqqqqqqq"
    be = _blink([_Resp(200, _META), _Resp(200, json.dumps({"pr": pr}))], monkeypatch)
    got, why = be.resolve_to_bolt11("a@payee.example", 21)
    assert got is None and "main network" in why
    assert base.bolt11_amount_msat(pr) is None


def test_a_mainnet_amount_still_reads():
    assert base.bolt11_amount_msat("lnbc210n1pqqqq") == 21_000
    assert base.bolt11_amount_msat("lnbc" + "1" * 30 + "1pqqqq") is None   # too many digits
    assert base.bolt11_amount_msat("lnbc١٠1pqqqq") is None        # not ASCII digits


# --------------------------------------------------------------------------- #
# I5: huge amounts                                                            #
# --------------------------------------------------------------------------- #
def test_a_huge_amount_is_refused_not_a_crash():
    assert parse_sats("9" * 5000) is None
    assert parse_sats("2100000000000000") == 2_100_000_000_000_000
    assert parse_sats("2100000000000001") is None
    assert parse_sats("0000000000000000000021") == 21
    assert parse_sats("0" * 5000 + "1") == 1                   # never int()'s limit
    assert parse_sats("-" + "0" * 5000 + "7") == -7
    assert parse_sats("0") == 0
    with pytest.raises(CsvError):
        parse_payouts("address,amount_sats\na@x.com," + "9" * 5000 + "\n")


# --------------------------------------------------------------------------- #
# I9: ids are matched whole                                                   #
# --------------------------------------------------------------------------- #
def test_a_payout_id_with_a_trailing_newline_is_not_one():
    good = "p-20261129-1200-ab12"
    assert split.payout_id_of([good + "-1"]) == good
    with pytest.raises(ValueError):
        split.stamp_payout_id([], good + "\n")
    assert split._PAYOUT_ID_RE.fullmatch(good + "\n") is None
    from kesa import runs
    assert runs.RUN_FILE_RE.fullmatch("kesa-run-" + "0" * 32 + ".results.csv\n") is None


def test_run_ids_are_128_bits():
    from kesa import runs
    rid = runs.digest("address,amount_sats\na@x.com,21\n")
    assert len(rid) == 32 and runs.RUN_ID_RE.fullmatch(rid)
    assert runs.RUN_FILE_RE.fullmatch(f"kesa-run-{rid}.results.csv")
    assert not runs.RUN_ID_RE.fullmatch(rid[:12])             # the old length is gone
