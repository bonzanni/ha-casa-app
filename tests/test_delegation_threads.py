"""The store of delegations that can be followed up (#1805): which session
each one ran in, and each session's cost already counted."""
from __future__ import annotations

import json
import logging
import os
import stat

import pytest

import delegation_threads
from delegation_threads import ThreadKey, ThreadStore

pytestmark = [pytest.mark.unit]

SID = "44444444-4444-4444-8444-444444444444"
SID2 = "55555555-5555-4555-8555-555555555555"


def _key(delegation_id="d-1", agent="finance", caller="assistant", scope="telegram-v2-abc",
         clearance="private"):
    return ThreadKey(delegation_id, agent, caller, scope, clearance)


@pytest.fixture
def store(tmp_path):
    return ThreadStore(str(tmp_path / "data" / "delegation-threads.json"))


def test_an_entry_is_found_by_its_full_id_only(store):
    store.record(_key("0123456789abcdef"), SID)
    entry = store.get("0123456789abcdef")
    assert (entry.delegation_id, entry.agent, entry.caller, entry.scope, entry.clearance,
            entry.session_id) == ("0123456789abcdef", "finance", "assistant",
                                  "telegram-v2-abc", "private", SID)
    assert store.get("01234567") is None
    assert store.get("") is None
    assert store.get(None) is None and store.get(["0123456789abcdef"]) is None


def test_two_delegations_of_one_session_are_two_entries(store):
    store.record(_key("d-1"), SID)
    store.record(_key("d-2"), SID)
    assert store.get("d-1").session_id == store.get("d-2").session_id == SID


def test_the_cap_drops_the_oldest(store, monkeypatch):
    monkeypatch.setattr(delegation_threads, "MAX_THREADS", 3)
    for n in range(5):
        store.record(_key(f"d-{n}"), f"sid-{n}")
    assert [store.get(f"d-{n}") is not None for n in range(5)] == [
        False, False, True, True, True]


def test_the_store_holds_five_hundred_entries():
    assert delegation_threads.MAX_THREADS == 500


def test_a_cost_mark_is_kept_only_for_a_session_an_entry_names(store):
    assert store.cost_mark(SID) == 0.0
    store.raise_cost_mark(SID, 0.4)           # no entry names it: nothing is kept
    assert store.cost_mark(SID) == 0.0
    store.record(_key("d-1"), SID)
    store.raise_cost_mark(SID, 0.1)
    store.raise_cost_mark(SID, 0.25)
    store.raise_cost_mark(SID, 0.2)           # never lowered
    assert store.cost_mark(SID) == 0.25
    assert store.cost_mark(SID2) == 0.0
    assert store.cost_mark(None) == 0.0 and store.cost_mark("") == 0.0


def test_a_cost_mark_goes_with_the_last_entry_naming_its_session(store, monkeypatch):
    monkeypatch.setattr(delegation_threads, "MAX_THREADS", 2)
    store.record(_key("d-1"), SID)
    store.record(_key("d-2"), SID)
    store.raise_cost_mark(SID, 0.25)
    store.record(_key("d-3"), SID2)           # drops d-1: d-2 still names the session
    assert store.get("d-1") is None and store.cost_mark(SID) == 0.25
    store.record(_key("d-4"), SID2)           # drops d-2, the last one naming it
    assert store.get("d-2") is None and store.cost_mark(SID) == 0.0
    raw = json.loads(open(store._path, encoding="utf-8").read())
    assert SID not in raw["costs"]


def test_forgetting_a_session_drops_its_entries_and_its_mark(store):
    store.record(_key("d-1"), SID)
    store.record(_key("d-2"), SID)
    store.record(_key("d-3"), SID2)
    store.raise_cost_mark(SID, 0.25)
    store.raise_cost_mark(SID2, 0.5)
    store.forget_session(SID)
    assert store.get("d-1") is None and store.get("d-2") is None
    assert store.cost_mark(SID) == 0.0
    assert store.get("d-3").session_id == SID2 and store.cost_mark(SID2) == 0.5


def test_entries_and_marks_survive_a_reload(store):
    store.record(_key("d-1"), SID)
    store.record(_key("d-2", agent="browser", clearance="public"), SID2)
    store.raise_cost_mark(SID, 0.25)
    again = ThreadStore(store._path)
    assert again.get("d-1") == store.get("d-1")
    assert again.get("d-2") == store.get("d-2")
    assert again.cost_mark(SID) == 0.25 and again.cost_mark(SID2) == 0.0
    # the order survives too: the oldest is still the first to go
    again.record(_key("d-3"), SID)
    assert list(json.loads(open(store._path, encoding="utf-8").read())["entries"][n][
        "delegation_id"] for n in range(3)) == ["d-1", "d-2", "d-3"]


def test_the_file_is_private(store):
    store.record(_key(), SID)
    assert stat.S_IMODE(os.stat(store._path).st_mode) == 0o600


@pytest.mark.parametrize("content", ["{not json", "[]", '{"entries": 7, "costs": []}',
                                     '{"entries": [{"delegation_id": "d-1"}, 3]}'],
                         ids=["not-json", "a-list", "wrong-types", "partial-entries"])
def test_a_corrupt_file_is_ignored(tmp_path, caplog, content):
    path = tmp_path / "delegation-threads.json"
    path.write_text(content, encoding="utf-8")
    store = ThreadStore(str(path))
    with caplog.at_level(logging.WARNING, logger="delegation_threads"):
        assert store.get("d-1") is None
    assert store.cost_mark(SID) == 0.0
    # entries that do not parse are skipped; a file that is not the store's shape warns
    assert [r.levelname for r in caplog.records] == (
        [] if content.startswith('{"entries": [{') else ["WARNING"])
    # and the store works from there
    store.record(_key("d-9"), SID)
    assert ThreadStore(str(path)).get("d-9").session_id == SID


def test_an_unreadable_file_is_ignored_with_a_warning(tmp_path, caplog):
    path = tmp_path / "delegation-threads.json"
    path.mkdir()                              # opening it raises
    store = ThreadStore(str(path))
    with caplog.at_level(logging.WARNING, logger="delegation_threads"):
        assert store.get("d-1") is None
    assert [r.levelname for r in caplog.records] == ["WARNING"]


def test_the_store_is_listed_as_private_state():
    import private_state
    (entry,) = [e for e in private_state.FILES if e.path == delegation_threads.THREADS_PATH]
    assert delegation_threads.THREADS_PATH == "/data/delegation-threads.json"
    assert (entry.mode, entry.kind) == (0o600, private_state.PRIVATE)
