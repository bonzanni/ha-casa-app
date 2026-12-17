"""A follow-up delegation resumes the specialist's own conversation (#1805).

``delegate_to_agent`` with ``follow_up_to`` naming an earlier task the same
caller gave the same specialist in the same conversation at the same clearance
runs in that task's SDK session. The real handler and the real runner over the
CLI double, the SDK's own session lookup over real files, the real binding and
thread stores.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import claude_agent_sdk
import pytest

import agent as agent_mod
import agent_lane
import delegation_threads
import operator_calls
import plugin_bindings
import tools as tools_mod
from authz_grants import GrantIdentity
from bus import BusMessage, MessageType
from config import DelegateEntry
from session_registry import build_scoped_session_key
from specialist_limits import SpecialistLimiter
from specialist_registry import DelegationComplete
from test_memory_capture import mem  # noqa: F401 — fixture
from test_plugin_continuations import (  # noqa: F401 — fixtures
    BOT, ORIGIN, _binding, _cfg, _continue, _kept, announce, conv, lanes, roles)
from test_scratchpad import _call, pads  # noqa: F401
from test_voice_job_tools import (  # noqa: F401 — fixture
    _Reservation, tool_env, tool_payload, voice_origin)

pytestmark = [pytest.mark.unit]

REFUSAL = {
    "status": "error", "kind": "follow_up_unavailable",
    "message": "That earlier task cannot be continued: it is too old, or it is not "
               "a task you gave this agent in this conversation. Delegate again "
               "without follow_up_to and put everything the agent needs in task "
               "and context."}


@pytest.fixture
def world(conv, monkeypatch):  # noqa: F811 — the fixture
    """Ellen and Tina (residents) may each delegate to Alex and Fido
    (specialists), to each other and to the configurator."""
    roles = conv.roles                                    # noqa: F811
    roles["butler"] = _cfg("butler", "Tina", "resident")
    roles["configurator"] = _cfg("configurator", "Config", "executor")
    for role in ("butler", "configurator"):
        roles[role].cwd = str(Path(roles["finance"].cwd).parent / role)
        Path(roles[role].cwd).mkdir()
    for caller in ("assistant", "butler"):
        roles[caller].delegates = [
            DelegateEntry(agent=d, purpose="p", when="w")
            for d in ("finance", "browser", "butler", "assistant", "configurator")
            if d != caller]
    conv.limiter = SpecialistLimiter(max_global=4)
    monkeypatch.setattr(tools_mod, "_specialist_limiter", conv.limiter, raising=False)

    async def _settled(delegation_id, *a, **k):
        return None
    conv.reg.complete_delegation = _settled
    conv.reg.job_registry = SimpleNamespace(fail_compat=_settled)

    # the prompt each launch was sent
    conv.prompts = []
    double = conv.h.client_cls()

    class _Client(double):
        async def query(self, prompt):
            conv.prompts.append(prompt)
    monkeypatch.setattr(tools_mod, "ClaudeSDKClient", _Client)

    conv.reserved = []
    reserve = agent_lane.Lane.reserve

    def _reserve(lane):
        conv.reserved.append(lane.role)
        return reserve(lane)
    monkeypatch.setattr(agent_lane.Lane, "reserve", _reserve)
    return conv


async def _delegate(world, task="go", *, agent="finance", mode="sync", origin=None,
                    **extra) -> dict:
    """One ``delegate_to_agent`` call in a turn of *origin*; its payload."""
    tok = agent_mod.origin_var.set(dict(origin or ORIGIN))
    try:
        result = await tools_mod.delegate_to_agent.handler(
            {"agent": agent, "task": task, "context": "", "mode": mode, **extra})
    finally:
        agent_mod.origin_var.reset(tok)
    return json.loads(result["content"][0]["text"])


def _entries() -> dict:
    return dict(delegation_threads.THREADS._entries)


def _side_effects(world) -> tuple:
    return (len(world.h.launches), len(world.reg.records), list(world.reserved),
            world.limiter.in_flight, len(world.announced))


# --- the session a delegation runs in ---------------------------------------------------


async def test_a_follow_up_resumes_the_first_runs_session_and_a_new_task_does_not(world):
    first = await _delegate(world, "propose a plan")
    assert first["status"] == "ok"
    (a,) = world.h.launches
    assert a.resume is None and a.session_id

    second = await _delegate(world, "build it", follow_up_to=first["delegation_id"])
    assert second["status"] == "ok" and second["text"] == "answer"
    assert second["delegation_id"] != first["delegation_id"]
    b = world.h.launches[1]
    assert (b.resume, b.session_id, b.cwd) == (a.session_id, None, a.cwd)

    # no follow_up_to, and an empty one, are a new piece of work
    await _delegate(world, "something else")
    await _delegate(world, "another thing", follow_up_to="")
    c, d = world.h.launches[2:]
    assert c.resume is None and d.resume is None
    assert len({a.session_id, c.session_id, d.session_id}) == 3
    assert None not in (c.session_id, d.session_id)


async def test_the_follow_ups_own_id_continues_the_same_session(world):
    first = await _delegate(world, "propose a plan")
    second = await _delegate(world, "build it", follow_up_to=first["delegation_id"])
    third = await _delegate(world, "now test it", follow_up_to=second["delegation_id"])
    again = await _delegate(world, "one more", follow_up_to=first["delegation_id"])
    assert [p["status"] for p in (first, second, third, again)] == ["ok"] * 4
    sid = world.h.launches[0].session_id
    assert [(o.resume, o.session_id) for o in world.h.launches[1:]] == [(sid, None)] * 3
    assert {e.session_id for e in _entries().values()} == {sid}
    assert set(_entries()) == {p["delegation_id"] for p in (first, second, third, again)}


async def test_an_async_delegation_is_followed_up_by_the_id_its_pending_result_carries(world):
    first = await _delegate(world, "propose a plan", mode="async")
    assert first["status"] == "pending"
    await world.announced[0][0]
    second = await _delegate(world, "build it", mode="async",
                             follow_up_to=first["delegation_id"])
    assert second["status"] == "pending"
    await world.announced[1][0]
    a, b = world.h.launches
    assert (b.resume, b.session_id) == (a.session_id, None)


async def test_a_run_that_failed_half_way_can_be_followed_up(world):
    during: list = []

    async def _look():
        during.append([e.session_id for e in _entries().values()])
    world.h.on_receive = _look
    world.h.mode = "raise"
    first = await _delegate(world, "propose a plan")
    world.h.on_receive = None
    # the entry was there while the run was going, not written as it ended
    assert during == [[world.h.launches[0].session_id]]
    assert first["status"] == "error" and first["delegation_id"]
    world.h.mode = "return"
    second = await _delegate(world, "carry on", follow_up_to=first["delegation_id"])
    assert second["status"] == "ok"
    a, b = world.h.launches
    assert (b.resume, b.session_id) == (a.session_id, None)


async def test_a_turn_nested_in_a_follow_up_is_fresh(world):
    first = await _delegate(world, "propose a plan")
    seen: list = []

    async def _nested():
        seen.append(tools_mod._conversation.get())
        world.h.on_receive = None
        await tools_mod._run_delegated_agent(world.roles["browser"], "nested", "")

    world.h.on_receive = _nested
    second = await _delegate(world, "build it", follow_up_to=first["delegation_id"])
    assert second["status"] == "ok"
    a, outer, inner = world.h.launches
    assert outer.resume == a.session_id
    assert seen == [None]
    assert inner.resume is None and inner.session_id not in (None, a.session_id)
    # the nested run is nobody's delegation to follow up
    assert set(_entries()) == {first["delegation_id"], second["delegation_id"]}


# --- which earlier task can be continued --------------------------------------------------

UNKNOWN = "00000000-0000-4000-8000-000000000000"


def _gone(world, launch=0):
    """The transcript of the session launch number *launch* ran in is deleted, as
    retention does."""
    opts = world.h.launches[launch]
    claude_agent_sdk.delete_session(opts.session_id or opts.resume, directory=opts.cwd)


@pytest.mark.parametrize("cause", [
    "unknown id", "a prefix of a real id", "another agent's", "another caller's",
    "another chat's", "another clearance", "the transcript is gone", "a resident target",
    "the configurator", "a stored call"])
async def test_a_task_that_cannot_be_continued_is_refused_before_anything_starts(
        world, cause, caplog):
    first = await _delegate(world, "propose a plan")
    assert first["status"] == "ok"
    real = first["delegation_id"]
    call = {"follow_up_to": real}
    if cause == "unknown id":
        call = {"follow_up_to": UNKNOWN}
    elif cause == "a prefix of a real id":
        call = {"follow_up_to": real[:8]}
    elif cause == "another agent's":
        call["agent"] = "browser"
    elif cause == "another caller's":
        call["origin"] = {**ORIGIN, "role": "butler"}
    elif cause == "another chat's":
        call["origin"] = {**ORIGIN, "chat_id": 43}
    elif cause == "another clearance":
        call["origin"] = {**ORIGIN, "_origin_clearance": "family"}
    elif cause == "the transcript is gone":
        _gone(world)
    elif cause == "a resident target":
        call["agent"] = "butler"
    elif cause == "the configurator":
        call["agent"] = "configurator"
    elif cause == "a stored call":
        # as the tap's own origin has it: depth 1, so the prelaunch would refuse
        # the call for its depth if the follow-up were not refused first
        call["origin"] = {**ORIGIN, "delegation_depth": 1, "stored_call": {
            "run_id": "r", "runtime_name": "x", "canonical": "{}", "label": "go"}}
    before = _side_effects(world)
    with caplog.at_level(logging.INFO, logger="tools"):
        refused = await _delegate(world, "build it", **call)
    assert refused == REFUSAL
    # nothing launched, registered, reserved in a lane or announced; the permit is back
    assert _side_effects(world) == before
    assert world.limiter.in_flight == 0
    assert any("follow_up_to refused" in r.getMessage() for r in caplog.records
               if r.levelno == logging.INFO)
    assert not any(real in r.getMessage() for r in caplog.records)
    # the earlier task stands, unless its transcript is what was missing
    assert (real in _entries()) is (cause != "the transcript is gone")


async def test_a_missing_transcript_forgets_every_entry_of_its_session(world):
    first = await _delegate(world, "propose a plan")
    second = await _delegate(world, "build it", follow_up_to=first["delegation_id"])
    other = await _delegate(world, "unrelated")
    assert second["status"] == "ok"
    delegation_threads.THREADS.raise_cost_mark(world.h.launches[0].session_id, 0.25)
    _gone(world)
    assert await _delegate(world, "test it", follow_up_to=second["delegation_id"]) == REFUSAL
    assert set(_entries()) == {other["delegation_id"]}
    assert delegation_threads.THREADS.cost_mark(world.h.launches[0].session_id) == 0.0
    # and the other id of that session is now unknown as well
    assert await _delegate(world, "test it", follow_up_to=first["delegation_id"]) == REFUSAL
    assert len(world.h.launches) == 3


async def test_a_follow_up_on_voice_is_refused_before_the_voice_turn_is_reserved(tool_env):
    reservation = _Reservation()
    refused = tool_payload(await _voice_call(
        voice_origin(_voice_handoff_reservation=reservation),
        {"agent": "judge", "task": "t", "context": "", "mode": "sync",
         "follow_up_to": UNKNOWN}))
    assert refused == REFUSAL
    assert (reservation.reserved, reservation.released, reservation.committed) == (0, 0, [])
    assert tool_env.job_registry.all() == [] and tool_env.runner.calls == []
    assert tool_env.limiter.in_flight == 0


async def test_a_follow_up_on_voice_speaks_no_progress_line(tool_env, monkeypatch):
    caller = _cfg("assistant", "Ellen", "resident")
    caller.delegates = [DelegateEntry(agent="judge", purpose="p", when="w")]
    monkeypatch.setitem(tools_mod._agent_role_map, "assistant", caller)
    spoken: list = []

    async def _sink(text):
        spoken.append(text)

    refused = tool_payload(await _voice_call(
        {"role": "assistant", "execution_role": "assistant", "channel": "voice",
         "chat_id": "c1", "cid": "t", "user_text": "hi", "_progress_sink": _sink},
        {"agent": "judge", "task": "t", "context": "", "mode": "sync",
         "follow_up_to": UNKNOWN}))
    assert spoken == []
    assert refused == REFUSAL
    assert tool_env.runner.calls == [] and tool_env.limiter.in_flight == 0


async def _voice_call(origin: dict, args: dict) -> dict:
    tok = agent_mod.origin_var.set(origin)
    try:
        return await tools_mod.delegate_to_agent.handler(args)
    finally:
        agent_mod.origin_var.reset(tok)


async def test_a_chat_is_the_one_casa_keys_the_callers_conversation_by(world):
    text = {**ORIGIN, "chat_id": "42"}            # a message: the chat id as text
    button = {**ORIGIN, "chat_id": 42}            # a button answer: as a number
    first = await _delegate(world, "propose a plan", origin=text)
    second = await _delegate(world, "build it", origin=button,
                             follow_up_to=first["delegation_id"])
    assert second["status"] == "ok"
    assert world.h.launches[1].resume == world.h.launches[0].session_id

    # equal as numbers is not the same chat: Casa's key is of the id as written
    one = {**ORIGIN, "chat_id": 1}
    third = await _delegate(world, "propose a plan", origin=one)
    assert third["status"] == "ok"
    assert await _delegate(world, "build it", origin={**one, "chat_id": "1.0"},
                           follow_up_to=third["delegation_id"]) == REFUSAL
    assert await _delegate(world, "build it", origin={**one, "chat_id": 1.0},
                           follow_up_to=third["delegation_id"]) == REFUSAL
    assert len(world.h.launches) == 3


# --- the clearance a follow-up comes at ---------------------------------------------------


async def test_a_completion_notice_replayed_after_a_restart_can_follow_up(world):
    """The turn Casa rebuilds for a replayed notice carries no stamped route or
    clearance; it reads at the channel's clearance, the one the operator's turn had."""
    first = await _delegate(world, "propose a plan", mode="async")
    await world.announced[0][0]
    replayed = {k: v for k, v in ORIGIN.items()
                if k not in ("_origin_route", "_origin_clearance", "_operator_turn")}
    second = await _delegate(world, "build it", origin=replayed,
                             follow_up_to=first["delegation_id"])
    assert second["status"] == "ok"
    assert world.h.launches[1].resume == world.h.launches[0].session_id


async def test_a_plugin_setup_turns_delegation_is_followed_up_from_the_operators_text(world):
    """A setup turn is Casa's own, in the operator's chat, with no stamped
    clearance; the operator's next message there reads at the same one."""
    setup = {"role": "assistant", "channel": "telegram", "chat_id": 42, "user_id": 42,
             "cid": "setup-1", "synthetic": "plugin_setup",
             "plugin_setup_target": "browser", "_tg_bot": BOT}
    first = await _delegate(world, "run the setup tool", origin=setup)
    assert first["status"] == "ok"
    second = await _delegate(world, "and now this", follow_up_to=first["delegation_id"])
    assert second["status"] == "ok"
    assert world.h.launches[1].resume == world.h.launches[0].session_id


async def test_a_turn_at_another_clearance_cannot_follow_up(world):
    first = await _delegate(world, "propose a plan")
    assert [e.clearance for e in _entries().values()] == ["private"]
    for other in ("family", "friends", "public", "nonsense"):
        assert await _delegate(world, "build it",
                               origin={**ORIGIN, "_origin_clearance": other},
                               follow_up_to=first["delegation_id"]) == REFUSAL
    assert len(world.h.launches) == 1


# --- which runs leave an entry ------------------------------------------------------------


async def test_only_a_delegation_to_a_specialist_in_a_chat_leaves_an_entry(world):
    first = await _delegate(world, "propose a plan")
    (opts,) = world.h.launches
    assert _entries() == {first["delegation_id"]: delegation_threads.Entry(
        delegation_id=first["delegation_id"], agent="finance", caller="assistant",
        scope=build_scoped_session_key("telegram", "assistant", 42),
        clearance="private", session_id=opts.session_id)}
    kept = _entries()

    # a plugin continuation and the relay of its answer
    b = _binding(("assistant", "finance", "browser"))
    _kept(world, b)
    await (await _continue(world, b))
    assert [o.cwd for o in world.h.launches[1:]] == [world.roles["browser"].cwd,
                                                     world.roles["finance"].cwd]
    assert _entries() == kept

    # a stored-call run, as its tap starts it, and a delegation made in one
    stored = {**ORIGIN, "stored_call": {"run_id": "r", "runtime_name": "x",
                                        "canonical": "{}", "label": "go"}}
    tok = agent_mod.origin_var.set(dict(stored))
    try:
        await tools_mod._run_delegated_agent(world.roles["finance"], "go", "")
    finally:
        agent_mod.origin_var.reset(tok)
    assert (await _delegate(world, "go", origin=stored))["status"] == "ok"
    assert _entries() == kept

    # a delegation to a resident
    assert (await _delegate(world, "go", agent="butler"))["status"] == "ok"
    assert _entries() == kept
    assert len(world.h.launches) == 6

    # a delegation made on voice that runs within the turn (the double's answer is
    # not in the voice format, so the run ends in an error; it did run)
    spoken = {**ORIGIN, "channel": "voice",
              "voice_deadline": asyncio.get_running_loop().time() + 30}
    await _delegate(world, "go", origin=spoken)
    assert len(world.h.launches) == 7
    assert _entries() == kept


async def test_a_voice_job_carries_no_mark_and_a_chat_delegation_does(tool_env):
    judge = tools_mod._agent_role_map["judge"]
    judge.kind = "specialist"
    agent_lane.reset()
    seen: list = []
    runner = tool_env.runner

    async def _recording(*a, **k):
        seen.append(tools_mod._conversation.get())
        return await runner(*a, **k)
    tools_mod._run_delegated_agent = _recording        # the fixture's patch restores it

    await runner.outputs.put(tools_mod.DelegatedOutput(text="the plan"))
    chat = tool_payload(await _voice_call(
        {"role": "concierge", "channel": "telegram", "chat_id": 42, "cid": "c",
         "user_text": "x"},
        {"agent": "judge", "task": "t", "context": "", "mode": "sync"}))
    assert chat["status"] == "ok"
    (mark,) = seen
    assert getattr(mark, "thread", None) == delegation_threads.ThreadKey(
        delegation_id=chat["delegation_id"], agent="judge", caller="concierge",
        scope=build_scoped_session_key("telegram", "concierge", 42), clearance="private")
    assert (mark.binding_ref, mark.resume) == (None, None)

    job = tool_payload(await tool_env.invoke_delegate())
    assert job["status"] == "pending"
    await asyncio.wait_for(_until(lambda: len(seen) == 2), 5)
    assert seen[1] is None
    await runner.finish()


async def _until(done) -> None:
    while not done():
        await asyncio.sleep(0.005)


# --- what the specialist and the caller are told ------------------------------------------

FOLLOWS_UP = "follows_up: your earlier task in this conversation\n"


async def test_a_follow_up_is_told_it_follows_up_and_a_new_task_is_not(world):
    first = await _delegate(world, "propose a plan")
    await _delegate(world, "build it", follow_up_to=first["delegation_id"])
    fresh, follow_up = world.prompts
    assert FOLLOWS_UP not in fresh
    head, _, rest = follow_up.partition("</delegation_context>")
    assert head.startswith("<delegation_context>\n") and FOLLOWS_UP in head
    assert "Task: build it" in rest and "propose a plan" not in follow_up


async def test_a_continuation_is_not_told_it_follows_up(world):
    first = await _delegate(world, "propose a plan", agent="browser")
    assert first["status"] == "ok"
    b = _binding()
    _kept(world, b, sid=world.h.launches[0].session_id)
    await (await _continue(world, b))
    assert world.h.launches[1].resume == world.h.launches[0].session_id
    assert FOLLOWS_UP not in world.prompts[1]
    # while the same session, followed up, is told
    await _delegate(world, "build it", agent="browser", follow_up_to=first["delegation_id"])
    assert world.h.launches[2].resume == world.h.launches[0].session_id
    assert FOLLOWS_UP in world.prompts[2]


FULL_ID = "0b6f7c1e-5a0d-4c58-9d0e-3f1c2a9b7e44"


@pytest.mark.parametrize("fields", [
    {"status": "ok", "text": "the plan"},
    {"status": "ok", "text": "", "result_available": False},
    {"status": "error", "kind": "restart_orphan"},
    {"status": "error", "kind": "timeout", "message": "took too long"},
], ids=["ok", "no-answer", "orphan", "error"])
def test_the_completion_notice_carries_the_full_id(fields):
    complete = DelegationComplete(delegation_id=FULL_ID, agent="finance",
                                  origin={"user_text": "plan it", "chat_id": "1"}, **fields)
    msg = BusMessage(type=MessageType.NOTIFICATION, source="finance", target="assistant",
                     content=complete, channel="telegram", context={"chat_id": "1"})
    body = str(agent_mod.Agent._synthesize_delegation_turn(Mock(), msg).content)
    assert body.startswith(
        f"[System notification: your delegation to finance (id {FULL_ID}) ")


def test_the_tool_offers_follow_up_to_as_an_optional_argument():
    schema = tools_mod.delegate_to_agent.input_schema
    assert schema["required"] == ["agent", "task", "context", "mode"]
    assert schema["properties"].get("follow_up_to") == {"type": "string", "description": (
        "The delegation_id of an earlier task you gave this same agent, when this task "
        "follows up on it: it asked something and you now have the answer, or it proposed "
        "something and the person agreed. The agent then still has its earlier work in "
        "front of it, so send only what is new. Leave it out for a new piece of work.")}


# --- cost: a resumed session reports its running total ------------------------------------


@pytest.fixture
def recorded(world, monkeypatch):
    costs: list = []
    monkeypatch.setattr(tools_mod, "_specialist_telemetry", SimpleNamespace(
        record_cost=lambda role, cost_usd, usage: costs.append(cost_usd),
        record_launch=lambda role: None, record_denial=lambda role, kind: None),
        raising=False)
    return costs


def _mints_a_binding(world, role="browser"):
    """The run in flight asks who it serves: a binding now names its session."""
    minted: list = []

    async def _ask():
        world.h.on_receive = None
        ident = GrantIdentity(operator_id=100, chat_id=42, enforcement_role=role,
                              artifact_id="1" * 64, bot_id=BOT)
        call = operator_calls.OperatorCalls().open(
            client_id="c", tool_use_id="t", tool_name="x", role=role, plugin="browser",
            identity=ident, origin=agent_mod.origin_var.get())
        minted.append(operator_calls.binding_for(call))
    world.h.on_receive = _ask
    return minted


async def test_each_run_of_a_followed_up_session_is_counted_once(world, recorded):
    world.h.costs = [0.10, 0.25, 0.7]
    first = await _delegate(world, "propose a plan")
    await _delegate(world, "build it", follow_up_to=first["delegation_id"])
    assert recorded == pytest.approx([0.10, 0.15])
    # a session neither store knows counts its whole value
    tok = agent_mod.origin_var.set(dict(ORIGIN))
    try:
        await tools_mod._run_delegated_agent(world.roles["finance"], "go", "")
    finally:
        agent_mod.origin_var.reset(tok)
    assert recorded[-1] == 0.7


async def test_a_binding_minted_during_a_follow_up_does_not_restart_the_count(
        world, recorded):
    world.h.costs = [0.10, 0.25, 0.40, 0.55]
    first = await _delegate(world, "propose a plan", agent="browser")
    minted = _mints_a_binding(world)
    second = await _delegate(world, "build it", agent="browser",
                             follow_up_to=first["delegation_id"])
    sid = world.h.launches[0].session_id
    (binding,) = minted
    assert binding.session_id == sid
    # the binding's own continuation of that session
    await (await _continue(world, binding))
    assert world.h.launches[2].resume == sid
    assert recorded == pytest.approx([0.10, 0.15, 0.15]) and sum(recorded) == pytest.approx(0.40)
    # and a later follow-up
    await _delegate(world, "test it", agent="browser", follow_up_to=second["delegation_id"])
    assert recorded[-1] == pytest.approx(0.15) and sum(recorded) == pytest.approx(0.55)


async def test_two_bindings_of_one_session_count_each_run_once_when_one_is_dropped(
        world, recorded):
    first = await _delegate(world, "propose a plan", agent="browser")
    sid = world.h.launches[0].session_id
    b1, b2 = _binding(turn_key="d-1"), _binding(turn_key="d-2")
    for b in (b1, b2):
        plugin_bindings.BINDINGS.adopt(b.ref, sid)
    delegation_threads.THREADS.forget_session(sid)    # only the bindings know it now
    world.h.costs = [2.0, 3.5, 4.0]
    await (await _continue(world, b1))
    await (await _continue(world, b2))
    assert recorded[1:] == pytest.approx([2.0, 1.5])
    del plugin_bindings.BINDINGS._items[b1.ref]       # the first binding is dropped
    await (await _continue(world, b2))
    assert recorded[1:] == pytest.approx([2.0, 1.5, 0.5])
    assert [o.resume for o in world.h.launches[1:]] == [sid] * 3
    assert first["status"] == "ok"


# --- the pad ------------------------------------------------------------------------------


async def test_a_follow_up_to_a_session_no_binding_holds_opens_a_pad_with_the_new_brief(
        world, pads):  # noqa: F811
    seen: list = []

    async def _during():
        opts = world.h.launches[-1]
        await _call(opts, op="append", text="a note of this run")
        seen.append(list(pads.lines(world.h.launches[0].session_id) or []))
    world.h.on_receive = _during
    first = await _delegate(world, "propose a plan")
    sid = world.h.launches[0].session_id
    assert pads.keys() == []                 # the first run's pad went with its run
    await _delegate(world, "build it", follow_up_to=first["delegation_id"])
    assert world.h.launches[1].resume == sid
    assert seen[1][:3] == ["## brief", "Task:", "build it"]
    assert "propose a plan" not in seen[1]
    assert pads.keys() == []


async def test_a_follow_up_to_a_session_a_binding_holds_leaves_its_pad_as_it_is(
        world, pads):  # noqa: F811
    minted = _mints_a_binding(world)
    first = await _delegate(world, "propose a plan", agent="browser")
    sid = world.h.launches[0].session_id
    assert minted[0].session_id == sid
    left = list(pads.lines(sid))
    assert left[:3] == ["## brief", "Task:", "propose a plan"]
    seen: list = []

    async def _during():
        seen.append(list(pads.lines(sid) or []))
    world.h.on_receive = _during
    await _delegate(world, "build it", agent="browser", follow_up_to=first["delegation_id"])
    assert world.h.launches[1].resume == sid
    assert seen == [left] and list(pads.lines(sid)) == left
    # the new brief reached the specialist in its prompt
    assert "Task: build it" in world.prompts[1]
