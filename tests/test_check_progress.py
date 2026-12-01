"""Review's Check addresses counts up while the page waits ("Checking 37 of
210…"): the check keeps its count in memory under an id the page made up for
it, the page asks for it (GET /api/check-progress), and the count is gone once
the check ends. The count is display only: it never changes what the check
finds. The page sends the check itself (WebKit lets a page that is loading the
next one ask nothing) and puts the answer in place. No network.
"""
from __future__ import annotations

import json
import re
import threading
import urllib.parse
import urllib.request

import pytest
from conftest import FakeBackend

import kesa.backends as backends
from kesa import serve
from kesa.models import ResolveResult
from kesa.serve import CheckProgress, handle_review

ID = "0123456789abcdef0123456789abcdef"


def _payout(*addresses):
    return ("address,amount_sats,memo,id\n"
            + "".join(f"{a},21,m,r{i}\n" for i, a in enumerate(addresses, 1)))


# --------------------------------------------------------------------------- #
# The table of counts                                                         #
# --------------------------------------------------------------------------- #
def test_a_count_is_kept_under_its_id_until_the_check_ends():
    cp = CheckProgress()
    assert cp.start(ID)
    assert cp.get(ID) == (0, 0)
    cp.tell(ID, 3, 10)
    assert cp.get(ID) == (3, 10)
    cp.finish(ID)
    assert cp.get(ID) is None
    cp.tell(ID, 4, 10)                       # a late tell never brings it back
    assert cp.get(ID) is None


@pytest.mark.parametrize("bad", ["", "abc", ID.upper(), ID + "0", ID[:-1] + "g",
                                 "../" + ID[3:]])
def test_only_a_well_formed_id_is_counted(bad):
    cp = CheckProgress()
    assert not cp.start(bad)
    assert cp.get(bad) is None


def test_an_id_in_use_is_not_taken_again():
    cp = CheckProgress()
    assert cp.start(ID)
    cp.tell(ID, 5, 9)
    assert not cp.start(ID)
    assert cp.get(ID) == (5, 9)              # the first check's count stands


def test_the_table_has_a_limit():
    cp = CheckProgress()
    ids = [f"{i:032x}" for i in range(CheckProgress.MAX_CHECKS)]
    assert all(cp.start(i) for i in ids)
    assert not cp.start("f" * 32)
    cp.finish(ids[0])
    assert cp.start("f" * 32)


def test_one_check_never_reads_anothers_count():
    cp = CheckProgress()
    other = "f" * 32
    cp.start(ID)
    cp.start(other)
    cp.tell(ID, 2, 4)
    assert cp.get(other) == (0, 0)


# --------------------------------------------------------------------------- #
# Review tells the count                                                      #
# --------------------------------------------------------------------------- #
def _review(tmp_path, csv_text, monkeypatch, backend, progress):
    monkeypatch.setattr(backends, "build_backend", lambda cfg: backend)
    return handle_review({"payout_csv": [csv_text], "resolve": ["1"]},
                         tmp_path / "kesa.toml", tmp_path / "kesa.key.enc",
                         {"fee_buffer": 0}, check_progress=progress)


def test_the_check_counts_every_row_up_to_the_total(tmp_path, monkeypatch):
    told = []
    status, page = _review(tmp_path, _payout("a@x.com", "b@x.com", "c@x.com"),
                           monkeypatch, FakeBackend(), lambda d, t: told.append((d, t)))
    assert status == 200
    assert told[0] == (0, 3) and told[-1] == (3, 3)
    assert [d for d, _ in told] == sorted(d for d, _ in told)    # only ever up
    assert {t for _, t in told} == {3}


def test_a_failing_count_never_fails_the_check(tmp_path, monkeypatch):
    def boom(_d, _t):
        raise RuntimeError("display broke")
    be = FakeBackend(resolves={"b@x.com": ResolveResult(ok=False, detail="no such user")})
    status, page = _review(tmp_path, _payout("a@x.com", "b@x.com"), monkeypatch, be, boom)
    assert status == 200
    assert "Couldn&rsquo;t check" not in page
    assert "no such user" in page                    # the check's own finding stands


def test_without_a_check_nothing_is_counted(tmp_path, monkeypatch):
    told = []
    monkeypatch.setattr(backends, "build_backend", lambda cfg: FakeBackend())
    status, _ = handle_review({"payout_csv": [_payout("a@x.com")]},
                              tmp_path / "kesa.toml", tmp_path / "kesa.key.enc",
                              {"fee_buffer": 0}, check_progress=lambda d, t: told.append(1))
    assert status == 200 and told == []


def test_the_check_button_carries_the_count_hooks(tmp_path, monkeypatch):
    _, page = handle_review({"payout_csv": [_payout("a@x.com")]},
                            tmp_path / "kesa.toml", tmp_path / "kesa.key.enc",
                            {"fee_buffer": 0})
    form = page.split('name="resolve" value="1"', 1)[0].rsplit("<form", 1)[1]
    assert "data-check" in form and 'data-busy="Checking addresses…"' in form
    rest = page.split('name="resolve" value="1"', 1)[1].split("</form>", 1)[0]
    assert 'name="check_id" value=""' in rest
    assert ">Check addresses</button>" in rest


def _check_script():
    js = serve._APP_JS
    return js.split("function wireCheck(){", 1)[1].split("\n  }\n", 1)[0]


def test_the_page_script_asks_for_the_count():
    js = _check_script()
    assert "/api/check-progress?id=" in js and "'Checking '" in js
    assert "misses < 10" in js                       # the asking stops by itself


def test_the_page_sends_the_check_itself():
    # WebKit refuses every request from a page that is loading the next one,
    # so the check is never a plain form post while the count is asked for:
    # the page sends it and puts the answer in place.
    js = _check_script()
    assert "e.preventDefault()" in js
    assert "method:'POST'" in js and "new FormData(form)" in js
    assert "document.open(); document.write(html); document.close();" in js
    # The answer's line ("2 of 30 addresses failed…") is at the top of the
    # page: show it there, as a page load would, not at the old scroll spot.
    swap = js.split("document.close();", 1)[1]
    assert swap.lstrip().startswith("window.scrollTo(0, 0);")
    assert "window.location.href=r.url" in js        # a redirect is followed
    # The plain post is stopped before anything else, so a second click can
    # never go out as one.
    handler = js.split("form.addEventListener('submit', function(e){", 1)[1]
    assert handler.lstrip().startswith("e.preventDefault();")
    assert "wireCheck();" in serve._APP_JS


def test_a_failed_check_is_never_sent_again_by_itself():
    # The server may be checking already: a second full check would ask every
    # payee's server twice. The button comes back with the usual line instead.
    js = _check_script()
    assert ".submit" not in js.replace("'submit'", "")
    assert ".catch(function(){ finish(); failed(); })" in js
    # An answer that couldn't be put in place never leaves a blank page.
    assert "if(!form.isConnected){ window.location.reload(); return; }" in js
    assert "Couldn’t check the addresses right now. Sending checks them too." in js


def test_other_busy_forms_are_unchanged():
    busy = serve._APP_JS.split("function wireBusy(){", 1)[1].split("\n  }\n", 1)[0]
    assert "check-progress" not in busy and "preventDefault(); return;" in busy
    # Check addresses gets the plain busy button only where it can't count.
    assert "form.hasAttribute('data-check') && canCheck(form)" in busy


# --------------------------------------------------------------------------- #
# Over the app: the count while the check waits, and gone after              #
# --------------------------------------------------------------------------- #
class _Gate(FakeBackend):
    """Holds the lookup of ``at`` until released."""

    def __init__(self, at):
        super().__init__()
        self.at = at
        self.inside = threading.Event()
        self.release = threading.Event()

    def resolve(self, address):
        if address == self.at:
            self.inside.set()
            self.release.wait(10)
        return super().resolve(address)


@pytest.fixture
def app(tmp_path):
    mgr = serve.RunManager()
    cfg = tmp_path / "kesa.toml"
    httpd = serve.build_server(None, port=0, config_path=cfg,
                               key_file=tmp_path / "kesa.key.enc", run_manager=mgr)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        th.join(timeout=5)


def _get(url):
    with urllib.request.urlopen(url, timeout=30) as r:
        return r.read().decode("utf-8")


def _progress(base, cid):
    return json.loads(_get(f"{base}/api/check-progress?id={cid}"))


def test_the_count_over_the_app(app, monkeypatch):
    base = app
    be = _Gate("c@x.com")
    monkeypatch.setattr(backends, "build_backend", lambda cfg: be)
    token = re.search(r'name="csrf-token" content="([^"]+)"', _get(base + "/build")).group(1)
    body = urllib.parse.urlencode({"csrf_token": token, "resolve": "1", "check_id": ID,
                                   "payout_csv": _payout("a@x.com", "b@x.com",
                                                         "c@x.com", "d@x.com")}).encode()
    answer = {}

    def post():
        # Shaped like the page's own fetch: Origin, Sec-Fetch-Site, charset.
        req = urllib.request.Request(base + "/review", data=body, method="POST",
                                     headers={"Content-Type": "application/x-www-form-"
                                              "urlencoded;charset=UTF-8",
                                              "Origin": base, "Sec-Fetch-Site": "same-origin",
                                              "Sec-Fetch-Mode": "cors"})
        with urllib.request.urlopen(req, timeout=30) as r:
            answer["status"], answer["page"] = r.status, r.read().decode("utf-8")

    th = threading.Thread(target=post)
    th.start()
    try:
        assert be.inside.wait(10)
        assert _progress(base, ID) == {"done": 2, "total": 4}   # on the 3rd row
        assert _progress(base, "f" * 32) == {}                  # no other id's count
    finally:
        be.release.set()
    th.join(30)
    assert answer["status"] == 200 and "Review and send" in answer["page"]
    assert _progress(base, ID) == {}                            # gone once it ended


def test_a_check_without_an_id_still_works_over_the_app(app, monkeypatch):
    base = app
    monkeypatch.setattr(backends, "build_backend", lambda cfg: FakeBackend())
    token = re.search(r'name="csrf-token" content="([^"]+)"', _get(base + "/build")).group(1)
    body = urllib.parse.urlencode({"csrf_token": token, "resolve": "1",
                                   "payout_csv": _payout("a@x.com")}).encode()
    req = urllib.request.Request(base + "/review", data=body, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        assert r.status == 200
    assert not serve._CHECK_PROGRESS._counts


@pytest.mark.no_app_session
def test_the_count_needs_the_app_session(app):
    with pytest.raises(urllib.error.HTTPError) as err:
        _get(f"{app}/api/check-progress?id={ID}")
    assert err.value.code in (401, 403)
