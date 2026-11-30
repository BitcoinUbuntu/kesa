"""Fixes from the first Windows desktop-app home test (26 Nov 2026)."""

from __future__ import annotations

import os
import subprocess

import pytest

from kesa import keystore


@pytest.mark.skipif(os.name != "nt", reason="icacls runs on Windows only")
def test_saving_the_key_never_flashes_a_console_window(tmp_path, monkeypatch):
    calls = []
    real = subprocess.run

    def spy(args, **kw):
        calls.append((args, kw))
        return real(args, **kw)
    monkeypatch.setattr(keystore.subprocess, "run", spy)
    keystore.write_keyfile(tmp_path / "kesa.key.enc", "blink_test_key_not_real", "a-good-long-password")
    icacls = [kw for args, kw in calls
              if args and os.path.basename(args[0]).lower() == "icacls.exe"]
    assert icacls, "the key file is still locked down"
    assert all(kw.get("creationflags") == subprocess.CREATE_NO_WINDOW for kw in icacls)


# --------------------------------------------------------------------------- #
# Sharp text on a second monitor with other scaling.                          #
# --------------------------------------------------------------------------- #
from kesa import desktop                                     # noqa: E402


def test_the_window_asks_for_per_monitor_scaling():
    calls = []

    class _User32:
        def SetProcessDpiAwarenessContext(self, ctx):
            calls.append(ctx)
            return 1
    assert desktop.use_per_monitor_dpi(_User32()) is True
    assert calls == [-4]                    # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2


def test_older_windows_without_it_is_fine():
    class _Old:
        def SetProcessDpiAwarenessContext(self, ctx):
            raise AttributeError("not on this Windows")
    assert desktop.use_per_monitor_dpi(_Old()) is False


# --------------------------------------------------------------------------- #
# Review's "To pay" says what the count is.                                    #
# --------------------------------------------------------------------------- #
def test_review_says_payments_next_to_the_sats(tmp_path):
    import kesa.serve as serve_mod
    from test_repeat_payouts import _PAYOUT, _connect
    cfg, kf = _connect(tmp_path)
    _, page = serve_mod.handle_review({"payout_csv": [_PAYOUT]}, cfg, kf, {"fee_buffer": 0})
    assert "3 payments &middot; <b>171 sats</b>" in page


# --------------------------------------------------------------------------- #
# The logo and menu stay at the top while a long page scrolls.                 #
# --------------------------------------------------------------------------- #
def test_the_top_bar_is_sticky_on_app_pages_and_the_report(tmp_path):
    import kesa.serve as serve_mod
    from kesa.report import render_report, _CSS
    page = serve_mod.render_docs_page("about", {})
    assert '<div class="topbar"><div class="brand">' in page and 'class="nav"' in page
    assert ".topbar{position:sticky;top:0" in serve_mod._PAGE_CSS
    report = render_report([], input_name="x", live=True, running=False, app_nav="<nav class=\"nav\"></nav>")
    assert '<div class="topbar"><div class="brand">' in report
    assert ".topbar{position:sticky;top:0" in _CSS


def test_the_progress_strip_sticks_just_under_the_top_bar():
    from kesa.report import render_report, _CSS
    assert "thead{position:sticky;top:var(--topbar-h,108px)" in _CSS
    page = render_report([], input_name="x", live=True, running=True)
    assert "Math.floor(t.getBoundingClientRect().height)+'px'" in page   # never a gap
