"""Configuration loading.

Kesa reads two things for a send: the wallet's credential (a Blink API key or
an NWC connection string), and a few ordinary settings. They are kept apart on
purpose.

The credential is ONLY ever read from the encrypted key file (``kesa.key.enc``,
written by ``kesa key set`` or the app's Settings, unlocked by your password at
send time; see kesa.keystore). It is never read from the environment or from
``kesa.toml``. A ``kesa.toml`` that holds an ``api_key`` or an NWC connection
string is refused, so a secret left in plain text is pointed out instead of
used; an NWC send also refuses while an environment variable holds one.

``kesa.toml`` holds the settings only (env names in brackets, env wins):
  backend          blink (default) or nwc
  nwc_relay        NWC: the relay's name, to show (never used to connect)
  wallet_id        (BLINK_WALLET_ID)  the BTC wallet to pay FROM
  api_url          (BLINK_API_URL)    default https://api.blink.sv/graphql
  fee_per_payment  (KESA_FEE_PER_PAYMENT)  fee buffer: sats per payment sent; default 10
  fee_percent      (KESA_FEE_PERCENT)      fee buffer: % of the total sent; default 1
  fee_buffer       (KESA_FEE_BUFFER)       a FLAT buffer in sats instead of the two
                                           above; in the file it only counts when
                                           neither new key is set (old configs)
  wait_seconds     (KESA_WAIT_SECONDS)  seconds to wait before each payment after
                                           the first; default 0
  key_file         (KESA_KEY_FILE)    path to the encrypted key file; default
                                      kesa.key.enc beside the config file. A
                                      relative path in the file is read from
                                      the file's folder. The app reads this one
                                      variable too.
The app's Settings and ``kesa key set`` write it; nobody needs to edit it by hand.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from decimal import Decimal
from typing import Optional

from .fees import (DEFAULT_FEE_PER_PAYMENT, DEFAULT_FEE_PERCENT,
                   FeeBuffer, parse_flat, parse_per_payment, parse_percent,
                   policy_from_config)

DEFAULT_API_URL = "https://api.blink.sv/graphql"
DEFAULT_CONFIG_NAME = "kesa.toml"

# Wait between payments: seconds a run waits before each payment after the
# first (a recipient provider that refuses invoices when asked too quickly).
KEY_WAIT = "wait_seconds"
DEFAULT_WAIT_SECONDS = 0
MAX_WAIT_SECONDS = 86_400        # a day: far beyond any use, never a sleep overflow


def parse_wait_seconds(value) -> int:
    """A whole number of seconds from 0 to ``MAX_WAIT_SECONDS`` (bools,
    fractions, negatives and anything not a number refused: ValueError)."""
    bad = "Wait between payments must be a whole number of seconds, 0 or more"
    if isinstance(value, bool):
        raise ValueError(bad)
    if isinstance(value, int):
        n = value
    elif isinstance(value, float):
        if not value.is_integer():
            raise ValueError(bad)
        n = int(value)
    else:
        try:
            n = int(str(value).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(bad) from exc
    if n < 0:
        raise ValueError(bad)
    if n > MAX_WAIT_SECONDS:
        raise ValueError(f"Wait between payments can be at most {MAX_WAIT_SECONDS:,} seconds")
    return n


class ConfigError(Exception):
    """Raised when required configuration is missing or malformed."""


def plaintext_key_in(data: dict) -> bool:
    """True when a config file holds an API key in plain text: at the top level
    or in any table (``[kesa]``, ``[blink]``, ...)."""
    tables = [data] + [v for v in data.values() if isinstance(v, dict)]
    return any(str(t.get("api_key") or "").strip() for t in tables)


def plaintext_key_in_file(path) -> bool:
    """plaintext_key_in for a file; False when it is absent or unreadable."""
    try:
        return plaintext_key_in(_load_file(Path(path)))
    except ConfigError:
        return False


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)


def nwc_uri_in(data: dict) -> bool:
    """True when a config file holds an NWC connection string anywhere (it
    contains the secret that spends, so it is never read from there)."""
    from .backends.nostr import looks_like_nwc_uri
    return any(looks_like_nwc_uri(s) for s in _strings(data))


def nwc_uri_in_environment() -> str:
    """The name of an environment variable holding an NWC connection string,
    or "". Kesa never reads one from there; a send with NWC refuses while one
    is set, so a secret left in the environment is pointed out."""
    from .backends.nostr import looks_like_nwc_uri
    for name, value in sorted(os.environ.items()):
        if looks_like_nwc_uri(value):
            return name
    return ""


NWC_AS_BLINK_KEY = ("That's an NWC connection string, not a Blink API key. Choose NWC "
                    "as the backend and paste it there. Nothing was saved or sent.")


def blink_key_ok(key: str) -> bool:
    """False for something that must never be sent to Blink as an API key: an
    NWC connection string (it would hand Blink the secret that spends)."""
    from .backends.nostr import looks_like_nwc_uri
    return not looks_like_nwc_uri(key)


def nwc_in_file_message(path) -> str:
    return (f"{path} has an NWC connection string in plain text. Delete that line, "
            "then connect in the app's Settings (or `kesa key set --backend nwc`): it "
            "is then stored encrypted. Nothing was sent.")


def nwc_in_env_message(name: str) -> str:
    return (f"The environment variable {name} holds an NWC connection string. Kesa "
            "never reads it from there: unset it, and connect in Settings (it is then "
            "stored encrypted). Nothing was sent.")


def plaintext_key_message(path) -> str:
    return (f"{path} has your API key in plain text. Delete the api_key line, then "
            "run `kesa key set` (or use Settings in the app): the key is then stored "
            "encrypted. Nothing was sent.")


APP_NAME = "Kesa"


def app_folder() -> Path:
    """The desktop app's per-user folder (its config, key file, runs/, drafts/).

    Windows: ``%APPDATA%\\Kesa``. Elsewhere (the pip route): macOS
    ``~/Library/Application Support/Kesa``, else ``$XDG_CONFIG_HOME/kesa``
    (``~/.config/kesa``)."""
    import sys
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        return Path(base) / APP_NAME if base else Path.home() / "AppData" / "Roaming" / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "kesa"


def app_config_path() -> Path:
    """The desktop app's config file (it need not exist)."""
    return app_folder() / DEFAULT_CONFIG_NAME


def cli_config_path(given: Optional[str]) -> Optional[str]:
    """The config a command-line command uses when ``--config`` is not given.

    The app and the CLI share each payout's results file (runs/ beside the
    config): the double-pay checks between them rely on it. So: the given
    path; else ``kesa.toml`` in the current folder when there is one (None:
    every command's existing default); else the app's config when it exists;
    else None (the existing default: the current folder).

    Raises ConfigError when the current folder has its own ``runs/`` or key
    file AND the app has a config: switching silently to the app's runs/ would
    lose this folder's runs (a resume here would pay its rows again), and
    staying silently would split the histories. The user says which."""
    if given:
        return given
    here = Path.cwd()
    if (here / DEFAULT_CONFIG_NAME).exists():
        return None
    app = app_config_path()
    if not app.is_file():
        return None
    from .keystore import DEFAULT_KEY_FILENAME
    own = [n for n in ("runs", DEFAULT_KEY_FILENAME) if (here / n).exists()]
    if own:
        raise ConfigError(
            f"This folder has its own {' and '.join(own)}, and the Kesa app has its "
            f"config at {app}. Say which to use: --config \"{app}\" for the app's, or "
            f"put a kesa.toml here (it can be empty) to keep using this folder.")
    return str(app)


@dataclass
class Config:
    api_key: Optional[str] = field(default=None, repr=False)
    wallet_id: Optional[str] = None
    api_url: str = DEFAULT_API_URL
    # Fee buffer: the hybrid (per payment + % of the total), unless a flat
    # ``fee_buffer`` override is set. ``fee_policy`` is what a run is given.
    fee_per_payment: int = DEFAULT_FEE_PER_PAYMENT
    fee_percent: Decimal = DEFAULT_FEE_PERCENT
    fee_buffer: Optional[int] = None
    # Seconds a run waits before each payment after the first.
    wait_seconds: int = DEFAULT_WAIT_SECONDS
    backend: str = "blink"
    # The encrypted key file, when it exists. The CLI prompts for its password
    # and decrypts it into ``api_key`` just before a live send; ``api_key`` is
    # never filled from anywhere else.
    encrypted_key_path: Optional[str] = None
    # The NWC connection string (backend "nwc"): only ever decrypted from the
    # key file, like ``api_key``; it holds the secret that signs.
    nwc_uri: Optional[str] = field(default=None, repr=False)

    @property
    def fee_policy(self) -> FeeBuffer:
        return FeeBuffer(per_payment=self.fee_per_payment, percent=self.fee_percent,
                         flat=self.fee_buffer)

    def use_credential(self, cred) -> None:
        """Put an unlocked key file's credential where its backend reads it.
        Raises ConfigError when the file is for a different wallet than the
        settings say (so a secret is never handed to the wrong backend)."""
        if cred.backend != (self.backend or "blink"):
            raise ConfigError(
                f"The saved key is for {cred.backend}, but the settings say "
                f"{self.backend or 'blink'}. Connect your wallet again (Settings, or "
                "`kesa key set`). Nothing was sent.")
        if cred.backend == "nwc":
            self.nwc_uri = cred.secret
        else:
            if not blink_key_ok(cred.secret):
                raise ConfigError(NWC_AS_BLINK_KEY)
            self.api_key = cred.secret

    def require_credentials(self) -> None:
        """Ensure a live send can proceed. Raises ConfigError if not."""
        if (self.backend or "blink") == "nwc":
            if not self.nwc_uri:
                raise ConfigError(
                    "No NWC connection saved. Connect one in the app's Settings (or run "
                    "`kesa key set --backend nwc`): it is stored encrypted under a password.")
            name = nwc_uri_in_environment()
            if name:
                raise ConfigError(nwc_in_env_message(name))
            return
        if not self.api_key:
            raise ConfigError(
                "No API key saved. Run `kesa key set` (or connect a wallet in the "
                "app's Settings): it stores the key encrypted under a password.")
        if not self.wallet_id:
            raise ConfigError(
                "No wallet ID saved. Run `kesa key set` (or connect a wallet in the "
                "app's Settings) to save it.")


def _load_file(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Could not read config file {path}: {exc}") from exc


# --------------------------------------------------------------------------- #
# The settings file (kesa.toml): read, flatten, write. Never the API key.      #
# --------------------------------------------------------------------------- #
def load_settings_file(path) -> dict:
    """The settings file as written (tables kept); {} when absent. Raises
    ConfigError when it can't be read or isn't valid TOML."""
    return _load_file(Path(path))


def flatten_settings(data: dict) -> dict:
    """One flat dict: the [kesa] and [blink] tables, then the top-level keys."""
    flat: dict = {}
    for section in ("kesa", "blink"):
        if isinstance(data.get(section), dict):
            flat.update(data[section])
    flat.update({k: v for k, v in data.items() if not isinstance(v, dict)})
    return flat


def read_settings_lenient(path) -> dict:
    """The flat settings, or {} when the file is absent or unreadable (the app
    must still open; a save then rewrites it)."""
    try:
        return flatten_settings(_load_file(Path(path)))
    except ConfigError:
        return {}


_TOML_SHORT = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _toml_escape(s: str) -> str:
    """``s`` as the inside of a TOML basic string. Every control character
    (below U+0020, and U+007F) is escaped - TOML forbids them raw, and one
    written raw makes the whole file unreadable."""
    out = []
    for c in s:
        if c in _TOML_SHORT:
            out.append(_TOML_SHORT[c])
        elif c < " " or c == "\x7f":
            out.append(f"\\u{ord(c):04X}")
        else:
            out.append(c)
    return "".join(out)


def dump_settings(values: dict) -> str:
    """Serialise a flat {key: scalar} dict to a small TOML document under [kesa].

    Only str/bool/int/float scalars are written; anything else is skipped. Any
    ``api_key`` is dropped, so a plaintext key can never land in kesa.toml.
    """
    lines = [
        "# Kesa settings – written by the app's Settings and `kesa key set`.",
        "# Your API key is NEVER stored here: it is encrypted in kesa.key.enc and",
        "# unlocked by your password at send time. Never add it to this file.",
        "",
        "[kesa]",
    ]
    from .backends.nostr import looks_like_nwc_uri
    for key, val in values.items():
        if key == "api_key" or not re.fullmatch(r"[A-Za-z0-9_-]+", str(key)):
            continue
        if isinstance(val, str) and looks_like_nwc_uri(val):
            continue                 # a connection string is a secret: never here
        if isinstance(val, bool):
            lines.append(f"{key} = {'true' if val else 'false'}")
        elif isinstance(val, int):
            lines.append(f"{key} = {val}")
        elif isinstance(val, float):
            lines.append(f"{key} = {val!r}")
        elif isinstance(val, str):
            lines.append(f'{key} = "{_toml_escape(val)}"')
        # silently skip lists/dicts/None – nothing we persist needs them
    return "\n".join(lines) + "\n"


def configured_key_file(flat: dict, config_path=None) -> Path:
    r"""Where the encrypted key file is for these settings: KESA_KEY_FILE, else
    the file's ``key_file``, else kesa.key.enc beside the config (or here).

    The one rule for every command and the app, so a send never unlocks a
    different file from the one Settings changes. A relative ``key_file`` in
    the file is read from that file's folder (the app's current folder could be
    anywhere); a relative KESA_KEY_FILE from the current folder.

    Raises ConfigError for a ``key_file`` setting that names a network or device
    path (``\\server\share``, ``//server/share``, ``\\?\...``): a kesa.toml
    from a folder you were sent must never make Kesa reach out to another
    machine (on Windows, just looking would hand it your login hash) or keep
    your key there."""
    from .keystore import DEFAULT_KEY_FILENAME
    base = Path(config_path).resolve().parent if config_path else Path.cwd()
    env = os.getenv("KESA_KEY_FILE")
    if env:
        return Path(env)
    setting = flat.get("key_file")
    if setting:
        text = str(setting)
        where = f" in {config_path}" if config_path else ""
        if "\x00" in text:
            raise ConfigError(f"key_file{where} has a character a path can't have")
        if len(text) >= 2 and text[0] in "\\/" and text[1] in "\\/":
            raise ConfigError(f"key_file{where} points to another computer or a device "
                              f"({text}): keep the key file on this computer")
        # An absolute setting stays as it is; "a/../b" is shown as "b".
        return Path(os.path.normpath(base / text))
    return base / DEFAULT_KEY_FILENAME


def settings_key_file(config_path) -> Path:
    """configured_key_file for the settings file at ``config_path``. Raises
    ConfigError when that file exists but can't be read: its ``key_file`` is
    never guessed past."""
    return configured_key_file(flatten_settings(load_settings_file(config_path)),
                               str(config_path))


def load_config(config_path: Optional[str] = None,
                fee_buffer_override: Optional[int] = None,
                wait_override: Optional[int] = None) -> Config:
    """Build a Config from env + file. Env wins over file.

    config_path: explicit path; otherwise ``kesa.toml`` in the CWD if present.
    fee_buffer_override: a flat CLI value that beats both env and file.
    wait_override: a CLI wait between payments (seconds) that beats both.
    """
    if config_path:
        path = Path(config_path)
        if not path.exists():
            raise ConfigError(f"Config file not found: {path}")
    else:
        path = Path.cwd() / DEFAULT_CONFIG_NAME
    file_cfg = _load_file(path)

    # A config file may nest keys under a [kesa] or [blink] table, or keep them flat.
    flat = flatten_settings(file_cfg)

    # The API key never comes from here: a key in this file is refused (it is
    # sitting in plain text), and the environment is not read for it at all.
    if plaintext_key_in(file_cfg):
        raise ConfigError(plaintext_key_message(path))
    if nwc_uri_in(file_cfg):
        raise ConfigError(nwc_in_file_message(path))
    from .keystore import KNOWN_BACKENDS
    backend = str(flat.get("backend") or "blink").strip().lower()
    if backend not in KNOWN_BACKENDS:
        raise ConfigError(f"backend in {path} must be one of: {', '.join(KNOWN_BACKENDS)}.")
    wallet_id = os.getenv("BLINK_WALLET_ID") or flat.get("wallet_id")
    api_url = os.getenv("BLINK_API_URL") or flat.get("api_url") or DEFAULT_API_URL
    from .backends import ALLOWED_API_HOSTS, api_url_ok
    if not api_url_ok(str(api_url)):
        # Checked here, before any password is asked, and again where every
        # backend is built: a changed URL can never receive the key.
        raise ConfigError(
            f"The API URL (api_url in {path}, or BLINK_API_URL) must be https and "
            f"point to {', '.join(sorted(ALLOWED_API_HOSTS))}. Fix or delete it.")

    # The encrypted key file: flagged so the CLI can ask for its password just
    # before a live send.
    candidate = configured_key_file(flat, config_path)
    encrypted_key_path = str(candidate) if candidate.exists() else None

    # Fee buffer. The file decides first (with the old-key migration), then env
    # values beat it, then a flat CLI override beats everything.
    try:
        policy = policy_from_config(flat)
        per_payment, percent, fee_buffer = policy.per_payment, policy.percent, policy.flat
        env_per = os.getenv("KESA_FEE_PER_PAYMENT")
        env_pct = os.getenv("KESA_FEE_PERCENT")
        if env_per not in (None, ""):
            per_payment = parse_per_payment(env_per)
        if env_pct not in (None, ""):
            percent = parse_percent(env_pct)
        if env_per not in (None, "") or env_pct not in (None, ""):
            fee_buffer = None  # an env hybrid setting beats an old flat file key
        env_flat = os.getenv("KESA_FEE_BUFFER")
        if env_flat not in (None, ""):
            fee_buffer = parse_flat(env_flat)
        if fee_buffer_override is not None:
            fee_buffer = parse_flat(fee_buffer_override)
    except ValueError as exc:
        raise ConfigError(f"Fee buffer setting: {exc}") from exc

    # Wait between payments: file, then env, then the CLI flag.
    try:
        wait = flat.get(KEY_WAIT)
        env_wait = os.getenv("KESA_WAIT_SECONDS")
        if env_wait not in (None, ""):
            wait = env_wait
        if wait_override is not None:
            wait = wait_override
        wait_seconds = (DEFAULT_WAIT_SECONDS if wait in (None, "")
                        else parse_wait_seconds(wait))
    except ValueError as exc:
        raise ConfigError(f"{exc}.") from exc

    return Config(
        wallet_id=wallet_id or None,
        api_url=api_url,
        fee_per_payment=per_payment,
        fee_percent=percent,
        fee_buffer=fee_buffer,
        wait_seconds=wait_seconds,
        backend=backend,
        encrypted_key_path=encrypted_key_path,
    )
