"""Payment backends.

The core talks to exactly one interface — PaymentBackend — so new rails
(phoenixd, LND/CLN) slot in without touching the planner or runner. Blink and
NWC (Nostr Wallet Connect) are built.
"""

from __future__ import annotations

import urllib.parse
from typing import TYPE_CHECKING

from .base import PaymentBackend

if TYPE_CHECKING:
    from ..config import Config

# Registry of available backends by name. Add new rails here.
_BACKENDS = {
    "blink": "kesa.backends.blink:BlinkBackend",
    "nwc": "kesa.backends.nwc:NwcBackend",
}

# How each wallet is named in the app's words.
BACKEND_TITLES = {"blink": "Blink", "nwc": "NWC"}


# The only hosts the Blink backend may talk to, so a changed ``api_url`` (in
# kesa.toml, the environment or a form) can never send the API key, or any
# request, to another server. Extend this deliberately when a backend is added.
#
# The NWC backend has no such list: it connects ONLY to the relay named in the
# connection string, which is read from the encrypted key file and nowhere else
# (never kesa.toml, a form field or the environment), over wss:// with the
# same TLS rules (nostr.relay_url_ok, relay.RelayConnection). A private or LAN
# relay is allowed when the user's own connection string names one: it is the
# wallet's choice, and everything sent over it is signed and end-to-end
# encrypted for the wallet.
ALLOWED_API_HOSTS = {"api.blink.sv"}


def api_url_ok(url: str) -> bool:
    """True if ``url`` is https and points to an allowed backend host.

    Whitespace or control characters anywhere fail: the URL parser drops some
    of them, so the checked URL could differ from the one actually used."""
    url = url or ""
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        return False
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.hostname in ALLOWED_API_HOSTS


def available_backends():
    return sorted(_BACKENDS)


def wallet_label(backend) -> str:
    """How messages name a backend's wallet ("Blink", "your wallet"); else its
    name, capitalised."""
    return (getattr(backend, "label", "")
            or str(getattr(backend, "name", "") or "wallet").capitalize())


def wallet_ref(backend) -> str:
    """Which wallet ``backend`` sends from, as recorded in the results file's
    ``wallet`` column: the backend name and a short hash of the wallet's
    public identity (Blink: the wallet id; NWC: the wallet service's key). Never
    the id or key itself. "" when it can't be told."""
    import hashlib
    name = str(getattr(backend, "name", "") or "")
    ident = str(getattr(backend, "wallet_identity", "") or "")
    if not name or not ident:
        return ""
    return f"{name}:{hashlib.sha256(ident.encode('utf-8')).hexdigest()[:12]}"


def capitalised(text: str) -> str:
    return text[:1].upper() + text[1:]


def build_backend(config: "Config"):
    """Instantiate the configured backend. Imported lazily so a missing optional
    dependency for one rail never blocks the others."""
    name = (config.backend or "blink").lower()
    if name not in _BACKENDS:
        raise ValueError(
            f"Unknown backend {name!r}. Available: {', '.join(available_backends())}"
        )
    if name == "blink" and not api_url_ok(config.api_url):
        from ..config import ConfigError
        raise ConfigError(
            f"The API URL must be https and point to {', '.join(sorted(ALLOWED_API_HOSTS))}. "
            "Check api_url in kesa.toml (or BLINK_API_URL).")
    module_path, _, cls_name = _BACKENDS[name].partition(":")
    import importlib

    module = importlib.import_module(module_path)
    cls = getattr(module, cls_name)
    if name == "nwc":
        from .nostr import NostrError
        try:
            return cls(config)
        except NostrError as exc:          # a plain, secret-free reason
            from ..config import ConfigError
            raise ConfigError(str(exc)) from None
    return cls(config)


__all__ = ["PaymentBackend", "build_backend", "available_backends", "api_url_ok",
           "ALLOWED_API_HOSTS", "BACKEND_TITLES", "wallet_label", "wallet_ref",
           "capitalised"]
