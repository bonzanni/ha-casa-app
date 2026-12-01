"""The record of jobs and conversations is gone.

Nothing in the image names it, and what an older install left behind under
``/data`` (``engagements.json``, ``engagements/``, ``job-inbox/``, ``job-pads/``)
is neither read nor removed by a start: the steps that walk ``/data`` at boot
open none of those paths and leave them byte for byte and mode for mode as they
found them, and a fresh install gets none of them. A memory store that still holds rows written under the
retired run kind keeps working.
"""
from __future__ import annotations

import collections
import contextlib
import json
import os
import sqlite3
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import private_state
import store_gc
from memory import maintenance, transcript_runs
from memory.store import MemoryStore

REPO = Path(__file__).resolve().parents[1]
ROOTFS = REPO / "casa" / "rootfs"
APP_ROOT = ROOTFS / "opt" / "casa"

#: The names of the removed record and of what started and ended a job.
NAMES = ("engagement_var", "EngagementRegistry", "emit_completion", "start_job")

#: A published specialist may still declare a tool this release removed; the
#: one set that accepts such a name at install is the only place naming it.
TOLERATED = {("specialist_component.py", "emit_completion"): 1}

#: What an older install may still hold under ``/data``.
LEFT_BEHIND = ("engagements.json", "job-inbox", "job-pads", "/engagements")


def _texts(root: Path):
    """``(relative path, text)`` of every text file under *root*."""
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        try:
            yield path.relative_to(root).as_posix(), path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue


def test_no_module_names_an_engagement():
    found: collections.Counter = collections.Counter()
    for rel, text in _texts(APP_ROOT):
        for name in NAMES:
            if text.count(name):
                found[(rel, name)] = text.count(name)
    assert dict(found) == TOLERATED


def test_nothing_in_the_image_names_what_an_older_install_left_under_data():
    found = sorted((rel, name) for rel, text in _texts(ROOTFS)
                   for name in LEFT_BEHIND if name in text)
    assert found == []
    for shipped in ("config.yaml", "translations/en.yaml"):
        assert "engagement_reap_days" not in (REPO / "casa" / shipped).read_text(
            encoding="utf-8")


def _snapshot(root: Path) -> dict:
    """Every path under *root*: its mode, and a file's bytes."""
    out = {}
    for path in sorted(root.rglob("*")):
        st = path.lstat()
        out[path.relative_to(root).as_posix()] = (
            stat.S_IMODE(st.st_mode),
            path.read_bytes() if path.is_file() else None)
    return out


ARTIFACT = "a" * 64
STALE = "b" * 64


ENGAGEMENT_ID = "e1" * 16


def _leave_behind(data: Path) -> None:
    """What a release that still ran jobs wrote under ``/data``: a record row
    with every field the previous version's writer put in it (its Telegram
    origin carrying its bot), and the three folders."""
    record = data / "engagements.json"
    record.write_text(json.dumps([{
        "id": ENGAGEMENT_ID, "kind": "specialist", "role_or_type": "finance",
        "driver": "in_casa", "status": "active", "started_at": 1_790_000_000.0,
        "last_user_turn_ts": 1_790_000_100.0, "completed_at": None,
        "sdk_session_id": "0b7c5c8e-6f1a-4b8e-9d1e-2f6a7b8c9d0e",
        "origin": {"channel": "telegram", "chat_id": "42", "user_id": "42",
                   "role": "assistant", "cid": "c1", "_tg_bot": 111,
                   "job": {"name": "probe:sort", "started_by": "operator"}},
        "task": "Sort the invoices", "tools_allowed": [],
        "permission_mode": "acceptEdits",
        "plugin_artifacts": [{"name": "probe", "artifact_id": ARTIFACT,
                              "path": f"/config/plugins/store/probe/{ARTIFACT}"}],
        "context_rebuild_pending": False, "terminal_notification_pending": False,
        "transcripts_reaped": False, "dm_posts": [[111, 42, 7]], "ui_posts": [],
        "questions": {}, "executor": "finance",
        "requester": {"role": "assistant", "route": {"_tg_bot": 111}},
        "delivery": [111, 42, None]}]))
    os.chmod(record, 0o644)
    work = data / "engagements" / ENGAGEMENT_ID / "plugin-job"
    work.mkdir(parents=True)
    (work / "notes.txt").write_bytes(b"page text the job kept")
    os.chmod(work / "notes.txt", 0o644)
    for folder, name, body in (("job-inbox", f"{ENGAGEMENT_ID}.json", b'[{"text": "and the rest"}]'),
                               ("job-pads", f"{ENGAGEMENT_ID}.pad", b'["## brief", "Sort the invoices"]')):
        (data / folder).mkdir()
        (data / folder / name).write_bytes(body)
        os.chmod(data / folder / name, 0o644)
        os.chmod(data / folder, 0o755)


#: What the audit hook records while a start's steps run; ``None`` when idle.
_opened: "list[str] | None" = None

#: The four names an older install left under ``/data``.
OLD_NAMES = ("engagements.json", "engagements", "job-inbox", "job-pads")


def _fd_path(fd: int) -> "str | None":
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None


def _audit(event: str, args: tuple) -> None:
    if _opened is None or event not in ("open", "os.listdir", "os.scandir"):
        return
    path = args[0] if args else None
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    if isinstance(path, int):                  # an fd-based listing: its directory
        path = _fd_path(path)
    if isinstance(path, (str, os.PathLike)):
        # resolved now, against the working directory of this moment; an open
        # relative to a directory descriptor is also resolved against that
        # directory by _resolving_os_open
        _opened.append(os.path.abspath(os.fspath(path)))


sys.addaudithook(_audit)


def _resolving_os_open(real):
    """``os.open`` that also records a descriptor-relative open resolved
    against its directory."""
    def wrapped(path, flags, mode=0o777, *, dir_fd=None):
        if _opened is not None and dir_fd is not None:
            base = _fd_path(dir_fd)
            if base is not None:
                _opened.append(os.path.normpath(
                    os.path.join(base, os.fsdecode(os.fspath(path)))))
        return real(path, flags, mode, dir_fd=dir_fd)
    return wrapped


@contextlib.contextmanager
def _recording_opens(monkeypatch):
    """Every path opened or listed while the block runs, as an absolute path."""
    global _opened
    monkeypatch.setattr(os, "open", _resolving_os_open(os.open))
    _opened = []
    try:
        yield _opened
    finally:
        _opened = None


def _touching(opened: list, data: Path) -> list:
    """The recorded paths that are, or are under, one of the four leftovers of
    the two monitored roots: the fixture's data directory and ``/data``."""
    old = [os.path.join(root, name)
           for root in (os.path.abspath(data), "/data") for name in OLD_NAMES]
    return sorted({p for p in opened
                   if any(p == o or p.startswith(o + os.sep) for o in old)})


@pytest.mark.parametrize("install", ["fresh", "upgraded"])
def test_a_start_neither_reads_nor_removes_what_an_older_install_left(
        tmp_path, monkeypatch, install):
    root = tmp_path / "root"
    data = root / "data"
    data.mkdir(parents=True)
    if install == "upgraded":
        _leave_behind(data)
    before = _snapshot(data)

    paths = store_gc.Paths(
        registry=root / "config" / "plugins" / "registry.json",
        plugin_store=root / "config" / "plugins" / "store",
        specialists_dir=root / "config" / "specialists",
        ledger=root / "config" / "plugins" / ".store-gc.json")
    (paths.plugin_store / "probe" / ARTIFACT).mkdir(parents=True)
    # an artifact whose wait is over, holding a folder of its own that bears
    # one of the leftovers' names: removing it touches nothing under /data
    stale = paths.plugin_store / "probe" / STALE / "job-pads"
    stale.mkdir(parents=True)
    (stale / "notes.pad").write_bytes(b"[]")
    paths.specialist_store.mkdir(parents=True)
    paths.registry.write_text(json.dumps({"plugins": []}))
    now = 1_800_000_000.0
    paths.ledger.write_text(json.dumps({
        "plugins": {STALE: now - 31 * 86400}, "specialists": {},
        "last_observed": now - 60}))

    # the steps of a start that walk /data and the stores
    with _recording_opens(monkeypatch) as opened:
        report = private_state.enforce(root=str(root))
        maintained = maintenance.run(root=str(root))
        removed = store_gc.run_boot_sweep(
            registry_valid=True, reconcile_ok=True, paths=paths, now=now)

    assert report.credential_failures == [] and report.skipped_symlinks == []
    assert maintained == "none"
    assert removed == {"plugins": [STALE], "specialists": []}
    assert opened, "the audit hook recorded nothing: the steps were not observed"
    assert _touching(opened, data) == []
    assert _snapshot(data) == before
    if install == "fresh":
        assert not any((data / name.strip("/")).exists() for name in LEFT_BEHIND)
    # the old record names the artifact, and that holds nothing: the store
    # cleanup counts it as unnamed from this start on
    assert ARTIFACT in json.loads(paths.ledger.read_text())["plugins"]


def test_a_store_holding_rows_of_the_retired_run_kind_keeps_working(tmp_path):
    """An older install registered a job's runs under the kind ``engagement``.
    Such rows are read, counted, pruned and forgotten like any other row that
    is not a delegated run's; only registering a new one is refused."""
    store = MemoryStore(str(tmp_path / "memory"))
    assert store.open()
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=400)).isoformat(timespec="microseconds")
    conn = sqlite3.connect(store.path)
    try:
        conn.executemany(
            "INSERT INTO transcript_runs (run_id, kind, role, directory, "
            "session_id, boot_id, started_at, confirmed_at) "
            "VALUES (?, 'engagement', 'finance', ?, ?, 'an-earlier-boot', ?, ?)",
            [("held", "/d/held", "s-held", old, None),
             ("done", "/d/done", "s-done", old, old)])
        conn.commit()
    finally:
        conn.close()

    assert transcript_runs.blocks_deletion(store, directory="/d/held")
    assert not transcript_runs.blocks_deletion(store, directory="/d/done",
                                              session_id="s-done")
    with store.transaction() as read:
        assert transcript_runs.unresolved_count(read) == 1
    assert transcript_runs.delegated_due(store, now=now) == []
    assert transcript_runs.prune_confirmed(store, now=now) == 1
    transcript_runs.confirm(store, "held")
    assert transcript_runs.forget(store, directory="/d/held") == 1
    with pytest.raises(ValueError):
        transcript_runs.register(store, kind="engagement", role="finance",
                                 directory="/d/new")
