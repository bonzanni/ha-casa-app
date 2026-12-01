"""S8 plugin access profiles — the engagement record stores what was built.

``plugin_artifacts`` rows carry ``"profile"``; a narrow registry setter
persists it, and touches only the rows it names.
"""
from __future__ import annotations

from engagement_registry import EngagementRegistry


async def _registry(tmp_path):
    reg = EngagementRegistry(tombstone_path=tmp_path / "tomb.json")
    await reg.load()
    return reg


async def test_update_plugin_profiles_persists_the_effective_profile(tmp_path):
    reg = await _registry(tmp_path)
    rec = await reg.create(
        kind="specialist", role_or_type="finance", driver="in_casa",
        task="t", origin={},
        plugin_artifacts=({"name": "gmail", "artifact_id": "a", "path": "/p",
                           "manifest_name": "gmail", "profile": None},
                          {"name": "other", "artifact_id": "b", "path": "/q",
                           "manifest_name": "other", "profile": None}),
    )
    await reg.update_plugin_profiles(rec.id, {"gmail": "read"})
    assert [r["profile"] for r in rec.plugin_artifacts] == ["read", None]
    loaded = EngagementRegistry(tombstone_path=tmp_path / "tomb.json")
    await loaded.load()
    assert [r["profile"] for r in loaded.get(rec.id).plugin_artifacts] == ["read", None]


async def test_update_plugin_profiles_on_an_unknown_record_is_a_noop(tmp_path):
    reg = await _registry(tmp_path)
    await reg.update_plugin_profiles("missing", {"gmail": "read"})


async def test_update_plugin_profiles_touches_only_the_named_rows(tmp_path):
    """Only rows named in the mapping change (diff round 2, Astra A): a plugin
    the caller does not name keeps its recorded profile. (A build names a
    withheld plugin only with a profile name — #1186.)"""
    reg = await _registry(tmp_path)
    rec = await reg.create(
        kind="specialist", role_or_type="finance", driver="in_casa",
        task="t", origin={},
        plugin_artifacts=({"name": "gmail", "artifact_id": "a", "path": "/p",
                           "manifest_name": "gmail", "profile": "read"},
                          {"name": "other", "artifact_id": "b", "path": "/q",
                           "manifest_name": "other", "profile": "x"}),
    )
    await reg.update_plugin_profiles(rec.id, {"other": None})
    assert [r["profile"] for r in rec.plugin_artifacts] == ["read", None]

