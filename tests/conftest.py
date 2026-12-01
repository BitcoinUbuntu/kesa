"""Shared test fixtures and a fully in-memory fake backend.

No test touches the network. The fake backend lets us drive the planner and
runner through every outcome (success, failure, unknown) deterministically.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Dict, List

import pytest

from kesa import runs  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kesa.models import Outcome, PayResult, ResolveResult  # noqa: E402


class FakeBackend:
    """A backend that resolves/pays from scripted dictionaries — no network."""

    name = "fake"
    # It stands in for Blink, whose "no such payment" is its complete record.
    not_found_is_final = True

    def __init__(self,
                 resolves: Dict[str, ResolveResult] | None = None,
                 pays: Dict[str, PayResult] | None = None,
                 balance_sats: int | None = 10_000_000,
                 default_resolve: ResolveResult | None = None):
        # keyed by address
        self._resolves = resolves or {}
        self._pays = pays or {}
        self._balance = balance_sats
        self._default_resolve = default_resolve or ResolveResult(
            ok=True, detail="ok", min_sats=1, max_sats=1_000_000)
        self.pay_calls: List[dict] = []
        self.closed = False

    def resolve(self, address: str) -> ResolveResult:
        return self._resolves.get(address, self._default_resolve)

    def pay(self, address: str, amount_sats: int, memo: str = "",
            known_tx_ids=frozenset()) -> PayResult:
        self.pay_calls.append({"address": address, "amount": amount_sats,
                               "memo": memo, "known": set(known_tx_ids)})
        res = self._pays.get(address)
        if res is None:
            # default: success with a synthetic tx id
            return PayResult(outcome=Outcome.SUCCESS,
                             tx_id=f"tx-{address}-{amount_sats}",
                             fee_sats=0, settled_at="2026-11-24T00:00:00Z")
        return res

    def balance(self):
        return self._balance

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _no_real_app_folder(tmp_path_factory, monkeypatch):
    """No test may see or touch the desktop app's real per-user folder
    (%APPDATA%\\Kesa): the CLI falls back to its config when there is no
    kesa.toml in the current folder. Point it at an empty temp folder."""
    home = tmp_path_factory.mktemp("appdata")
    monkeypatch.setenv("APPDATA", str(home / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    # Nor a developer's own key file: every command and the app follow it.
    monkeypatch.delenv("KESA_KEY_FILE", raising=False)
    if sys.platform == "darwin":            # ~/Library/Application Support/Kesa
        monkeypatch.setenv("HOME", str(home / "home"))


@pytest.fixture(autouse=True)
def _no_real_waits(monkeypatch):
    """A run's wait between payments (the setting) never waits for real in a
    test. A test that checks the wait patches ``runner._sleep`` itself."""
    import kesa.runner as runner
    monkeypatch.setattr(runner, "_sleep", lambda _s, _stop: None)


@pytest.fixture(autouse=True)
def _no_real_keep_awake(monkeypatch):
    """A live run asks the OS not to sleep (``kesa.keepawake``). Tests don't
    make that request for real or start a helper process: both are faked to do
    nothing. ``test_keep_awake`` records them itself (and makes the real
    Windows call once, cleared at once)."""
    from kesa import keepawake
    monkeypatch.setattr(keepawake, "_win_set_state", lambda _flags: 1)
    monkeypatch.setattr(keepawake, "_spawn", lambda _argv: None)


@pytest.fixture(autouse=True)
def _no_run_elsewhere(request, monkeypatch):
    """Removing the wallet waits for a live run anywhere on this computer
    (``runlock.run_live_on_this_machine``, the run mutex). A real Kesa sending
    on this machine (dogfood, filming) must not change a test's answer: no run
    elsewhere, unless a test says so. Mark a test ``real_run_mutex`` to ask
    Windows for real."""
    if request.node.get_closest_marker("real_run_mutex"):
        return
    from kesa import cli, runlock
    monkeypatch.setattr(runlock, "run_live_on_this_machine", lambda name=None: False)
    monkeypatch.setattr(cli, "run_live_on_this_machine", lambda name=None: False)


# Port -> launch secret of every app server the current test started.
APP_SECRETS: dict = {}


def app_cookie(port) -> str:
    """The Cookie header value a test's own raw request needs ('' if none)."""
    secret = APP_SECRETS.get(int(port))
    return f"kesa_{port}={secret}" if secret else ""


@pytest.fixture(autouse=True)
def _app_session(request, monkeypatch):
    """Tests that talk to a live app over HTTP carry its launch secret, as the
    user's own window or link does (the app refuses every request without it).
    Every server a test starts is recorded by port; requests to 127.0.0.1 on
    that port get the cookie. Mark a test ``no_app_session`` to go without.

    Also: no pause after a wrong password, and a fresh attempt count."""
    from kesa import serve
    monkeypatch.setattr(serve, "WRONG_PASSWORD_DELAY", 0)
    serve._PASSWORD_GATE.reset()
    if request.node.get_closest_marker("no_app_session"):
        yield
        return
    import http.client
    secrets_by_port = APP_SECRETS
    secrets_by_port.clear()
    real_activate = serve._LoopbackServer.server_activate

    def activate(self):
        real_activate(self)
        secrets_by_port[self.server_address[1]] = self.RequestHandlerClass.launch_secret
    monkeypatch.setattr(serve._LoopbackServer, "server_activate", activate)
    real_putrequest = http.client.HTTPConnection.putrequest

    def putrequest(self, method, url, *args, **kwargs):
        real_putrequest(self, method, url, *args, **kwargs)
        secret = secrets_by_port.get(self.port)
        if secret and self.host in ("127.0.0.1", "localhost"):
            self.putheader("Cookie", f"kesa_{self.port}={secret}")
    monkeypatch.setattr(http.client.HTTPConnection, "putrequest", putrequest)
    yield


def stand_in_key(monkeypatch, folder=None, key="test-key-not-real"):
    """For ``kesa pay --confirm`` in a test: the key only ever comes from the
    encrypted key file, unlocked by a password. Put a stand-in key file in
    ``folder`` (beside the config; skipped when None or one is there) and make
    unlocking it return ``key`` without a password prompt."""
    from kesa import cli
    if folder is not None:
        kf = Path(folder) / "kesa.key.enc"
        if not kf.exists():
            kf.write_text("stand-in", encoding="utf-8")
    from kesa.keystore import Credential
    monkeypatch.setattr(cli, "_unlock_key_file", lambda path: Credential("blink", key))


@pytest.fixture
def fake_backend():
    return FakeBackend()


@pytest.fixture
def sample_rows(tmp_path):
    csv = tmp_path / "in.csv"
    csv.write_text(
        "address,amount_sats,memo,id\n"
        "a@blink.sv,21,first,r1\n"
        "b@blink.sv,50,second,r2\n"
        "c@blink.sv,100,third,r3\n",
        encoding="utf-8",
    )
    return csv


def reviewed(form, config_path):
    """A /send form as the Review page posts it: add the ``review_state``
    fingerprint of the payout and its results file AS THEY ARE NOW (i.e. the
    user reviewed it just before sending). Leaves an explicit one alone."""
    from kesa import serve as serve_mod
    from kesa.csv_io import load_results
    from kesa.planner import review_fingerprint
    if "review_state" in form:
        return form
    csv_text = (form.get("payout_csv") or [""])[0]
    try:
        rows = serve_mod._rows_from_csv_text(csv_text)
    except Exception:
        return form
    prior = load_results(runs.results_path_for_payout(config_path, csv_text))
    repeat = serve_mod._repeat_state(runs.find_repeat(config_path, csv_text, rows))
    return {**form, "review_state": [review_fingerprint(rows, prior)],
            **({} if "repeat_state" in form else {"repeat_state": [repeat]})}


@pytest.fixture(autouse=True)
def _fresh_checked_lookups():
    """The app's address-check lookups live in the serve module's memory: no
    test inherits another's (each one starts with none)."""
    from kesa import serve as serve_mod
    serve_mod._CHECKED_LOOKUPS.clear()
    yield
    serve_mod._CHECKED_LOOKUPS.clear()
