from __future__ import annotations

from kesa.backends.blink import BlinkBackend
from kesa.config import Config
from kesa import cli


class FakeResp:
    def __init__(self, status_code=200, payload=None, location=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = {"location": location} if location else {}
        self.is_redirect = location is not None

    def json(self):
        return self._payload


class ResolveClient:
    def __init__(self, resp):
        self.resp = resp

    def request(self, method, url, **kwargs):
        return self.resp

    def post(self, *a, **k):
        raise AssertionError("resolve must not POST")

    def close(self):
        pass


def _backend(resp):
    return BlinkBackend(Config(api_key="k", wallet_id="w"), client=ResolveClient(resp))


def test_resolve_refuses_loopback_host():
    # localhost resolves to 127.0.0.1 -> not public -> refused, no request made.
    be = _backend(FakeResp(200, {"tag": "payRequest", "callback": "x"}))
    res = be.resolve("user@localhost")
    assert res.ok is False


def test_resolve_malformed_address():
    be = _backend(FakeResp(200, {}))
    assert be.resolve("not-an-address").ok is False
    assert be.resolve("@nouser").ok is False


def test_resolve_ok_parses_min_max():
    be = _backend(FakeResp(200, {"tag": "payRequest", "callback": "https://x/cb",
                                 "minSendable": 1000, "maxSendable": 100000000}))
    res = be.resolve("user@blink.sv")
    assert res.ok is True
    assert res.min_sats == 1          # 1000 msat
    assert res.max_sats == 100000     # 100_000_000 msat


def test_resolve_not_payrequest():
    be = _backend(FakeResp(200, {"status": "ERROR", "reason": "no such user"}))
    res = be.resolve("ghost@blink.sv")
    assert res.ok is False


# -- CLI dry run (no network: uses --no-resolve, no credentials) ---------
def test_cli_dry_run_smoke(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    csv = tmp_path / "in.csv"
    csv.write_text("address,amount_sats,memo,id\nx@blink.sv,21,hi,r1\n", encoding="utf-8")
    rc = cli.main(["pay", str(csv), "--no-resolve"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "DRY RUN" in out
    assert "Re-run with --confirm" in out
    # no results file for a dry run (only its plan preview, in runs/)
    assert not list(tmp_path.rglob("*.results.csv"))


def test_cli_live_without_credentials_errors(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("BLINK_API_KEY", raising=False)
    monkeypatch.delenv("BLINK_WALLET_ID", raising=False)
    csv = tmp_path / "in.csv"
    csv.write_text("address,amount_sats,id\nx@blink.sv,21,r1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)  # no kesa.toml here
    rc = cli.main(["pay", str(csv), "--confirm", "--no-resolve"])
    assert rc == 2  # missing credentials


def test_cli_bad_csv_errors(tmp_path):
    csv = tmp_path / "in.csv"
    csv.write_text("foo,bar\n1,2\n", encoding="utf-8")
    rc = cli.main(["pay", str(csv), "--no-resolve"])
    assert rc == 2
