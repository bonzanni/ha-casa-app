"""#1095 — when a specialist change reaches NEW conversations (release-text pin).

A persona applied to a specialist, and an upgrade or a rollback that completes,
each reload the specialist themselves: the persona apply after its commit (the
override lives in the specialist's instance tuple under `specialists/`, which the
config repository never tracks, so no `config_git_commit` can see it —
INV-TOOL-014), the upgrade and rollback in the bundle sequencer. These tests pin
both through the real handler and the real sequencer, counting `reload.dispatch`
calls.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.asyncio


def _out(r) -> dict:
    return json.loads(r["content"][0]["text"])


@pytest.fixture
def persona(monkeypatch, tmp_path):
    """Every precondition of `persona_apply`'s specialist arm satisfied, the
    library apply (the commit) counted."""
    import agent_loader
    import persona_install
    import persona_pack
    import role_artifact
    import role_slot
    import specialist_registry
    import tools as tools_mod

    calls: list = []
    monkeypatch.setattr(tools_mod, "_PLUGIN_TOOLS_LOCK", asyncio.Lock())
    monkeypatch.setattr(persona_install, "installed_personas_root", lambda: tmp_path)
    monkeypatch.setattr(persona_pack, "load_persona_pack",
                        lambda *a, **k: SimpleNamespace(persona_id="acme/calm", version="1.0.0"))

    class _Index:
        def load(self):
            return None

        def installed_component_role_dirs(self):
            return {"fin": tmp_path / "fin"}
    monkeypatch.setattr(specialist_registry, "InstalledSpecialistIndex", _Index)
    monkeypatch.setattr(role_artifact, "load_role_artifact", lambda d: object())
    monkeypatch.setattr(role_slot, "materialize_role", lambda **k: object())
    monkeypatch.setattr(role_slot, "_ha_model_options", lambda: {})
    monkeypatch.setattr(agent_loader, "make_candidate_compile_validator",
                        lambda role: (lambda *a, **k: None))

    def apply(**kw):
        calls.append(kw)
        return SimpleNamespace(binding=SimpleNamespace(binding_digest="d" * 8))
    monkeypatch.setattr(persona_install, "apply_persona_override", apply)
    return calls


def _persona_args(**extra):
    return {"target_role_id": "specialist:fin", "persona_id": "acme/calm",
            "persona_version": "1.0.0", **extra}


def _record(monkeypatch, envelope=None) -> list:
    import reload as reload_mod
    import tools as tools_mod
    calls: list = []

    async def rec(scope, **kw):
        # (scope, role, the plugin-tools lock held while the reload ran)
        calls.append((scope, kw.get("role"), tools_mod._PLUGIN_TOOLS_LOCK.locked()))
        return dict(envelope or {"status": "ok"})
    monkeypatch.setattr(reload_mod, "dispatch", rec)
    monkeypatch.setattr(tools_mod, "_regenerate_plugin_health_guarded",
                        AsyncMock())
    return calls


@pytest.fixture
def live_runtime(monkeypatch):
    import agent as agent_mod
    monkeypatch.setattr(agent_mod, "active_runtime", SimpleNamespace(), raising=False)


async def test_a_committed_specialist_persona_apply_reloads_the_specialist(
        persona, monkeypatch, live_runtime):
    """The commit of the override, then ONE `agent` reload of that specialist,
    after the plugin-tools lock is released, its envelope in the reply."""
    import tools as tools_mod
    calls = _record(monkeypatch)
    out = _out(await tools_mod.persona_apply.handler(_persona_args()))
    assert out.get("ok") is True, out
    assert len(persona) == 1
    assert calls == [("agent", "fin", False)]
    assert out["reload"]["status"] == "ok" and "warning" not in out


async def test_a_refused_specialist_persona_apply_reloads_nothing(
        persona, monkeypatch, live_runtime):
    """An apply the library refuses commits nothing, so nothing is reloaded."""
    import persona_install
    import tools as tools_mod
    calls = _record(monkeypatch)

    def refuse(**kw):
        raise ValueError("the persona does not fit this role")
    monkeypatch.setattr(persona_install, "apply_persona_override", refuse)
    out = _out(await tools_mod.persona_apply.handler(_persona_args()))
    assert out.get("ok") is False and out.get("kind") == "incompatible", out
    assert len(persona) == 0
    assert calls == []


async def test_a_failed_persona_reload_is_reported(persona, monkeypatch, live_runtime):
    import tools as tools_mod
    calls = _record(monkeypatch, {"status": "error", "kind": "load_error",
                                  "message": "boom"})
    out = _out(await tools_mod.persona_apply.handler(_persona_args()))
    assert out.get("ok") is True and len(calls) == 1
    assert out["reload"]["kind"] == "load_error"
    assert "not live" in out["warning"]


async def test_the_bundle_sequencer_reloads_an_installed_specialist(monkeypatch, tmp_path):
    import agent as agent_mod
    import tools as tools_mod
    from test_plugin_tools import _State, _pr, _wire
    _wire(monkeypatch, tmp_path, _State(), publish=_pr())
    calls = _record(monkeypatch)
    monkeypatch.setattr(agent_mod, "active_runtime", SimpleNamespace(), raising=False)
    monkeypatch.setattr(tools_mod, "_specialist_target_pending", lambda rt, s: False)
    seq = await tools_mod._bundle_reload_and_verify(
        "fin", removed_artifact_ids=[], targets_removed=[])
    assert [c[:2] for c in calls].count(("agent", "fin")) == 1
    assert seq.get("reloaded") == ["specialist:fin"]
