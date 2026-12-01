"""What a rollback and an uninstall of a specialist do on the call, and what
the kept arm of a failed sequencer says.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from test_plugin_erase_flow import _spec, flow, sflow  # noqa: F401 — fixtures


@pytest.fixture
def rollback(monkeypatch):
    import specialist_bundle_journal
    import specialist_install
    import tools as tools_mod

    state = SimpleNamespace(calls=0, entries=0, during=None)
    monkeypatch.setattr(tools_mod, "_PLUGIN_TOOLS_LOCK", asyncio.Lock())

    def lib(**kw):
        state.calls += 1
        if state.during is not None:
            state.during()
        return (SimpleNamespace(slug="fin", state="active", last_activation_error=None),
                SimpleNamespace(slug="fin", removed_artifact_ids=(), journal_path=None))
    monkeypatch.setattr(specialist_install, "rollback_specialist", lib)

    async def seq(slug, **kw):
        return {"ok": True, "reloaded": ["fin"], "verify": {}}
    monkeypatch.setattr(tools_mod, "_bundle_reload_and_verify", seq)
    monkeypatch.setattr(specialist_bundle_journal, "complete", lambda p: None)
    monkeypatch.setattr(tools_mod, "_swap_removal_disclosure", lambda txn: {})
    real_run = tools_mod._run_bundle_transaction

    async def run(op):
        state.entries += 1
        return await real_run(op)
    monkeypatch.setattr(tools_mod, "_run_bundle_transaction", run)
    return state


@pytest.fixture
def funnel(monkeypatch):
    """Casa's channel and bus, counted. `chat_id` is the operator's, so the
    erase gate still finds an operator identity on the same channel."""
    import tools as tools_mod
    tch = MagicMock(name="telegram")
    tch.chat_id = "42"
    cm = SimpleNamespace(get=lambda name: tch if name == "telegram" else None)
    bus = MagicMock(name="bus")
    bus.notify = AsyncMock()
    monkeypatch.setattr(tools_mod, "_channel_manager", cm, raising=False)
    monkeypatch.setattr(tools_mod, "_bus", bus, raising=False)
    return SimpleNamespace(tch=tch, bus=bus)


def _out(r) -> dict:
    return json.loads(r["content"][0]["text"])


async def test_no_open_conversations_means_no_warning(sflow, funnel, rollback):
    import tools as tools_mod
    out = _out(await tools_mod.specialist_rollback.handler({"slug": "fin"}))
    assert out.get("ok") is True and rollback.calls == 1, out
    sflow.specs = []
    out = _out(await tools_mod.specialist_uninstall.handler({"slug": "fin"}))
    assert out.get("ok") is True and sflow.uninstalled == [True], out
    assert "closed_conversations" not in out


async def test_the_sequencer_ran_kept_arm_keeps_its_active_text(monkeypatch):
    import tools as tools_mod

    async def kept(txn):
        return {"kept_new_version": True, "disk_ok": True}
    monkeypatch.setattr(tools_mod, "_bundle_compensate", kept)
    monkeypatch.setattr(tools_mod, "_swap_removal_disclosure", lambda txn: {})
    env = await tools_mod._bundle_seq_failure(
        SimpleNamespace(slug="fin"), {"ok": False, "kind": "postcondition_failed"}, slug="fin")
    assert env["kept_new_version"] is True
    assert "active and stays active" in env["outcome"]
    assert "not active yet" not in env["outcome"]
