"""Which delegations can be followed up, and in which session each one ran (#1805).

``delegate_to_agent`` takes an optional ``follow_up_to``: the id of an earlier
task the same agent gave the same specialist in the same conversation. Casa
then resumes the SDK session that earlier task ran in, so the specialist still
has what it read, asked and proposed. This store is what makes that lookup
possible: one entry per delegation that can be followed up, written as its run
starts, naming who delegated to whom, in which conversation, at which
clearance, and the session the run used. A follow-up writes an entry of its
own for the same session, so either id continues it.

Nothing about content is kept here: the conversation itself is the transcript
the SDK keeps in the specialist's working directory. An entry therefore lives
as long as that transcript does. The store has no clock: the entries of a
session are dropped when a follow-up finds its transcript gone
(:meth:`ThreadStore.forget_session`), and the store holds at most
``MAX_THREADS`` entries, the oldest going first.

The store also keeps, per session its entries name, the highest cumulative
cost already counted for it. A resumed session reports its running total, so
the cost of one run is the total less that mark (``tools._run_delegated_turn``
reads it beside the mark a plugin binding keeps). A mark goes with the last
entry naming its session.

The file is ``/data/delegation-threads.json`` (``0600``). A file that cannot be
read is ignored with a warning: earlier tasks then cannot be followed up, and
the delegating agent is told to delegate afresh.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import threading
from typing import Any

from atomic_io import PRIVATE, atomic_write_json

logger = logging.getLogger(__name__)

THREADS_PATH = "/data/delegation-threads.json"
MAX_THREADS = 500


@dataclasses.dataclass(frozen=True)
class ThreadKey:
    """One delegation that can be followed up: its id, the specialist it went
    to, the agent that delegated, Casa's key for that agent's conversation in
    the chat, and the clearance the specialist's memory view was served at."""
    delegation_id: str
    agent: str
    caller: str
    scope: str
    clearance: str


@dataclasses.dataclass(frozen=True)
class Entry:
    """A :class:`ThreadKey`'s fields and the session its run used."""
    delegation_id: str
    agent: str
    caller: str
    scope: str
    clearance: str
    session_id: str


_FIELDS = tuple(f.name for f in dataclasses.fields(Entry))


def _entry(raw: Any) -> "Entry | None":
    if not isinstance(raw, dict):
        return None
    values = [raw.get(name) for name in _FIELDS]
    if not all(isinstance(v, str) and v for v in values):
        return None
    return Entry(*values)


class ThreadStore:
    def __init__(self, path: str = THREADS_PATH) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._loaded = False
        # by delegation id, oldest first
        self._entries: dict[str, Entry] = {}
        self._costs: dict[str, float] = {}

    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            with open(self._path, encoding="utf-8") as fh:
                raw = json.load(fh)
            entries, costs = raw.get("entries", []), raw.get("costs", {})
            if not isinstance(entries, list) or not isinstance(costs, dict):
                raise ValueError("entries is not a list or costs is not an object")
            for item in entries:
                entry = _entry(item)
                if entry is not None:
                    self._entries[entry.delegation_id] = entry
            named = {e.session_id for e in self._entries.values()}
            for sid, mark in costs.items():
                if (sid in named and isinstance(mark, (int, float))
                        and not isinstance(mark, bool)):
                    self._costs[sid] = float(mark)
        except FileNotFoundError:
            return
        except Exception:  # noqa: BLE001 — a corrupt store loses its entries, loudly
            self._entries.clear()
            self._costs.clear()
            logger.warning("delegation threads: unreadable store %s ignored; earlier "
                           "tasks cannot be followed up", self._path, exc_info=True)

    def _prune_and_save_locked(self) -> None:
        for delegation_id in list(self._entries)[:max(len(self._entries) - MAX_THREADS, 0)]:
            del self._entries[delegation_id]
        named = {e.session_id for e in self._entries.values()}
        for sid in [s for s in self._costs if s not in named]:
            del self._costs[sid]
        try:
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            atomic_write_json(
                self._path,
                {"entries": [dataclasses.asdict(e) for e in self._entries.values()],
                 "costs": self._costs},
                mode=PRIVATE)
        except OSError:
            logger.warning("delegation threads: could not write %s", self._path,
                           exc_info=True)

    def record(self, key: ThreadKey, session_id: str) -> None:
        """The delegation *key* ran, or is running, in *session_id*."""
        with self._lock:
            self._load_locked()
            self._entries.pop(key.delegation_id, None)
            self._entries[key.delegation_id] = Entry(
                **dataclasses.asdict(key), session_id=session_id)
            self._prune_and_save_locked()

    def get(self, delegation_id: Any) -> "Entry | None":
        """The entry of exactly *delegation_id*, the full id; never a prefix."""
        if not isinstance(delegation_id, str) or not delegation_id:
            return None
        with self._lock:
            self._load_locked()
            return self._entries.get(delegation_id)

    def forget_session(self, session_id: str) -> None:
        """The transcript of *session_id* is gone: every entry naming it goes,
        and its cost mark with them."""
        with self._lock:
            self._load_locked()
            gone = [d for d, e in self._entries.items() if e.session_id == session_id]
            if not gone:
                return
            for delegation_id in gone:
                del self._entries[delegation_id]
            self._prune_and_save_locked()

    def cost_mark(self, session_id: "str | None") -> float:
        """The highest cumulative cost counted for *session_id*; 0 when no
        entry names it."""
        with self._lock:
            self._load_locked()
            return self._costs.get(session_id, 0.0) if session_id else 0.0

    def raise_cost_mark(self, session_id: "str | None", total: float) -> None:
        """*total* is counted for *session_id*: its mark rises to it, when an
        entry names the session."""
        with self._lock:
            self._load_locked()
            if not session_id or not any(e.session_id == session_id
                                         for e in self._entries.values()):
                return
            if total > self._costs.get(session_id, 0.0):
                self._costs[session_id] = float(total)
                self._prune_and_save_locked()


THREADS = ThreadStore()
