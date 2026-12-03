"""Calls made in a main session by a helper, and calls made in a turn he did not start.

A main's helpers (sub-agents of its role) call tools while any turn of the main
runs, or none. Every hook a main carries judges a helper's call by the helper's
own record, never by the marks of the turn that happens to be running: an
approval a helper needs is asked of the operator in the agent's own chat, and
his tap reaches that agent. Casa's records of a plugin call end with the call,
with the helper that made it, with the main's turn or with the session. What a
helper showed him is noted for the agent's next turn.

Every session that is not a main keeps its hooks unwrapped and its two expiry
clocks. The main-session tests drive real agents over real Telegram endpoints,
a real bus, the real challenge coordinator and the real admission route, with
each session's message stream fed by hand (``tests/sdk_stream``). Hook inputs
are in the shape the pinned CLI sends them; every id is made up.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import make_mocked_request

import agent as agent_mod
import agent_inbox
import approval_card
import authz_grants
import chat_notes
import operator_calls
import output_boundary as ob
import result_broker as rb
import role_tree
import run_admission
import tools as tools_mod
import verdict_broker
from authz_grants import GrantIdentity, resolve_grant_identity
from bus import BusMessage, MessageType
from channels.tg_address import TgAddress
from log_cid import cid_var
from memory_tools import correct_memory
from output_boundary import TurnScope
from own_voice_fixtures import open_own_chats
from plugin_fixtures import entry, mk_artifact, mk_registry
from plugin_registry import reload_snapshot
from sdk_stream import (
    PEER, echo, init, notified, result, started, text, tool_result, tool_use, updated, user,
)
from test_authz_grants import _tap
from test_main_session_options import (
    _HELPER, _built, _reading_finance_main, _reason, _send_to, _tree_hook, _typed, _Wake,
)
from test_main_session_options import _household as _options_household
from test_main_turns import (  # noqa: F401 — fixtures
    ALEX_BOT, ALEX_KEY, OPERATOR, Side, his, his_turn, home, household, said,
    turn_done_lines, until,
)
from test_operator_link_delivery import LINK, SLOT, URL, _map
from two_endpoints import FINANCE_BOT
from test_operator_link_delivery import _identity as _link_identity
from test_operator_link_delivery import _Recorder
from operator_delivery_support import _Clock, _Manager

W1 = "a3f09c2d18e47b560"
W2 = "a7b21e0c9d4f38a16"

PAY = "mcp__plugin_probe_api__pay"          # protected: needs his approval
BROWSE = "mcp__plugin_probe_api__browse"    # asks Casa during the call
FETCH = "mcp__plugin_probe_api__fetch"      # returns a capability
PROBE = {"casa": {
    "protectedTools": [{"name": "pay", "summary": "Pays a bill."}],
    "resultContract": {"version": 1, "tools": {
        "pay": {"result": "safe"},
        "browse": {"result": "safe", "callsCasa": True},
        "fetch": {"result": "capability", "provides": ["link"]},
    }}}}
RUN = {"spec_digest": "sha256:aa", "mode": "account", "task_kind": "download invoice",
       "task_text": "t", "sites": [{"site_id": "runpod", "access": "account", "name": "RunPod"}]}


# --- a household whose agents load a plugin ---------------------------------------------------

def _plant(home) -> str:
    """Install the probe plugin for both agents, before either builds a session."""
    store = home.tmp_path / "store"
    plugin = entry("probe", ["specialist:finance", "resident:assistant"])
    mk_artifact(store, "probe", plugin["artifact_id"], mcp_servers={"api": {}},
                extra_manifest=PROBE)
    listing = home.tmp_path / "with-probe"
    listing.mkdir()
    reload_snapshot(registry_path=mk_registry(listing, [plugin]), store_root=store)
    return plugin["artifact_id"]


@pytest.fixture
async def main(home, monkeypatch):
    """The household with the probe plugin and fresh stores: Casa's records of
    plugin calls (the reference store on a clock the test moves), the grants,
    the challenge coordinator and its broker, the run admissions. A card is
    Casa's own (the model that writes cards is not reached)."""
    clock = _Clock()
    monkeypatch.setattr(rb, "STORE", rb.ReferenceStore(now=clock))
    monkeypatch.setattr(operator_calls, "CALLS", operator_calls.OperatorCalls(now=clock))
    monkeypatch.setattr(authz_grants, "GRANTS", authz_grants.GrantStore())
    monkeypatch.setattr(authz_grants, "CHALLENGES", authz_grants.ChallengeCoordinator())
    monkeypatch.setattr(verdict_broker, "BROKER", verdict_broker.VerdictBroker())
    monkeypatch.setattr(run_admission, "CONFIRMATIONS", run_admission.Confirmations(
        str(home.tmp_path / "admissions.json")))

    async def _no_model(system, user):
        raise RuntimeError("no model here")
    monkeypatch.setattr(approval_card, "_ask", _no_model)
    artifact = _plant(home)
    return SimpleNamespace(home=home, alex=home.alex, ellen=home.ellen, clock=clock,
                           artifact=artifact)


def _call(tool: str, *, by: str | None = None, tool_input: dict | None = None,
          event: str = "PreToolUse", tid: str = "toolu_01Ab") -> dict:
    """A hook input: the session's own call, or (*by*) one of its helpers'."""
    data = {"session_id": "5d1c8a0e-3b7f-4c26-9e41-7a2f0c9d6b13",
            "prompt_id": "c2a4e6f8-1b3d-4f5a-8c7e-9d0b1a2c3e4f",
            "permission_mode": "acceptEdits", "hook_event_name": event,
            "tool_name": tool, "tool_input": dict(tool_input or {}), "tool_use_id": tid}
    if by is not None:
        data.update(agent_id=by, agent_type="finance-worker")
    return data


def _callbacks(side: Side, event: str, *, matcher: str | None = "any") -> list:
    return [hook for m in (side.entry().options.hooks or {}).get(event, [])
            if matcher == "any" or m.matcher == matcher for hook in m.hooks]


def _admission(side: Side):
    [hook] = [h for h in _callbacks(side, "PreToolUse")
              if getattr(h, "_casa_result_broker", None) == "admission"]
    return hook


def _client(side: Side) -> str:
    return side.entry().options.env[rb.ENV_CLIENT]


async def _as_the_session(side: Side, hook, data: dict) -> dict:
    """Run *hook* the way the SDK runs a hook of *side*'s main: in a task of its
    own, in the context the session's connect captured (its record holder, its
    correlation id holder, its tree)."""
    entry = side.entry()
    ctx = contextvars.copy_context()
    ctx.run(agent_mod.origin_var.set, entry.origin_holder)
    ctx.run(cid_var.set, entry.cid_box)
    ctx.run(role_tree.tree_var.set, entry._tree)
    return await asyncio.get_running_loop().create_task(
        hook(data, data.get("tool_use_id"), {"signal": None}), context=ctx)


def _keyboards(bot) -> list[dict]:
    """Every message the bot sent that carries a keyboard."""
    return ([kw for kw in bot.sent if kw.get("reply_markup") is not None]
            + [kw for _name, kw in bot.rich if kw.get("reply_markup") is not None])


async def _helper_running(home, side: Side, worker: str = W1) -> dict:
    """A turn of his started a helper and ended: the helper's own record."""
    await his_turn(home, side, "look it up", tool_use("Agent"), started(worker),
                   tool_result(), says="On it.")
    return side.tree().worker_origin(worker)


@contextlib.contextmanager
def _holding(side: Side, record: dict):
    """The session's record holder holds *record*, as it does while that turn runs."""
    holder = side.entry().origin_holder
    saved = dict(holder)
    holder.clear()
    holder.update(record)
    try:
        yield
    finally:
        holder.clear()
        holder.update(saved)


def _erase_turn(side: Side, artifact: str) -> dict:
    """The record of Casa's erase turn for another plugin's artifact."""
    msg = BusMessage(
        type=MessageType.CHANNEL_IN, source="telegram", target="finance",
        content="erase", channel="telegram",
        context={"chat_id": str(OPERATOR), "user_id": OPERATOR, "cid": "c-erase",
                 "_tg_bot": ALEX_BOT, "_origin_route": "telegram",
                 "_origin_clearance": "private", "synthetic": "plugin_erase",
                 "plugin_erase_target": "finance", "plugin_erase_artifact": artifact,
                 "plugin_erase_episode": "run-erase-1"})
    return side.agent._origin_for(msg, TurnScope.mint(msg, side.agent.config), cid="c-erase")


# --- the one rule: a helper's call runs under the helper's record -----------------------------

async def test_a_card_raised_by_a_worker_is_addressed_to_the_operator_in_the_mains_chat(main):
    alex, home = main.alex, main.home
    helper = await _helper_running(home, alex)
    admission = _admission(alex)

    # a turn of his runs; its reply is not out yet
    await home.bus.send(his("and the rent?", alex))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("Before."))
    await alex.sdk.read()
    mine = alex.entry().origin_holder["turn_scope"]
    assert mine.reply_chat == (ALEX_BOT, OPERATOR) and not mine.reply_out.is_set()

    out = await _as_the_session(alex, admission, _call(
        PAY, by=W1, tool_input={"bill": "rent"}, tid="toolu_pay1"))

    # posted at once (it did not wait for his reply), to him, in Alex's chat
    assert _reason(out) == authz_grants._DENY_POSTED
    [card] = _keyboards(alex.bot)
    assert int(card["chat_id"]) == OPERATOR
    assert _keyboards(home.ellen.bot) == []
    [challenge] = authz_grants.CHALLENGES._entries.values()
    assert (challenge.key.operator_id, challenge.key.bot_id, challenge.key.chat_id,
            challenge.key.enforcement_role) == (OPERATOR, ALEX_BOT, OPERATOR, "finance")
    # filed on the helper's own scope, not on his turn's
    assert helper["turn_scope"].approvals["toolu_pay1"][0] == "pending"
    assert "toolu_pay1" not in mine.approvals
    alex.sdk.feed(text("After."), result())
    await alex.finished()
    assert said(alex.bot)[-1] == "Before.\n\nAfter."      # his reply is whole

    # the same call while the session runs Casa's erase turn of another plugin:
    # judged by the helper's record, not by the erase marks
    erasing = _erase_turn(alex, "e" * 64)
    with _holding(alex, erasing):
        out = await _as_the_session(alex, admission, _call(
            PAY, by=W1, tool_input={"bill": "gas"}, tid="toolu_pay2"))
        assert _reason(out) == authz_grants._DENY_POSTED
        assert len(_keyboards(alex.bot)) == 2
        assert helper["turn_scope"].approvals["toolu_pay2"][0] == "pending"
        assert "toolu_pay2" not in erasing["turn_scope"].approvals
        # the session's own call in that turn is still the erase turn's
        out = await _as_the_session(alex, admission, _call(
            PAY, tool_input={"bill": "water"}, tid="toolu_pay3"))
        assert _reason(out) == rb._DENY_ERASE_BINDING
    assert len(_keyboards(alex.bot)) == 2


async def test_the_tap_reaches_the_main(main):
    alex, home = main.alex, main.home
    await _helper_running(home, alex)
    admission = _admission(alex)

    # his turn has ended; the helper calls a tool that needs his approval
    out = await _as_the_session(alex, admission, _call(
        PAY, by=W1, tool_input={"bill": "rent"}, tid="toolu_pay"))
    assert _reason(out) == authz_grants._DENY_POSTED
    [challenge] = authz_grants.CHALLENGES._entries.values()

    _tap(verdict_broker.BROKER, challenge, 0, actor=OPERATOR)
    await until(lambda: any(m.context.get("button_answer") == challenge.rid
                            for m in alex.turns))

    # the bus took the continuation (no ``no_target``): a turn of Alex's main
    tap = alex.turns[-1]
    assert (tap.target, tap.context["synthetic"], tap.context["_tg_bot"]) == (
        "finance", "button", ALEX_BOT)
    assert tap.context["_operator_turn"] is True
    assert "[authorization approved]" in str(tap.content)
    u = await alex.sdk.wrote()
    assert len(alex.sdk.clients) == 1                # in the same session
    alex.sdk.feed(init(), echo(u))
    await alex.sdk.read()
    # in that turn the main makes the call itself, and his approval lets it run
    again = await _as_the_session(alex, admission, _call(
        PAY, tool_input={"bill": "rent"}, tid="toolu_pay_again"))
    assert again == {}
    alex.sdk.feed(text("Paid."), result())
    await alex.finished()
    assert said(alex.bot)[-1] == "Paid."


async def test_a_file_a_worker_read_is_not_counted_as_read_by_his_turn(main, tmp_path):
    alex, home = main.alex, main.home
    inbox = agent_inbox.open_inbox("finance", str(tmp_path / "inbox"))
    agent_inbox._inboxes["finance"] = inbox
    path = f"{inbox.ready_dir}/1758500000000-a1b2.pdf"
    with open(path, "wb") as f:
        f.write(b"%PDF-1.4\n")
    helper = await _helper_running(home, alex)
    [read_evidence] = _callbacks(alex, "PostToolUse", matcher="Read")

    await home.bus.send(his("what is the invoice total?", alex))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u))
    await alex.sdk.read()
    mine = alex.entry().origin_holder["turn_scope"]
    mine.arm(ob.ReadBeforeDescribe(files=((path, "invoice.pdf"),)))
    # the helper reads the file while his turn runs
    data = {**_call("Read", by=W1, tool_input={"file_path": path}, event="PostToolUse"),
            "tool_response": {"type": "text", "file": {"filePath": path}}}
    assert await _as_the_session(alex, read_evidence, data) == {}
    alex.sdk.feed(text("It is 412 euros."), result())
    await alex.finished()

    # his turn never opened it: his reply keeps its disclosure
    assert "hasn't opened “invoice.pdf”" in said(alex.bot)[-1]
    assert path in helper["turn_scope"].evidence.read_ok


# --- Casa's records of plugin calls --------------------------------------------------------------

@pytest.mark.parametrize("role", ["finance", "assistant"])
async def test_a_stopped_workers_records_are_closed(main, role):
    """In a specialist's main and in the resident's."""
    home = main.home
    alex = main.alex if role == "finance" else main.ellen
    await _helper_running(home, alex)
    client = _client(alex)
    admission = _admission(alex)

    for tool, tid in ((BROWSE, "toolu_w1_browse"), (FETCH, "toolu_w1_fetch")):
        assert await _as_the_session(alex, admission, _call(tool, by=W1, tid=tid)) == {}
    found, _ = operator_calls.CALLS.find(client, "toolu_w1_browse")
    assert (found.agent_id, found.capped) == (W1, False)
    assert rb.STORE._inflight[(client, "toolu_w1_fetch")].capped is False

    # the helper is stopped while its calls are open
    alex.sdk.feed(updated(W1, "killed"))
    await alex.sdk.read()
    assert operator_calls.CALLS.find(client, "toolu_w1_browse") == (None, "no_call_in_flight")
    assert rb.STORE._inflight == {}

    # the next helper's call to the same plugin is found by its own id, and
    # it is the only one there is
    alex.sdk.feed(started(W2))
    await alex.sdk.read()
    assert await _as_the_session(alex, admission, _call(BROWSE, by=W2, tid="toolu_w2")) == {}
    found, _ = operator_calls.CALLS.find(client, "toolu_w2")
    assert found.agent_id == W2
    assert operator_calls.CALLS.find(client) == (found, None)
    # a request for the stopped helper's call is answered from nothing
    assert operator_calls.CALLS.find(client, "toolu_w1_browse") == (None, "no_call_in_flight")


async def test_the_mains_own_records_close_with_its_turn(main):
    alex, home = main.alex, main.home
    await _helper_running(home, alex)
    client = _client(alex)
    admission = _admission(alex)
    assert await _as_the_session(alex, admission, _call(BROWSE, by=W1, tid="toolu_w1")) == {}

    await home.bus.send(his("and the rent?", alex))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u))
    await alex.sdk.read()
    # the main's own call, in his turn: open past both clocks while the turn runs
    assert await _as_the_session(alex, admission, _call(BROWSE, tid="toolu_main")) == {}
    assert await _as_the_session(alex, admission, _call(FETCH, tid="toolu_main_fetch")) == {}
    main.clock.t += operator_calls.OPERATOR_CALL_CAP_S + 1
    assert operator_calls.CALLS.find(client, "toolu_main")[0] is not None
    rb.STORE.sweep()
    assert (client, "toolu_main_fetch") in rb.STORE._inflight
    alex.sdk.feed(text("Done."), result())
    await alex.finished()

    # its turn's result closes the main's own records, not the helper's
    assert operator_calls.CALLS.find(client, "toolu_main") == (None, "no_call_in_flight")
    assert (client, "toolu_main_fetch") not in rb.STORE._inflight
    assert operator_calls.CALLS.find(client, "toolu_w1")[0].agent_id == W1

    # a turn the SDK starts ends the same way
    alex.sdk.feed(init(), user(origin=PEER))
    await alex.sdk.read()
    assert await _as_the_session(alex, admission, _call(BROWSE, tid="toolu_peer")) == {}
    alex.sdk.feed(text("for the colleague"), result(origin=PEER))
    await alex.sdk.read()
    assert operator_calls.CALLS.find(client, "toolu_peer") == (None, "no_call_in_flight")

    # the session's close closes everything of its client
    await alex.agent._pool.close_key(ALEX_KEY)
    assert operator_calls.CALLS.find(client, "toolu_w1") == (None, "no_call_in_flight")
    assert rb.STORE._inflight == {}


async def test_an_empty_helper_id_is_recorded_as_the_sessions_own_call(main):
    alex, home = main.alex, main.home
    await his_turn(home, alex, "hello", says="hi")
    client = _client(alex)
    admission = _admission(alex)
    for tool, tid in ((BROWSE, "toolu_blank"), (FETCH, "toolu_blank_fetch")):
        data = {**_call(tool, tid=tid), "agent_id": ""}
        assert await _as_the_session(alex, admission, data) == {}
    assert operator_calls.CALLS.find(client, "toolu_blank")[0].agent_id is None
    assert rb.STORE._inflight[(client, "toolu_blank_fetch")].agent_id is None

    # so the result of the main's next turn closes them
    alex.sdk.feed(init(), user(origin=PEER), result(origin=PEER))
    await alex.sdk.read()
    assert operator_calls.CALLS.find(client, "toolu_blank") == (None, "no_call_in_flight")
    assert rb.STORE._inflight == {}


async def test_a_failed_close_of_call_records_still_logs_the_turns_cost(main, monkeypatch,
                                                                         caplog):
    alex, home = main.alex, main.home
    await his_turn(home, alex, "hello", says="hi", total=0.01)
    touched = home.registry.get(ALEX_KEY)["last_active"]

    def broken(client_id, agent_id):
        raise RuntimeError("store unavailable")
    monkeypatch.setattr(agent_mod, "_close_plugin_calls", broken)

    with caplog.at_level(logging.INFO):
        alex.sdk.feed(init(), user(origin=PEER), text("for the colleague"),
                      result(origin=PEER, total=0.04))
        await alex.sdk.read()

    [line] = turn_done_lines(caplog)
    assert line.startswith("turn_done turns=1 cost_usd=0.0300 ")
    assert home.registry.get(ALEX_KEY)["last_active"] > touched
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warned == ["main session: plugin call records not closed"]
    # the reader goes on: his next message is answered in the same session
    await his_turn(home, alex, "still there?", says="yes")
    assert len(alex.sdk.clients) == 1


async def test_a_delegated_run_started_from_a_main_keeps_the_two_clocks(main):
    """A run started from a call of the main (its task inherits the main's
    tree) is built with its own hooks, none of them a main's: its records are
    capped, and a helper id in its hook input changes nothing of its record."""
    alex, home = main.alex, main.home
    await _helper_running(home, alex)
    ellen = home.ellen
    asked = his("ask Alex about the rent", ellen)
    origin = {**ellen.agent._origin_for(asked, TurnScope.mint(asked, ellen.agent.config),
                                        cid=asked.context["cid"]),
              "execution_role": "finance", "_delegation_id": "d-1", "delegation_depth": 1}

    async def the_run():
        assert role_tree.tree_var.get() is alex.entry()._tree
        options = tools_mod._build_specialist_options(alex.agent.config)
        hooks = [h for ms in options.hooks.values() for m in ms for h in m.hooks]
        assert not any(role_tree.is_as_caller(h) for h in hooks)
        [admission] = [h for h in hooks
                       if getattr(h, "_casa_result_broker", None) == "admission"]
        agent_mod.origin_var.set(origin)
        out = await admission(_call(FETCH, by=W1, tid="toolu_run"), "toolu_run", {})
        return out, options.env[rb.ENV_CLIENT]

    ctx = contextvars.copy_context()
    ctx.run(role_tree.tree_var.set, alex.entry()._tree)
    out, run_client = await asyncio.get_running_loop().create_task(the_run(), context=ctx)
    assert out == {}
    assert rb.STORE._inflight[(run_client, "toolu_run")].capped is True

    # the main's own helper's call, at the same moment
    assert await _as_the_session(alex, _admission(alex), _call(
        FETCH, by=W1, tid="toolu_main_w1")) == {}
    main.clock.t += rb.INFLIGHT_CAP_S + 1
    rb.STORE.sweep()
    assert (run_client, "toolu_run") not in rb.STORE._inflight      # its clock ran out
    assert (_client(alex), "toolu_main_w1") in rb.STORE._inflight    # a main's has none


async def test_a_delegated_run_started_from_a_note_turn_is_not_taken_for_a_main(main):
    """A run started from a turn of Casa's carries that turn's note marks, a
    delegation id and its own executing role: it takes today's delegated path,
    which gives no turn of Casa's a grant identity."""
    ellen = main.ellen
    await his_turn(main.home, ellen, "hello", says="hi")
    note = ellen.agent._between_turns(ellen.identity)
    run = {**note, "execution_role": "finance", "_delegation_id": "d-1",
           "delegation_depth": 1}
    with _as_origin(note):
        identity, why = resolve_grant_identity("assistant", artifact_id="x")
    assert why is None and identity.target_role == "assistant"
    with _as_origin(run):
        assert resolve_grant_identity("finance", artifact_id="x") == (
            None, "unsupported_origin")


# --- the grant identity of a record of Casa's ---------------------------------------------------

@contextlib.contextmanager
def _as_origin(record: dict):
    token = agent_mod.origin_var.set(record)
    try:
        yield
    finally:
        agent_mod.origin_var.reset(token)


async def test_a_record_of_casas_is_given_the_operator_on_its_bot_and_chat(main):
    alex = main.alex
    await his_turn(main.home, alex, "hello", says="hi")
    for record in (alex.agent._between_turns(alex.identity),
                   alex.agent._worker_origin(alex.identity, W1)):
        with _as_origin(record):
            identity, why = resolve_grant_identity("finance", artifact_id="art-1")
        assert why is None
        assert identity == GrantIdentity(
            operator_id=OPERATOR, bot_id=ALEX_BOT, chat_id=OPERATOR,
            enforcement_role="finance", artifact_id="art-1")
        assert type(identity.operator_id) is int and type(identity.chat_id) is int
        assert identity.target_role == "finance" and identity.delegation_id == ""
        assert identity.delivery == TgAddress(ALEX_BOT, OPERATOR)
    # the same record has no identity for another role
    with _as_origin(alex.agent._between_turns(alex.identity)):
        assert resolve_grant_identity("assistant")[0] is None


_FLIPS = {
    "not a line of Casa's": ({"synthetic": None}, "unsupported_origin"),
    "another mark": ({"synthetic": "button"}, "unsupported_origin"),
    "from a person": ({"source": "telegram"}, "unsupported_origin"),
    "another executing role": ({"execution_role": "assistant"}, "unsupported_origin"),
    "a delegation": ({"_delegation_id": "d-1"}, "unsupported_origin"),
    "another chat": ({"chat_id": "77"}, "channel_unavailable"),
}


@pytest.mark.parametrize("flip", sorted(_FLIPS))
async def test_a_record_that_only_looks_like_casas_gets_no_card(main, flip):
    alex = main.alex
    await his_turn(main.home, alex, "hello", says="hi")
    change, reason = _FLIPS[flip]
    record = {**alex.agent._worker_origin(alex.identity, W1), **change}
    with _as_origin(record):
        assert resolve_grant_identity("finance", artifact_id="art-1") == (None, reason)
    with _as_origin(record):
        out = await _admission(alex)(_call(PAY, tool_input={"bill": "rent"}), "t", {})
    assert _reason(out) is not None and _keyboards(alex.bot) == []


async def test_a_record_of_casas_with_no_operator_configured_gets_no_card(main, monkeypatch):
    alex = main.alex
    await his_turn(main.home, alex, "hello", says="hi")
    record = alex.agent._worker_origin(alex.identity, W1)
    monkeypatch.setattr(alex.ep, "chat_id", "")
    monkeypatch.setattr(main.ellen.ep, "chat_id", "")
    with _as_origin(record):
        assert resolve_grant_identity("finance") == (None, "channel_unavailable")


# --- what is his, in a turn he did not start ------------------------------------------------------

async def test_what_is_reserved_for_his_message_is_refused_in_a_colleagues_turn(main):
    alex, ellen, home = main.alex, main.ellen, main.home
    await his_turn(home, alex, "hello", says="hi")
    await his_turn(home, ellen, "hello", says="hi")
    for side in (alex, ellen):
        side.sdk.feed(init(), user(origin=PEER))
        await side.sdk.read()

    def refused(out) -> str:
        return out["content"][0]["text"]

    calls = {
        "ask_user": (alex, lambda: tools_mod.ask_user.handler(
            {"question": "Pay it?", "options": ["Yes", "No"]}), "unsupported_origin"),
        "stop_work": (alex, lambda: tools_mod.stop_work.handler({}),
                      tools_mod.STOP_WORK_ONLY_OPERATOR),
        "correct_memory": (alex, lambda: correct_memory.handler({}), "no_message_of_his"),
        "wipe_memory": (alex, lambda: tools_mod.wipe_memory.handler({}),
                        "unsupported_origin"),
        "set_contact_marks": (alex, lambda: tools_mod.set_contact_marks.handler(
            {"contact": "Anna", "priority": True}), tools_mod._CONTACTS_NOT_DIRECT),
        "connect_login": (alex, lambda: tools_mod.connect_login.handler(
            {"service": "x"}), tools_mod._LOGINS_NOT_DIRECT),
        "phone_settings": (alex, lambda: tools_mod.phone_settings.handler(
            {"action": "set_voice", "language": "en", "voice": "v"}),
            tools_mod._PHONE_NOT_DIRECT),
        "guest_access in a specialist's chat": (alex, lambda: tools_mod.guest_access.handler(
            {"action": "allow"}), "not_in_group"),
        "guest_access in the resident's chat": (ellen, lambda: tools_mod.guest_access.handler(
            {"action": "list"}), "not_operator"),
    }
    for name, (side, call, why) in calls.items():
        assert why in refused(await side.in_session(call)), name
    for side in (alex, ellen):
        side.sdk.feed(text("for the colleague"), result(origin=PEER))
        await side.sdk.read()
    assert said(alex.bot) == ["hi"] and said(ellen.bot) == ["hi"]


# --- what a helper showed him ---------------------------------------------------------------------

async def _run_admission(client: str, tid: str, key: str) -> dict:
    handler = operator_calls.build_run_admission_handler()
    request = make_mocked_request("POST", "/internal/broker/run-admission")

    async def _json():
        return {"client": client, "tool_use_id": tid, "request_key": key, "runs": [RUN]}
    request.json = _json
    answer = json.loads((await handler(request)).body)
    for _ in range(50):
        if not run_admission._CARD_TASKS:
            break
        await asyncio.sleep(0)
    return answer


async def test_a_workers_card_and_status_card_are_on_the_list_of_what_he_saw(main):
    alex, home = main.alex, main.home
    await _helper_running(home, alex)
    client = _client(alex)
    admission = _admission(alex)

    out = await _as_the_session(alex, admission, _call(
        PAY, by=W1, tool_input={"bill": "rent"}, tid="toolu_pay"))
    assert _reason(out) == authz_grants._DENY_POSTED
    # the main's own card, between turns: not a helper's
    out = await _as_the_session(alex, admission, _call(
        PAY, tool_input={"bill": "gas"}, tid="toolu_pay_own"))
    assert _reason(out) == authz_grants._DENY_POSTED
    # the helper asks the plugin to browse; the plugin asks Casa to admit its run
    assert await _as_the_session(alex, admission, _call(BROWSE, by=W1, tid="toolu_b1")) == {}
    assert (await _run_admission(client, "toolu_b1", "k1"))["status"] == "admitted"
    # the main's own call, between turns: its status card is not a helper's
    assert await _as_the_session(alex, admission, _call(BROWSE, tid="toolu_b2")) == {}
    assert (await _run_admission(client, "toolu_b2", "k2"))["status"] == "admitted"
    assert len(_keyboards(alex.bot)) == 2          # a status card carries no keyboard

    await his_turn(home, alex, "anything new?", says="Yes.")
    prompt = alex.sdk.prompt()
    assert "\n".join([
        agent_mod.CHAT_NOTES_FRAME,
        "(Casa) Your helper showed him an approval card: “pay”.",
        "(Casa) Your helper showed him a status card: “download invoice”.",
    ]) in prompt
    assert prompt.count("Your helper showed him") == 2


async def test_a_workers_delivered_link_is_on_the_list_of_what_he_saw(monkeypatch):
    open_own_chats(monkeypatch, "finance")
    recorder = _Recorder()
    monkeypatch.setattr(tools_mod, "_channel_manager", _Manager(recorder), raising=False)
    chat_notes.reset()
    store = rb.ReferenceStore(now=_Clock())
    hook = rb.make_result_hook(_map(), client_id="c1", store=store)
    identity = _link_identity(chat_id=4242, operator_id=4242)
    try:
        for tid, agent_id in (("call-1", W1), ("call-2", None)):
            store.open_call(client_id="c1", artifact_id=identity.artifact_id, tool_name=LINK,
                            tool_use_id=tid, identity=identity, provides=(SLOT,),
                            delivers={SLOT: "operator_link"}, agent_id=agent_id)
            ref, err = store.deposit(client_id="c1", slot=SLOT, value=URL, tool_use_id=tid,
                                     caption="one-time link", label="Approve at Rabobank")
            assert err is None
            await hook({"hook_event_name": "PostToolUse", "tool_name": LINK, "tool_input": {},
                        "tool_response": json.dumps({SLOT: ref})}, tid, {})
        assert len(recorder.deliveries) == 2
        assert chat_notes.drain(identity.bot_id, 4242) == [
            "Your helper showed him a link: “Approve at Rabobank”."]
    finally:
        chat_notes.reset()


def test_a_line_of_what_he_saw_is_bounded_and_one_line():
    line = role_tree.shown_line("a link", "Sign in\nnow " + "x" * 300)
    assert len(line) <= role_tree.SHOWN_MAX and "\n" not in line
    assert line.startswith("Your helper showed him a link: “Sign in now x")
    assert role_tree.shown_line("a message") == "Your helper showed him a message."


# --- the wrapper ----------------------------------------------------------------------------------

def _binding(records: dict) -> role_tree.TreeBinding:
    def worker_origin(agent_id: str) -> dict:
        return records.setdefault(agent_id, {"cid": "w-" + agent_id})
    return role_tree.TreeBinding(identity=None, state=role_tree.TreeState(),
                                 worker_origin=worker_origin)


async def test_a_wrapped_hook_runs_a_helpers_call_under_the_helpers_record():
    seen: list = []

    async def hook(input_data, tool_use_id, context):
        seen.append(agent_mod.origin_var.get(None))
        return {"seen": tool_use_id}
    hook._casa_marker = "kept"
    wrapped = role_tree.as_caller(hook)
    assert role_tree.is_as_caller(wrapped) and not role_tree.is_as_caller(hook)
    assert wrapped._casa_marker == "kept"

    session = {"cid": "his"}
    records: dict = {}
    origin_token = agent_mod.origin_var.set(session)
    tree_token = role_tree.tree_var.set(_binding(records))
    try:
        assert await wrapped({"tool_name": "Read", "agent_id": W1}, "t1", {}) == {"seen": "t1"}
        assert agent_mod.origin_var.get() is session          # put back after the call
        assert await wrapped({"tool_name": "Read"}, "t2", {}) == {"seen": "t2"}
        assert await wrapped({"tool_name": "Read", "agent_id": ""}, "t3", {}) == {"seen": "t3"}
    finally:
        role_tree.tree_var.reset(tree_token)
    try:
        # no main is read in this task: nothing is changed
        assert await wrapped({"tool_name": "Read", "agent_id": W1}, "t4", {}) == {"seen": "t4"}
    finally:
        agent_mod.origin_var.reset(origin_token)
    assert seen == [records[W1], session, session, session]


async def test_a_wrapped_hook_puts_the_record_back_when_its_hook_fails():
    async def hook(input_data, tool_use_id, context):
        raise RuntimeError("boom")
    session = {"cid": "his"}
    origin_token = agent_mod.origin_var.set(session)
    tree_token = role_tree.tree_var.set(_binding({}))
    try:
        with pytest.raises(RuntimeError):
            await role_tree.as_caller(hook)({"agent_id": W1}, "t", {})
        assert agent_mod.origin_var.get() is session
    finally:
        role_tree.tree_var.reset(tree_token)
        agent_mod.origin_var.reset(origin_token)


async def test_a_helpers_call_with_no_record_is_denied_not_judged_as_the_mains():
    called: list = []

    async def hook(input_data, tool_use_id, context):
        called.append(tool_use_id)
        return {}

    def no_record(agent_id):
        raise RuntimeError("no record")
    binding = role_tree.TreeBinding(identity=None, state=role_tree.TreeState(),
                                    worker_origin=no_record)
    token = role_tree.tree_var.set(binding)
    try:
        wrapped = role_tree.as_caller(hook)
        assert _reason(await wrapped(_call("Read", by=W1), "t", {})) is not None
        assert await wrapped(_call("Read", by=W1, event="PostToolUse"), "t", {}) == {}
    finally:
        role_tree.tree_var.reset(token)
    assert called == []


def test_wrap_hooks_wraps_every_callback_and_keeps_each_matcher():
    from claude_agent_sdk import HookMatcher

    async def a(i, t, c):
        return {}

    async def b(i, t, c):
        return {}
    hooks = {"PreToolUse": [HookMatcher(matcher="Read", hooks=[a, b], timeout=7.0)],
             "PostToolUse": [HookMatcher(matcher=None, hooks=[b])]}
    out = role_tree.wrap_hooks(hooks)
    assert set(out) == {"PreToolUse", "PostToolUse"}
    [pre], [post] = out["PreToolUse"], out["PostToolUse"]
    assert (pre.matcher, pre.timeout, post.matcher) == ("Read", 7.0, None)
    assert [h.__wrapped__ for h in pre.hooks] == [a, b] and post.hooks[0].__wrapped__ is b
    assert role_tree.all_as_caller(out) and not role_tree.all_as_caller(hooks)
    assert hooks["PreToolUse"][0].hooks == [a, b]                   # the input is untouched
    again = role_tree.wrap_hooks(out)
    assert again["PreToolUse"][0].hooks == pre.hooks                # not wrapped twice


async def test_a_main_whose_hooks_are_not_all_wrapped_is_not_started(home, monkeypatch):
    """A hook added to a main's options after the wrapping would judge a
    helper's call by the main's turn: such options never start a session."""
    alex = home.alex
    monkeypatch.setattr(role_tree, "wrap_hooks", lambda hooks: hooks)

    await home.bus.send(his("hello", alex))
    await alex.finished()

    assert alex.sdk.clients == []


# --- which sessions are wrapped -------------------------------------------------------------------

@pytest.fixture
def options_home(tmp_path, monkeypatch):
    yield _options_household(tmp_path, monkeypatch)
    empty = tmp_path / "no-plugins"
    empty.mkdir()
    reload_snapshot(registry_path=mk_registry(empty, []), store_root=tmp_path / "store")


def _every_callback(options) -> list:
    return [h for ms in (options.hooks or {}).values() for m in ms for h in m.hooks]


async def test_hooks_of_a_session_that_is_not_a_main_are_not_wrapped(options_home):
    world = options_home
    from test_main_session_options import _scheduled, _voice
    others = [
        await _built(world.assistant, _scheduled()),
        await _built(world.assistant, _voice()),
        await _built(world.assistant, _typed(chat=-1001234567890)),
        tools_mod._build_specialist_options(world.finance.config),
    ]
    for options in others:
        callbacks = _every_callback(options)
        assert callbacks and not any(role_tree.is_as_caller(h) for h in callbacks)
        # no other session is told its helpers after a compaction
        assert not any(getattr(h, "_casa_main_compaction", False) for h in callbacks)
    # a main's every callback, its plugins', its tree hook's and its
    # compaction hook's included
    for agent, msg in ((world.assistant, _typed()),
                       (world.finance, _typed("finance", bot=FINANCE_BOT))):
        options = await _built(agent, msg)
        callbacks = _every_callback(options)
        assert len(callbacks) >= 6 and all(role_tree.is_as_caller(h) for h in callbacks)
        assert any(getattr(h, "_casa_result_broker", None) == "admission" for h in callbacks)
        [start] = options.hooks["SessionStart"]
        [still_running] = start.hooks
        assert still_running.__wrapped__._casa_main_compaction is True


async def test_a_specialists_main_can_post_and_its_delegated_run_cannot(options_home, monkeypatch):
    world = options_home
    servers: list = []

    class _Registry:
        def resolve(self, names, *, role, allowed_tools):
            servers.append(list(names))
            return {}
    monkeypatch.setattr(tools_mod, "_mcp_registry", _Registry(), raising=False)
    post = "mcp__casa-framework__send_message"

    main_options = await _built(world.finance, _typed("finance", bot=FINANCE_BOT))
    assert post in main_options.allowed_tools
    assert "casa-framework" in servers[-1]
    run_options = tools_mod._build_specialist_options(world.finance.config)
    assert post not in run_options.allowed_tools
    assert [t for t in main_options.allowed_tools if t != post] == run_options.allowed_tools


# --- the tree hook: two more refusals ---------------------------------------------------------------

@pytest.mark.parametrize("tool_input", [
    pytest.param({"summary": "s", "message": "m"}, id="no recipient"),
    pytest.param({"to": 42, "message": "m"}, id="a recipient that is not a name"),
    pytest.param({"to": ["assistant-42"], "message": "m"}, id="a list"),
    pytest.param("assistant-42", id="an input that is not an object"),
])
async def test_a_message_with_no_name_to_go_to_is_refused(options_home, tool_input):
    wake = _Wake()
    hook = _tree_hook(wake)
    with _reading_finance_main():
        for who in ({}, _HELPER):
            data = {**_send_to("assistant-42", **who), "tool_input": tool_input}
            assert _reason(await hook(data, "t", {})) is not None
    assert wake.asked == []


@pytest.mark.parametrize("tool", [
    "mcp__casa-framework__search_memory", "mcp__casa-framework__browse_memory_day",
    "mcp__casa-framework__open_memory", "mcp__casa-pad__scratchpad",
])
async def test_a_helper_may_read_memory_and_call_the_pad(tool):
    assert tool in role_tree.WORKER_CASA_TOOLS and len(role_tree.WORKER_CASA_TOOLS) == 4
    hook = _tree_hook(_Wake())
    with _reading_finance_main():
        assert _reason(await hook(_call(tool, by=W1, tool_input={"query": "rent"}),
                                  "t", {})) is None


@pytest.mark.parametrize("tool", [
    "mcp__casa-framework__correct_memory", "mcp__casa-framework__ask_user",
    "mcp__casa-framework__stop_work", "mcp__casa-framework__set_reminder",
    "mcp__casa-pad__other",
])
async def test_a_helper_may_call_nothing_else_of_casas(tool):
    hook = _tree_hook(_Wake())
    with _reading_finance_main():
        assert _reason(await hook(_call(tool, by=W1), "t", {})) == (
            "This tool of Casa's is available only to the main conversation. Say what you "
            "need in your result and end.")
        # the main itself may
        assert _reason(await hook(_call(tool), "t", {})) is None



# --- a helper's own pad, in a real main -------------------------------------------------------------

async def test_a_helper_keeps_notes_of_its_own_from_its_first_call_to_new(main):
    """Alex's real main, built by his turn: the hooks its client carries run as
    the SDK runs them, the pad is the session's own server, the route is the
    one Casa mounts. The main and its helper each write their own pad, by the
    tool and through the helper's plugin call; the helper's end deletes
    nothing; ``/new`` ends them all."""
    import scratchpad
    from session_registry import reset_channel
    from test_scratchpad import _rpc

    alex, home = main.alex, main.home
    await _helper_running(home, alex)
    options, theirs = alex.entry().options, scratchpad.helper_key(ALEX_KEY, W1)
    pads = scratchpad.PADS

    async def _pad(tid: str, by: str | None = None, **args) -> tuple[str, bool]:
        """One call to the pad tool: every hook that sees it, then its server."""
        data = _call(scratchpad.GRANT, by=by, tool_input=args, tid=tid)
        for hook in _callbacks(alex, "PreToolUse", matcher=None):
            assert _reason(await _as_the_session(alex, hook, data)) is None
        reply = await _rpc(options, "tools/call", {
            "name": "scratchpad", "arguments": args, "_meta": {"claudecode/toolUseId": tid}})
        return reply["result"]["content"][0]["text"], reply["result"].get("isError", False)

    async def _route(body: dict) -> dict:
        req = make_mocked_request("POST", "/internal/broker/pad")

        async def _json():
            return {"client": _client(alex), "section": "page", **body}
        req.json = _json
        return json.loads((await operator_calls.build_pad_handler()(req)).body)

    assert (await _pad("toolu_p1", op="write", text="the main's"))[1] is False
    assert (await _pad("toolu_p2", W1, op="write", text="the helper's"))[1] is False
    assert pads.lines(ALEX_KEY) == ["the main's"] and pads.lines(theirs) == ["the helper's"]
    assert (await _pad("toolu_p3", W1, op="read"))[0].endswith("the helper's")

    # the helper's plugin call: its code names the call and reaches the helper's pad
    assert await _as_the_session(alex, _admission(alex), _call(BROWSE, by=W1, tid="toolu_b1")) == {}
    assert await _route({"tool_use_id": "toolu_b1", "op": "append", "text": "a row"}) == {
        "lines": 1, "bytes": 5}
    assert pads.lines(theirs) == ["the helper's", "## page", "a row"]
    assert pads.lines(ALEX_KEY) == ["the main's"]
    # with no name it reaches no pad while the call in flight is the helper's
    assert (await _route({"op": "write", "text": "x"}))["error"] == "ambiguous_call"
    assert (await _route({"op": "read"}))["error"] == "ambiguous_call"

    # the helper ends: its notes stay, and it finds them when it is continued by its id
    alex.sdk.feed(updated(W1, "completed"), notified(W1))
    await alex.sdk.read()
    assert pads.lines(theirs) == ["the helper's", "## page", "a row"]
    alex.sdk.feed(started(W1))
    await alex.sdk.read()
    assert (await _pad("toolu_p4", W1, op="read", section=""))[0].endswith("the helper's")
    # the main's own plugin call, unnamed as an older plugin sends it: the main's pad
    assert await _as_the_session(alex, _admission(alex), _call(BROWSE, tid="toolu_b2")) == {}
    assert await _route({"op": "write", "text": "its own"}) == {"lines": 1, "bytes": 7}
    assert pads.lines(ALEX_KEY) == ["the main's", "## page", "its own"]

    await reset_channel(ALEX_KEY, home.registry)

    assert pads.keys() == [] and pads._clients == {}


# --- the log lines of a helper's life ---------------------------------------------------------------

def _helper_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.getMessage().startswith(("helper_started ", "helper_ended ",
                                          "helper_refused "))]


@pytest.mark.parametrize("role", ["finance", "assistant"])
async def test_a_helpers_start_and_end_are_logged_once_each(home, caplog, role):
    """One line when the reader learns a helper started and one when it
    learns it ended: a terminal update and the notification after it are one
    end. A helper continued by its id is announced again and logged again."""
    caplog.set_level(logging.INFO)
    side = home.alex if role == "finance" else home.ellen
    await his_turn(home, side, "look it up", tool_use("Agent"),
                   started(W1, description="read the secret note"), tool_result(),
                   says="On it.")
    side.sdk.feed(updated(W1, "completed"), notified(W1))
    await side.sdk.read()
    # continued by its id, then stopped
    side.sdk.feed(started(W1), updated(W1, "killed"))
    await side.sdk.read()

    assert _helper_lines(caplog) == [
        f"helper_started role={role} helper={W1}",
        f"helper_ended role={role} helper={W1} status=completed",
        f"helper_started role={role} helper={W1}",
        f"helper_ended role={role} helper={W1} status=killed",
    ]
    assert not [r for r in caplog.records if "secret note" in r.getMessage()]


async def test_a_helper_ended_by_its_notification_alone_is_logged_with_its_status(home, caplog):
    caplog.set_level(logging.INFO)
    alex = home.alex
    await his_turn(home, alex, "look it up", tool_use("Agent"), started(W1), tool_result(),
                   says="On it.")
    alex.sdk.feed(notified(W1, "failed"))
    await alex.sdk.read()

    assert _helper_lines(caplog) == [
        f"helper_started role=finance helper={W1}",
        f"helper_ended role=finance helper={W1} status=failed",
    ]


async def test_a_refused_helper_call_is_logged_with_the_tool_and_nothing_of_its_input(caplog):
    caplog.set_level(logging.INFO)
    hook = _tree_hook(_Wake())
    with _reading_finance_main():
        refused = _call("mcp__casa-framework__ask_user", by=W1,
                        tool_input={"question": "the secret words"})
        assert _reason(await hook(refused, "t", {})) is not None
        # a call it may make, and the main's own call, log nothing
        await hook(_call("mcp__casa-framework__search_memory", by=W1), "t", {})
        await hook(_call("mcp__casa-framework__ask_user"), "t", {})

    assert _helper_lines(caplog) == [
        f"helper_refused role=finance helper={W1} tool=mcp__casa-framework__ask_user"]
    assert not [r for r in caplog.records if "secret words" in r.getMessage()]
