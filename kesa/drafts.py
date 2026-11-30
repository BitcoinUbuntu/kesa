"""Drafts: a payout being built survives leaving the page.

A built payout used to live only in the page's hidden fields until it was sent,
so going Home or following a link lost it. Now the builder's input (rows, mode,
pot, memo) and the built payout CSV are kept as ONE current draft, a small JSON
file in ``drafts/`` beside the config (next to ``runs/``).

What stays true:
  * a draft can never send anything: continuing it lands on the built payout or
    the builder, and from there the normal preview -> Review -> tick + password;
  * the payout CSV is stored and handed back as the exact same text, so the
    payout's bytes (and so its results file, resume and repeat checks) do not
    change by passing through a draft;
  * only the whitelisted builder fields and the payout CSV are written - never a
    key, password or anything else from a request;
  * a file name is only ever built from a strictly validated id (the payout-id
    shape), so a request can never name another file;
  * writes are atomic (temp file + replace in the same folder).

A draft is retired (deleted) once its payout has a results file: the run record
takes over. A builder draft made by Edit remembers the run id of the payout it
was edited from (``from_run``), so it too is retired if that payout gets sent
from another page. The caller supplies the check, so this module never reads
runs.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Optional

DRAFTS_DIR_NAME = "drafts"
STEP_BUILT = "built"        # a built payout: continue on "Payout built"
STEP_BUILDER = "builder"    # the builder's input: continue in the builder
_STEPS = (STEP_BUILT, STEP_BUILDER)
# ``payout_id``: set only for a payout opened by "Fix failed rows" - the id
# its build stamps (the one the original run's moved rows name).
BUILDER_KEYS = ("roster", "mode", "pot", "memo_template", "payout_id")

# Draft ids share the payout-id shape (``p-YYYYMMDD-HHMM-xxxx``); a built draft
# is keyed by its own payout id. ASCII-only, matched in full.
_DRAFT_ID_RE = re.compile(r"p-[0-9]{8}-[0-9]{4}-[a-z0-9]{4}")
# A run id: the 32-hex hash naming a payout's results file in runs/.
_RUN_ID_RE = re.compile(r"[0-9a-f]{32}")
# A payout CSV is capped at 5 MiB on the way in; a draft holds it plus the roster.
_MAX_DRAFT_BYTES = 12 * 1024 * 1024
_VERSION = 1

# One writer at a time (the app serves requests on threads).
_LOCK = threading.Lock()


class DraftError(Exception):
    """A draft could not be saved (bad id, or the folder is not usable)."""


class DraftConflict(DraftError):
    """Saving would replace a draft the caller did not say it may replace."""


@dataclass
class Draft:
    draft_id: str
    step: str
    builder: Optional[Dict[str, str]]
    payout_csv: Optional[str]
    saved_at: str
    from_run: Optional[str] = None   # builder draft: the run id it was edited from


def valid_run_id(run_id: object) -> bool:
    return isinstance(run_id, str) and _RUN_ID_RE.fullmatch(run_id) is not None


def drafts_dir(config_path: str | Path) -> Path:
    return Path(config_path).parent / DRAFTS_DIR_NAME


def valid_draft_id(draft_id: object) -> bool:
    return isinstance(draft_id, str) and _DRAFT_ID_RE.fullmatch(draft_id) is not None


def _path_for(config_path: str | Path, draft_id: str) -> Optional[Path]:
    """The draft file for ``draft_id``, or None for anything but a valid id."""
    if not valid_draft_id(draft_id):
        return None
    return drafts_dir(config_path) / f"{draft_id}.json"


def _clean_builder(builder: Optional[Dict[str, object]]) -> Optional[Dict[str, str]]:
    """Only the builder's own fields, as strings; None without a roster."""
    if not builder:
        return None
    out = {k: str(builder.get(k) or "") for k in BUILDER_KEYS}
    if not out["payout_id"]:
        del out["payout_id"]         # only a "Fix failed rows" payout carries one
    return out if out["roster"].strip() else None


def save_draft(config_path: str | Path, *, draft_id: str, step: str,
               builder: Optional[Dict[str, object]] = None,
               payout_csv: Optional[str] = None,
               from_run: Optional[str] = None,
               may_replace: Optional[set] = None,
               must_exist: bool = False) -> Draft:
    """Write the ONE current draft (any other draft file is removed).

    Raises DraftError for a bad id/step/content, or if ``drafts/`` can't be made
    or written. Callers treat a failure as "no draft", never as a page error.

    ``may_replace`` (a set of draft ids): checked and written under one lock -
    if any OTHER draft file is there whose id is not in it, nothing is written
    and DraftConflict is raised (the builder never replaces a payout it was not
    told it may). ``must_exist``: only overwrite ``draft_id``'s own file; if it
    is gone (built, discarded or retired), raise DraftConflict rather than bring
    it back.
    """
    if not valid_draft_id(draft_id):
        raise DraftError("bad draft id")
    if step not in _STEPS:
        raise DraftError("bad draft step")
    clean = _clean_builder(builder)
    if payout_csv is not None and not isinstance(payout_csv, str):
        raise DraftError("bad payout")
    if step == STEP_BUILT and not (payout_csv or "").strip():
        raise DraftError("a built draft needs its payout")
    if step == STEP_BUILDER:
        if clean is None:
            raise DraftError("a builder draft needs its rows")
        payout_csv = None
    if step != STEP_BUILDER or not valid_run_id(from_run):
        from_run = None
    draft = Draft(draft_id=draft_id, step=step, builder=clean, payout_csv=payout_csv,
                  saved_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                  from_run=from_run)
    data = json.dumps({"version": _VERSION, "id": draft.draft_id, "step": draft.step,
                       "saved_at": draft.saved_at, "builder": draft.builder,
                       "payout_csv": draft.payout_csv, "from_run": draft.from_run},
                      ensure_ascii=False)
    folder = drafts_dir(config_path)
    target = folder / f"{draft_id}.json"
    with _LOCK:
        if must_exist and not target.is_file():
            raise DraftConflict("that draft is gone")
        if may_replace is not None:
            for other in _draft_files(folder):
                oid = other.name[:-len(".json")]
                if oid != draft_id and oid not in may_replace:
                    raise DraftConflict("another draft is saved")
        try:
            folder.mkdir(exist_ok=True)
            if not folder.is_dir():
                raise DraftError("drafts is not a folder")
            fd, tmp = tempfile.mkstemp(dir=folder, prefix=".draft-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, target)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except (OSError, ValueError) as exc:
            # The latest work could not be kept: an older draft must not stand in
            # for it, so none is offered.
            for old in _draft_files(folder):
                _unlink(old)
            raise DraftError("could not write the draft") from exc
        # One current draft: the latest work replaces any earlier one.
        for other in _draft_files(folder):
            if other.name != target.name:
                _unlink(other)
    return draft


def _draft_files(folder: Path):
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return []
    out = []
    for e in entries:
        if e.name.endswith(".json") and valid_draft_id(e.name[:-len(".json")]):
            try:
                if e.is_file():
                    out.append(Path(e.path))
            except OSError:
                continue
    return out


def _read(path: Path) -> Optional[Draft]:
    """Parse one draft file; None if it is missing, too big or malformed."""
    try:
        if path.stat().st_size > _MAX_DRAFT_BYTES:
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    draft_id, step = raw.get("id"), raw.get("step")
    if draft_id != path.name[:-len(".json")] or step not in _STEPS:
        return None
    builder = raw.get("builder")
    if builder is not None and not (isinstance(builder, dict) and all(
            isinstance(builder.get(k, ""), str) for k in BUILDER_KEYS)):
        return None
    payout_csv = raw.get("payout_csv")
    if payout_csv is not None and not isinstance(payout_csv, str):
        return None
    builder = _clean_builder(builder)
    if step == STEP_BUILT and not (payout_csv or "").strip():
        return None
    if step == STEP_BUILDER and builder is None:
        return None
    from_run = raw.get("from_run")
    return Draft(draft_id=draft_id, step=step, builder=builder,
                 payout_csv=payout_csv if step == STEP_BUILT else None,
                 saved_at=str(raw.get("saved_at") or ""),
                 from_run=from_run if (step == STEP_BUILDER
                                       and valid_run_id(from_run)) else None)


def _retired(draft: Draft, is_sent: Optional[Callable[[Draft], bool]]) -> bool:
    if is_sent is None:
        return False
    try:
        return bool(is_sent(draft))
    except Exception:
        return False


def load_draft(config_path: str | Path, draft_id: str, *,
               is_sent: Optional[Callable[[Draft], bool]] = None) -> Optional[Draft]:
    """The draft named ``draft_id``, or None. A draft whose payout has been sent
    (``is_sent``) is retired - deleted - and None is returned."""
    path = _path_for(config_path, draft_id)
    if path is None:
        return None
    with _LOCK:
        draft = _read(path)
        if draft is not None and _retired(draft, is_sent):
            _unlink(path)
            return None
        return draft


def current_draft(config_path: str | Path, *,
                  is_sent: Optional[Callable[[Draft], bool]] = None) -> Optional[Draft]:
    """The newest usable draft, or None. Retires any whose payout was sent."""
    with _LOCK:
        best = None
        for path in _draft_files(drafts_dir(config_path)):
            draft = _read(path)
            if draft is None:
                continue
            if _retired(draft, is_sent):
                _unlink(path)
                continue
            if best is None or draft.saved_at > best.saved_at:
                best = draft
        return best


def discard_draft(config_path: str | Path, draft_id: str) -> bool:
    """Delete the named draft. False for a bad id or nothing to delete."""
    path = _path_for(config_path, draft_id)
    if path is None:
        return False
    with _LOCK:
        return _unlink(path)


def _unlink(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except OSError:
        return False
