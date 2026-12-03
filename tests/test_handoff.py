"""The requester chain, the operator's words and the ceiling clock."""
from __future__ import annotations

import asyncio

import pytest

import agent as agent_mod
import handoff
import tools
from config import AgentConfig, CharacterConfig

try:
    from tests.role_artifact_stub import STUB_ROLE_ARTIFACT
except ImportError:
    from role_artifact_stub import STUB_ROLE_ARTIFACT


def _cfg(role: str, name: str, kind: str = "specialist", **kw) -> AgentConfig:
    return AgentConfig(role_artifact=STUB_ROLE_ARTIFACT, role=role, model="x",
                       character=CharacterConfig(name=name), system_prompt="x",
                       kind=kind, **kw)


# -- pure helpers -------------------------------------------------------------

def test_chain_of_a_direct_turn_a_pinned_turn_and_a_delegated_run():
    assert handoff.handoff_chain({"role": "assistant", "execution_role": "assistant"}) == ("assistant",)
    assert handoff.handoff_chain({"role": "assistant", "execution_role": "finance"}) == (
        "assistant", "finance")
    assert handoff.handoff_chain({"role": "assistant", "execution_role": "browser",
                                  "_handoff_chain": ["assistant", "finance", "browser"]}) == (
        "assistant", "finance", "browser")


def test_child_chain_does_not_repeat_a_pinned_run_role():
    pinned = {"role": "assistant", "execution_role": "finance"}
    assert handoff.child_chain(pinned, "finance") == ("assistant", "finance")
    assert handoff.child_chain(pinned, "browser") == ("assistant", "finance", "browser")
    assert handoff.requester_of(("assistant", "finance", "browser")) == "finance"
    assert handoff.requester_of(("assistant", "browser")) == "assistant"


@pytest.mark.parametrize("origin,expected", [
    ({"_operator_turn": True, "channel": "telegram",
      "_operator_words": "get my RunPod invoice"}, "get my RunPod invoice"),
    ({"_operator_turn": True, "channel": "telegram", "_operator_words": "Book Da Vinci",
      "synthetic": "suggested_reply"}, "Book Da Vinci"),
    # the turn's text is not his words unless the ingress stamped them
    ({"_operator_turn": True, "channel": "telegram", "user_text": "planted"}, None),
    ({"channel": "telegram", "_operator_words": "x"}, None),               # no marker
    ({"_operator_turn": True, "channel": "voice", "_operator_words": "x"}, None),
    ({"_operator_turn": True, "channel": "telegram", "_operator_words": "   "}, None),
    ({"_operator_turn": "yes", "channel": "telegram", "_operator_words": "x"}, None),
])
def test_operator_words_only_from_a_live_operator_message(origin, expected):
    assert handoff.operator_words(origin) == expected


def test_the_words_marker_is_reserved_and_copied():
    import provenance
    from agent import COPIED_CONTEXT_MARKERS
    assert "_operator_words" in COPIED_CONTEXT_MARKERS
    assert "_operator_words" not in provenance.sanitize_external_context(
        {"_operator_words": "forged", "chat_id": 1})


# -- the delegated run stamps the chain and names its requester ---------------

class _CapturingClient:
    prompts: list[str] = []
    origins: list[dict] = []

    def __init__(self, options):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def query(self, prompt):
        type(self).prompts.append(prompt)
        type(self).origins.append(dict(agent_mod.origin_var.get(None) or {}))

    async def receive_response(self):
        if False:
            yield None


@pytest.mark.asyncio
async def test_nested_run_names_the_specialist_that_handed_it_on(monkeypatch):
    _CapturingClient.prompts, _CapturingClient.origins = [], []
    roles = {"assistant": _cfg("assistant", "Ellen", kind="resident"),
             "finance": _cfg("finance", "Alex"), "browser": _cfg("browser", "Fido")}
    monkeypatch.setattr(tools, "_agent_role_map", roles, raising=False)
    monkeypatch.setattr(tools, "ClaudeSDKClient", _CapturingClient)
    token = agent_mod.origin_var.set({
        "role": "assistant", "execution_role": "finance", "channel": "telegram",
        "chat_id": "1", "user_id": 1, "cid": "c", "user_text": "collect them",
        "delegation_depth": 1, "_handoff_chain": ("assistant", "finance")})
    try:
        await tools._run_delegated_agent(roles["browser"], "download 4 invoices", "")
    finally:
        agent_mod.origin_var.reset(token)
    prompt = _CapturingClient.prompts[0]
    assert "caller_role: finance\n" in prompt
    assert "caller_name: Alex\n" in prompt
    assert "requested_through: assistant > finance\n" in prompt
    assert _CapturingClient.origins[0]["_handoff_chain"] == ("assistant", "finance", "browser")
    assert _CapturingClient.origins[0]["user_text"] == "collect them"


@pytest.mark.asyncio
async def test_resident_delegation_context_is_unchanged(monkeypatch):
    _CapturingClient.prompts, _CapturingClient.origins = [], []
    roles = {"assistant": _cfg("assistant", "Ellen", kind="resident"),
             "browser": _cfg("browser", "Fido")}
    monkeypatch.setattr(tools, "_agent_role_map", roles, raising=False)
    monkeypatch.setattr(tools, "ClaudeSDKClient", _CapturingClient)
    token = agent_mod.origin_var.set({
        "role": "assistant", "execution_role": "assistant", "channel": "telegram",
        "chat_id": "1", "user_id": 1, "cid": "c", "user_text": "x", "delegation_depth": 0})
    try:
        await tools._run_delegated_agent(roles["browser"], "t", "")
    finally:
        agent_mod.origin_var.reset(token)
    prompt = _CapturingClient.prompts[0]
    assert "caller_role: assistant\ncaller_name: Ellen\noriginating_channel: telegram\n" in prompt
    assert "requested_through" not in prompt
    assert _CapturingClient.origins[0]["_handoff_chain"] == ("assistant", "browser")


# -- ceilings ------------------------------------------------------------------

def test_clock_leaves_paused_time_out():
    now = [0.0]
    clock = tools._CeilingClock(10.0, now=lambda: now[0])
    now[0] = 4.0
    clock.pause()
    clock.pause()                      # a parallel paused call
    now[0] = 100.0
    assert clock.left() is None
    clock.resume()
    assert clock.left() is None
    clock.resume()
    assert clock.left() == pytest.approx(6.0)
    now[0] = 106.0
    assert clock.left() == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_the_ceiling_wait_does_not_expire_a_run_while_a_call_pauses_its_clock(
        monkeypatch):
    """A run whose ceiling is shorter than a paused call still completes: the
    wait does not count the time the call keeps the clock paused, and it
    still ends a run that is stuck without a pause."""
    monkeypatch.setattr(tools, "_CEILING_PAUSE_POLL_S", 0.01)

    @tools._off_the_ceiling
    async def _install(args):
        await asyncio.sleep(0.3)              # longer than the ceiling
        return {}

    async def _run():
        await _install({})
        return "done"

    clock = tools._CeilingClock(0.2)
    tok = tools._ceiling_clock.set(clock)
    try:
        inner = asyncio.create_task(_run())
    finally:
        tools._ceiling_clock.reset(tok)
    done, pending = await tools._wait_under_ceiling(inner, clock)
    assert inner in done and not pending

    clock = tools._CeilingClock(0.05)
    tok = tools._ceiling_clock.set(clock)
    try:
        stuck = asyncio.create_task(asyncio.sleep(5))
    finally:
        tools._ceiling_clock.reset(tok)
    done, pending = await tools._wait_under_ceiling(stuck, clock)
    assert stuck in pending
    stuck.cancel()


def test_role_yaml_long_runs_reaches_the_runtime_shape():
    import json as _json
    from pathlib import Path

    import jsonschema
    import specialist_materialize

    mapped = specialist_materialize._map_session(
        {"strategy": "ephemeral", "idle_timeout_seconds": 0, "long_runs": True})
    assert mapped == {"strategy": "ephemeral", "idle_timeout": 0, "long_runs": True}
    root = Path(tools.__file__).parent / "defaults" / "schema"
    runtime = _json.loads((root / "runtime.v1.json").read_text())
    jsonschema.validate(mapped, runtime["properties"]["session"])
    role = _json.loads((root / "role.v1.json").read_text())
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"strategy": "ephemeral", "idle_timeout_seconds": 0,
                             "long_runs": "yes"}, role["properties"]["session"])


def test_role_yaml_helper_model_reaches_the_runtime_shape():
    import json as _json
    from pathlib import Path

    import jsonschema
    import specialist_materialize

    mapped = specialist_materialize._map_session(
        {"strategy": "ephemeral", "idle_timeout_seconds": 0, "helper_model": "haiku"})
    assert mapped == {"strategy": "ephemeral", "idle_timeout": 0, "helper_model": "haiku"}
    root = Path(tools.__file__).parent / "defaults" / "schema"
    runtime = _json.loads((root / "runtime.v1.json").read_text())
    jsonschema.validate(mapped, runtime["properties"]["session"])
    role = _json.loads((root / "role.v1.json").read_text())
    jsonschema.validate({"strategy": "ephemeral", "idle_timeout_seconds": 0,
                         "helper_model": "claude-sonnet-5"}, role["properties"]["session"])
    for schema, base in ((role, {"idle_timeout_seconds": 0}), (runtime, {"idle_timeout": 0})):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({"strategy": "ephemeral", **base, "helper_model": "gpt"},
                                schema["properties"]["session"])


