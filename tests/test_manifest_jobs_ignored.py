"""A plugin manifest that still declares ``casa.jobs`` installs and loads as
any other: Casa no longer reads the key, so neither a well-formed declaration
nor one an older Casa refused keeps the plugin out. Real store artifacts, the
real install validation, the real stored-artifact verdict, the real resolution
and its grants."""
from __future__ import annotations

import pytest

import plugin_store
from plugin_fixtures import entry, mk_artifact, mk_registry
from plugin_grants import grants_for_resolution
from plugin_registry import reload_snapshot, resolve_for

TARGET = "specialist:finance"
SERVER_GRANT = "mcp__plugin_ledger_ledger"

JOBS = {
    "declared": [{"name": "classify", "skill": "classify", "title": "Classify the ledger"}],
    "skill-missing": [{"name": "classify", "skill": "no-such-skill", "title": "Classify"}],
    "unknown-field": [{"name": "classify", "skill": "classify", "title": "Classify",
                       "batches": 3}],
    "not-a-list": "classify",
}


@pytest.mark.parametrize("jobs", list(JOBS.values()), ids=list(JOBS))
def test_a_manifest_that_still_declares_jobs_loads_and_the_key_is_ignored(tmp_path, jobs):
    store = tmp_path / "store"
    e = entry("ledger", [TARGET])
    art = mk_artifact(store, "ledger", e["artifact_id"], mcp_servers={"ledger": {}},
                      extra_manifest={"casa": {"jobs": jobs}},
                      extra_files={"skills/classify/SKILL.md": "# classify\n"})

    manifest = plugin_store.validate_manifest(art, "ledger")
    assert manifest["casa"]["jobs"] == jobs
    assert plugin_store.artifact_verdict(
        art, name="ledger", repo="o/r", revision=e["source"]["revision"], subdir="",
        artifact_id=e["artifact_id"]) is None

    reload_snapshot(registry_path=mk_registry(tmp_path, [e]), store_root=store)
    resolution = resolve_for(TARGET)
    assert [rp.name for rp in resolution.plugins] == ["ledger"]
    assert resolution.issues == []
    assert SERVER_GRANT in grants_for_resolution(resolution)
