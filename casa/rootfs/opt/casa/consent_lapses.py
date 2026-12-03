"""Plugin consent cards that timed out unanswered.

A trigger, callback or event consent card that Telegram accepted and that
nobody answered before it expired is recorded here, under the plugin's
artifact: ``{"<artifact_id>": ["<kind>:<identity>", ...]}`` with kind in
``trigger`` / ``callback`` / ``event``.

One reader: the three reconcilers' ``_fire_consent_prompts`` loops, which do
not post a card again for a recorded consent that has no explicit denial.
Nothing that decides acks, routing, setup-round membership, settlement or
setup dispatch reads this file: a recorded consent is still pending and
still unrouted, and a trigger or callback consent is sealed into its plugin's
setup round by every authoritative pass, record or not. ``consent_reprompt`` (the
reconcilers' ``reprompt_pending``) does not read it either.

Writers: a consent card's finish hook records the timeout, and only for a
card that was posted while its request was live; a tap on a later card for
the same consent (either button) forgets it; ``tools._invalidate_lifecycle``
forgets everything recorded for an artifact that changed or was removed.

Every failure reads as "nothing recorded", so Casa asks, and none of the
four functions raises. The module is in one of two states:

* the file is the truth (:data:`_unsaved` is ``None``): every call reads it.
  A file that does not exist is an ordinary empty store.
* the file is not to be trusted (:data:`_unsaved` holds the state to write):
  :func:`lapsed` answers False for every consent, and every ``record``,
  ``forget`` and ``forget_artifact`` starts from that state and writes it,
  whether or not the call changed it. A write that succeeds makes the file
  the truth again.

Two things put the module in the second state. A failed write keeps the state
it should have written. A read that cannot establish what the file holds (any
read error but a missing file, or content that is not a valid store), in a
lookup as much as in a change, starts from EMPTY: what the file held is
dropped by the next successful write, which costs one more card per dropped
record. The file is never read while it is not trusted, so no write brings
back a record that was erased or could not be read. That state is process
memory: a restart while the file is still stale reads the stale file.

Synchronous, called on the event loop.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import atomic_io

logger = logging.getLogger(__name__)

PATH = Path("/data/consent-lapses.json")

#: The state to write while the file is not to be trusted (see the module
#: docstring); ``None`` while the file is the truth.
_unsaved: "dict[str, list[str]] | None" = None


def _key(kind: str, identity: str) -> str:
    return f"{kind}:{identity}"


def _read() -> "dict[str, list[str]] | None":
    """What the file holds: empty when it does not exist, ``None`` when that
    cannot be established (a read error, or content that is not a map of
    artifact id to a list of strings)."""
    try:
        data = json.loads(PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001 — unreadable or not JSON
        logger.warning("%s cannot be read (%s)", PATH, exc)
        return None
    if not isinstance(data, dict) or not all(
            isinstance(keys, list) and all(isinstance(k, str) for k in keys)
            for keys in data.values()):
        logger.warning("%s is not a valid store", PATH)
        return None
    return data


def _current() -> "dict[str, list[str]]":
    """The state a call works on: the file's while it is the truth, else the
    one kept in memory. A file whose content cannot be established stops
    being the truth here, and the state starts empty."""
    global _unsaved
    if _unsaved is None:
        data = _read()
        if data is not None:
            return data
        _unsaved = {}
        logger.warning(
            "%s is not trusted until it has been written again; no consent "
            "card is held back meanwhile", PATH)
    return _unsaved


def _save(data: "dict[str, list[str]]") -> None:
    """Write *data* as the whole state. A failure keeps it in memory, where
    it stops every suppression until a later write succeeds."""
    global _unsaved
    try:
        atomic_io.atomic_write_json(PATH, data, mode=atomic_io.PRIVATE)
    except Exception:  # noqa: BLE001 — see the module docstring
        _unsaved = data
        logger.warning(
            "%s could not be written; no consent card is held back until a "
            "later write succeeds", PATH, exc_info=True)
    else:
        _unsaved = None


def _distrust(what: str) -> None:
    """An unexpected failure inside a call: the file is not the truth any
    more (reached only from the catch-alls below)."""
    global _unsaved
    if _unsaved is None:
        _unsaved = {}
    logger.warning("consent lapse %s failed; no consent card is held back "
                   "until a later write succeeds", what, exc_info=True)


def lapsed(artifact_id: str, kind: str, identity: str) -> bool:
    """Whether a card for this consent timed out unanswered under
    *artifact_id* and nothing has forgotten it since. False for everything
    while the file is not trusted, which a failed read here makes it."""
    try:
        data = _current()
        return (_unsaved is None
                and _key(kind, identity) in data.get(artifact_id, ()))
    except Exception:  # noqa: BLE001
        _distrust("lookup")
        return False


def record(artifact_id: str, kind: str, identity: str) -> None:
    """A card for this consent timed out unanswered."""
    try:
        data = _current()
        keys = data.setdefault(artifact_id, [])
        if _key(kind, identity) not in keys:
            keys.append(_key(kind, identity))
            _save(data)
        elif _unsaved is not None:
            _save(data)
    except Exception:  # noqa: BLE001 — unrecorded only means asked again
        _distrust("record")


def forget(artifact_id: str, kind: str, identity: str) -> None:
    """The person answered a card for this consent."""
    try:
        data = _current()
        keys = data.get(artifact_id, [])
        if _key(kind, identity) in keys:
            keys.remove(_key(kind, identity))
            if not keys:
                del data[artifact_id]
            _save(data)
        elif _unsaved is not None:
            _save(data)
    except Exception:  # noqa: BLE001 — never into a consent commit
        _distrust("forget")


def forget_artifact(artifact_id: str) -> None:
    """*artifact_id* changed or was removed: nothing recorded for it stands."""
    try:
        data = _current()
        if data.pop(artifact_id, None) is not None or _unsaved is not None:
            _save(data)
    except Exception:  # noqa: BLE001 — never into a plugin mutation
        _distrust("forget_artifact")
