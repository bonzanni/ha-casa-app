"""#1095 — what the open-conversation warning must NOT change.

Regression tests in the change's diff (not red cases), each naming the mutant
of the #1095 code it kills:

- with no open conversations, every commit point behaves as before (mutant:
  always warn);
- the sequencer-ran kept arm keeps its "active" text (mutant: the not-active
  telling written into the shared envelope);
- the continuations of a confirmed uninstall carry its acknowledgement, and an
  acknowledgement must name one of the specialist's own engagements.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from test_pin_1095_warn_then_act import rollback  # noqa: F401 — fixture
from test_plugin_erase_flow import _spec, flow, sflow  # noqa: F401 — fixtures


@pytest.fixture
def reg(tmp_path, monkeypatch):
    import tools as tools_mod
    from engagement_registry import EngagementRegistry
    r = EngagementRegistry(tombstone_path=str(tmp_path / "engagements.json"))
    monkeypatch.setattr(tools_mod, "_engagement_registry", r)
    return r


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


async def _open(reg, *, slug="fin", task="Review household budget"):
    origin = {"channel": "telegram", "chat_id": "42", "user_id": 42, "role": "assistant"}
    return await reg.create(kind="specialist", role_or_type=slug, driver="in_casa",
                            task=task, origin=origin)


def _out(r) -> dict:
    return json.loads(r["content"][0]["text"])


async def test_no_open_conversations_means_no_warning(reg, sflow, funnel, rollback):
    import tools as tools_mod
    await _open(reg, slug="travel")          # another specialist's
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


async def test_a_confirmed_uninstalls_continuations_carry_its_acknowledgement(
        reg, sflow, funnel, monkeypatch):
    """Diff review r1 (terra S2): the calls Casa's continuations tell the model
    to make — after a Keep tap, and after the eraser's result — name the
    acknowledged conversations, so following them verbatim commits instead of
    warning the operator a second time. Read back from the delivered text, not
    assumed."""
    import ast
    import re
    import plugin_erase_consent as pec
    import plugin_erasure as pe
    tm = sflow.tm
    delivered: list = []

    def deliverer(question, asked):
        def deliver(text, fallback):
            delivered.append(text)
            return True
        return deliver
    monkeypatch.setattr(tm, "_configurator_deliverer", deliverer)
    a = await _open(reg)
    out = _out(await tm.specialist_uninstall.handler(
        {"slug": "fin", "acknowledged_conversations": [a.id]}))
    assert out.get("kind") == "erase_choice_pending", out
    [prompt] = sflow.prompts
    assert await prompt["continue_cb"](pec.KEEP) is True
    [keep] = delivered
    call = re.search(r"specialist_uninstall\((.*?)\) now", keep).group(1)
    kwargs = {k.strip(): ast.literal_eval(v.strip().replace("false", "False")
                                          .replace("true", "True"))
              for k, v in (part.split("=", 1) for part in
                           re.split(r",\s*(?=\w+=)", call))}
    assert kwargs.get("acknowledged_conversations") == [a.id], keep
    out = _out(await tm.specialist_uninstall.handler(kwargs))
    assert out.get("ok") is True, out
    assert sflow.uninstalled == [True]
    delivered.clear()
    await tm._deliver_erasure_outcome(
        "specialist_uninstall", "fin",
        [pe.ErasureOutcome("fin.bank", "1" * 64, "complete", "gone")],
        deliverer("q-1", ""), f", acknowledged_conversations={[a.id]!r}")
    assert f"acknowledged_conversations={[a.id]!r}" in delivered[-1]


async def test_an_acknowledgement_must_name_one_of_the_specialists_engagements(
        reg, rollback):
    """Diff review r2 (terra S2): a made-up id, or another specialist's, does
    not acknowledge the warning; an id the warning listed still does after
    that conversation closed, and a conversation opened since is named."""
    import tools as tools_mod
    a = await _open(reg)
    other = await _open(reg, slug="travel")
    for bogus in (["not-an-engagement-id"], [other.id]):
        out = _out(await tools_mod.specialist_rollback.handler(
            {"slug": "fin", "acknowledged_conversations": bogus}))
        assert out.get("kind") == "open_conversations_unconfirmed", (bogus, out)
    assert rollback.calls == 0
    await reg.try_transition_terminal(a.id, "cancelled")
    b = await _open(reg, task="Plan the holiday budget")
    out = _out(await tools_mod.specialist_rollback.handler(
        {"slug": "fin", "acknowledged_conversations": [a.id]}))
    assert out.get("ok") is True and rollback.calls == 1, out
    assert [row["engagement_id"] for row in out.get("opened_after_confirmation", [])] == [b.id]

