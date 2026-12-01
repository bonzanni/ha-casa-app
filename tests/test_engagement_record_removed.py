"""The record of jobs and conversations is gone.

Nothing in the image names it, and what an older install left behind under
``/data`` (``engagements.json``, ``job-inbox/``, ``job-pads/``) is neither read
nor removed by a start: the steps that walk ``/data`` at boot leave those
paths byte for byte and mode for mode as they found them, and a fresh install
gets none of them. A memory store that still holds rows written under the
retired run kind keeps working.
"""
from __future__ import annotations

import collections
import json
import os
import sqlite3
import stat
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


def _leave_behind(data: Path) -> None:
    """What a release that still ran jobs wrote under ``/data``."""
    record = data / "engagements.json"
    record.write_text(json.dumps([{
        "id": "e1" * 16, "kind": "specialist", "role_or_type": "finance",
        "driver": "in_casa", "status": "active", "task": "Sort the invoices",
        "origin": {"channel": "telegram", "chat_id": "42"},
        "plugin_artifacts": [{"name": "probe", "artifact_id": ARTIFACT}]}]))
    os.chmod(record, 0o644)
    for folder, name, body in (("job-inbox", "e1.json", b'[{"text": "and the rest"}]'),
                               ("job-pads", "e1.pad", b'["## brief", "Sort the invoices"]')):
        (data / folder).mkdir()
        (data / folder / name).write_bytes(body)
        os.chmod(data / folder / name, 0o644)
        os.chmod(data / folder, 0o755)


@pytest.mark.parametrize("install", ["fresh", "upgraded"])
def test_a_start_neither_reads_nor_removes_what_an_older_install_left(tmp_path, install):
    root = tmp_path / "root"
    data = root / "data"
    data.mkdir(parents=True)
    if install == "upgraded":
        _leave_behind(data)
    before = _snapshot(data)

    # the steps of a start that walk /data and the stores
    report = private_state.enforce(root=str(root))
    assert report.credential_failures == [] and report.skipped_symlinks == []
    assert maintenance.run(root=str(root)) == "none"
    paths = store_gc.Paths(
        registry=root / "config" / "plugins" / "registry.json",
        plugin_store=root / "config" / "plugins" / "store",
        specialists_dir=root / "config" / "specialists",
        ledger=root / "config" / "plugins" / ".store-gc.json")
    (paths.plugin_store / "probe" / ARTIFACT).mkdir(parents=True)
    paths.specialist_store.mkdir(parents=True)
    paths.registry.write_text(json.dumps({"plugins": []}))
    removed = store_gc.run_boot_sweep(
        registry_valid=True, reconcile_ok=True, paths=paths, now=1_800_000_000.0)

    assert removed == {"plugins": [], "specialists": []}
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
