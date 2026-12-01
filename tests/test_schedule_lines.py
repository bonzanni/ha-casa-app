"""A schedule entry that names whose chat session gets its request (``to``).

The entry lives in a resident's trigger file. Each fire writes one line of
Casa's into the named agent's own chat session, its main, instead of starting
a scheduled turn or a job: the agent does the work there, with its helpers,
and posts only when there is something to tell. When the line cannot be
written, or its turn does not run to its end, Casa makes one attempt to tell
the person, through Casa's bot. The scheduler does not dispatch the request
again, and Casa does not retry the notice.

The household is the one ``test_main_turns`` drives: Ellen (``assistant``) is
the resident on Casa's bot, Alex (``finance``) a specialist with a chat and a
bot of his own, real endpoints over recording bots, a real bus and pool, and
each session's stream fed by hand.
"""
from __future__ import annotations

import asyncio
import errno
import json
import os
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from claude_agent_sdk import ProcessError

import agent as agent_mod
import chat_notes
import operator_calls
import plugin_erasure
import result_broker as rb
import role_tree
import sdk_client_pool
import tools as tools_mod
from bus import MessageType
from config import TriggerSpec
from operator_delivery_support import _Clock
from plugin_fixtures import entry, mk_artifact, mk_registry
from plugin_registry import reload_snapshot
from sdk_client_pool import PoolClosing, PoolUnavailable
from sdk_stream import (
    echo, init, interrupted_result, result, settle, text, tool_result, tool_use,
)
from test_agent_api_error_message import patch_retry_sleep
from test_file_handoff_scheduled_job import fire_env  # noqa: F401 — fixture
from test_main_calls import _admission, _as_the_session, _call, _callbacks, _client
from test_main_turns import (  # noqa: F401 — fixtures
    CASA_BOT, OPERATOR, Side, _OneShot, drafts_begun, everything, his, home,
    household, notes_of, said,
)
from trigger_registry import TriggerError, TriggerRegistry

PROMPT = "Run the daily bank sync."
LINE = role_tree.SCHEDULE_LINE.format(name="bank-sync", prompt=PROMPT)
NOT_REACHED = 'Schedule "bank-sync" did not run: Alex could not be reached.'
NOT_FINISHED = 'Schedule "bank-sync" did not finish: Alex hit an error.'
SOMEONE_ELSE = 5550001


def _bank_sync(**over) -> TriggerSpec:
    kw = dict(name="bank-sync", type="cron", schedule="0 7 * * *", channel="telegram",
              prompt=PROMPT, to="finance")
    kw.update(over)
    return TriggerSpec(**kw)


async def _fire(home, trig: TriggerSpec | None = None, *, role: str = "assistant") -> None:
    """Register *trig* (the bank sync by default) for *role* and fire it once,
    as the scheduler would."""
    sched = MagicMock()
    registry = TriggerRegistry(scheduler=sched, app=web.Application(), bus=home.bus)
    registry.register_agent(role, [trig or _bank_sync()], ["telegram"])
    await sched.add_job.call_args.args[0]()


def notices(home) -> list[str]:
    """Every notice Casa's own bot posted."""
    return [kw["text"] for kw in home.ellen.bot.sent]


def lines_for(home, role: str = "finance") -> list:
    """Every message the bus took for *role*."""
    return [m for m in home.bus._log if m.target == role]


def pooled_turns(side: Side) -> int:
    """How many lines were written into the agent's pooled sessions."""
    return sum(len(client.written) for client in side.sdk.clients)


@pytest.fixture
def one_shots(monkeypatch) -> list:
    """The options of every one-shot client a turn builds outside the pool."""
    _OneShot.made = []
    monkeypatch.setattr(sdk_client_pool, "_default_make_client", _OneShot)
    return _OneShot.made


async def _runs(home, *frames) -> None:
    """The line's turn: written into Alex's main, echoed, then *frames*."""
    alex = home.alex
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), *frames)
    await alex.finished()


# --- the fire --------------------------------------------------------------------------------

async def test_a_fire_writes_one_line_into_that_agents_main(home, monkeypatch):
    started = []
    real = tools_mod.start_scheduled_job

    async def counted(role, trig):
        started.append(role)
        return await real(role, trig)
    monkeypatch.setattr(tools_mod, "start_scheduled_job", counted)

    await _fire(home)

    [line] = home.bus._log
    assert line.target == "finance" and line.type is not MessageType.SCHEDULED
    assert line.context["synthetic"] == "tree_note"
    assert line.context["schedule"] == "bank-sync"
    assert line.context["schedule_owner"] == "assistant"
    assert line.context["chat_id"] == str(OPERATOR)
    assert line.content == LINE
    assert started == []
    await _runs(home, result())
    assert notices(home) == []


async def test_the_line_runs_as_a_turn_of_the_main_with_its_helper_definition(home):
    alex = home.alex
    await _fire(home)
    await _runs(home, text("On it."), result())

    assert notes_of(alex) == [LINE]
    assert alex.sdk.prompt().endswith(LINE)
    # the request and the schedule's name reach the session, whatever the line's wording
    assert "Run the daily bank sync." in alex.sdk.prompt()
    assert "bank-sync" in alex.sdk.prompt()
    [client] = alex.sdk.clients
    assert "finance-worker" in (client.options.agents or {})
    assert alex.entry().is_main
    assert pooled_turns(alex) == 1


async def test_the_reply_to_a_schedule_line_is_not_posted_and_a_post_on_purpose_is(
        home, monkeypatch):
    alex = home.alex
    drafts = drafts_begun(alex, monkeypatch)
    await _fire(home)
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("Noted."))
    await alex.sdk.read()
    sent = await alex.in_session(lambda: tools_mod.send_message.handler(
        {"message": "Three new payments came in."}))
    assert "Error" not in sent["content"][0]["text"]
    alex.sdk.feed(text("Done."), result())
    await alex.finished()

    assert said(alex.bot) == ["Three new payments came in."]
    assert alex.bot.drafts == [] and alex.bot.edits == [] and alex.bot.sent == []
    assert drafts == []
    assert everything(home.ellen.bot) == ([], [], [], [], [])


def assert_nothing_ran(home, one_shots) -> None:
    """No message went over the bus and neither agent ran a turn."""
    assert list(home.bus._log) == []
    assert home.alex.turns == [] and home.ellen.turns == [] and one_shots == []


async def test_a_fire_for_a_chat_that_is_not_open_tells_him_once_and_starts_nothing(
        household, one_shots):
    home = await household(chat="not_open")
    before = everything(home.alex.bot)
    await _fire(home)
    await settle()

    assert notices(home) == ['Schedule "bank-sync" did not run: Alex\'s chat is not open yet.']
    assert everything(home.alex.bot) == before
    assert_nothing_ran(home, one_shots)


async def test_a_bot_that_is_down_is_not_reported_as_a_chat_never_opened(home, one_shots):
    home.alex.ep._app = None                        # its bot is not running
    await _fire(home)
    await settle()

    assert notices(home) == [NOT_REACHED]
    assert_nothing_ran(home, one_shots)


async def test_a_line_the_bus_does_not_take_is_told_once(home, one_shots):
    home.bus.unregister("finance")                  # Alex's queue is gone from the bus
    await _fire(home)
    await settle()

    assert notices(home) == [NOT_REACHED]
    assert_nothing_ran(home, one_shots)


async def test_a_fire_with_no_operator_tells_nobody_and_starts_nothing(
        home, monkeypatch, one_shots):
    monkeypatch.setattr(home.alex.ep, "chat_id", "")
    monkeypatch.setattr(home.ellen.ep, "chat_id", "")
    await _fire(home)
    await settle()

    assert notices(home) == [] and everything(home.alex.bot) == ([], [], [], [], [])
    assert_nothing_ran(home, one_shots)


async def test_a_fire_for_a_role_that_is_gone(home, one_shots):
    await _fire(home, _bank_sync(to="tax"))
    await settle()

    assert notices(home) == ['Schedule "bank-sync" did not run: that agent is not installed.']
    assert_nothing_ran(home, one_shots)


async def test_a_job_entry_still_starts_its_job(fire_env, tmp_path):  # noqa: F811
    import agent_loader
    specs = agent_loader._build_triggers({"triggers": [{
        "name": "quarterly-check", "type": "cron", "schedule": "0 7 * * 1",
        "channel": "telegram", "job": "probe:check", "task": "Run it."}]},
        agent_dir=str(tmp_path))
    sched, bus = MagicMock(), MagicMock()
    bus.send = AsyncMock()
    TriggerRegistry(scheduler=sched, app=web.Application(), bus=bus).register_agent(
        "assistant", specs, ["telegram"])
    await sched.add_job.call_args.args[0]()

    [launch] = fire_env.launches
    assert launch["host"] is fire_env.host and launch["task"] == "Run it."
    bus.send.assert_not_awaited()
    assert fire_env.notices == [] and fire_env.echoes == []


# --- registration and the schedule list ------------------------------------------------------

def test_a_to_entry_on_another_channel_is_refused_at_registration():
    registry = TriggerRegistry(scheduler=MagicMock(), app=web.Application(), bus=MagicMock())
    with pytest.raises(TriggerError, match="telegram"):
        registry.register_agent("assistant", [_bank_sync(channel="voice")],
                                ["telegram", "voice"])


def test_registration_does_not_ask_whether_the_addressed_agent_exists():
    sched = MagicMock()
    registry = TriggerRegistry(scheduler=sched, app=web.Application(), bus=MagicMock())
    registry.register_agent("assistant", [_bank_sync(to="nobody-yet")], ["telegram"])
    sched.add_job.assert_called_once()


async def test_the_addressed_agents_schedule_lists_the_entry():
    from datetime import timezone

    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    sched = AsyncIOScheduler(timezone=timezone.utc)
    sched.start(paused=True)
    try:
        registry = TriggerRegistry(scheduler=sched, app=web.Application(), bus=MagicMock())
        registry.register_agent("assistant", [
            _bank_sync(schedule="*/5 * * * *"),
            TriggerSpec(name="morning", type="cron", schedule="*/5 * * * *",
                        channel="telegram", prompt="p"),
        ], ["telegram"])
        theirs = registry.list_jobs_for("finance", within_hours=24)
        ours = registry.list_jobs_for("assistant", within_hours=24)
    finally:
        sched.shutdown(wait=False)

    assert [(s.name, s.type, s.schedule_desc) for s in theirs] == [
        ("bank-sync", "cron", "*/5 * * * *")]
    assert theirs[0].next_fire is not None
    assert sorted(s.name for s in ours) == ["bank-sync", "morning"]


# --- telling him -----------------------------------------------------------------------------

async def test_a_delivered_notice_is_noted_once(home):
    await tools_mod.tell_schedule_refusal("assistant", NOT_REACHED)

    assert notices(home) == [NOT_REACHED]
    assert chat_notes.drain(CASA_BOT, OPERATOR) == [NOT_REACHED]


async def test_a_notice_that_is_not_delivered_is_tried_once_and_not_noted(home, monkeypatch):
    tried = []

    async def timed_out(**kw):                      # the Bot API send under Casa's own endpoint
        tried.append((kw["chat_id"], kw["text"]))
        raise TimeoutError("Timed out")
    monkeypatch.setattr(home.ellen.bot, "send_message", timed_out)

    await tools_mod.tell_schedule_refusal("assistant", NOT_REACHED)

    assert tried == [(OPERATOR, NOT_REACHED)]
    assert notices(home) == []
    assert chat_notes.drain(CASA_BOT, OPERATOR) == []


async def test_with_no_operator_a_notice_goes_nowhere(home, monkeypatch):
    monkeypatch.setattr(home.alex.ep, "chat_id", "")
    monkeypatch.setattr(home.ellen.ep, "chat_id", "")
    await tools_mod.tell_schedule_refusal("assistant", NOT_REACHED)
    assert notices(home) == [] and chat_notes.drain(CASA_BOT, OPERATOR) == []


# --- what counts as having run ---------------------------------------------------------------

async def test_a_line_that_cannot_take_the_pooled_path_runs_nowhere_and_is_told_once(
        home, monkeypatch, one_shots):
    async def refused(**_kw):
        raise PoolUnavailable("entry unstable after retry")
    monkeypatch.setattr(home.alex.agent._pool, "turn", refused)

    await _fire(home)
    await home.alex.finished()

    assert pooled_turns(home.alex) == 0 and one_shots == []
    assert notices(home) == [NOT_REACHED]


async def test_a_line_whose_main_is_gone_when_it_is_processed_is_told_once(
        home, monkeypatch, one_shots):
    await _fire(home)
    # the bus has the line; before it is processed, the operator is someone else
    monkeypatch.setattr(home.alex.ep, "chat_id", str(SOMEONE_ELSE))
    monkeypatch.setattr(home.ellen.ep, "chat_id", str(SOMEONE_ELSE))
    await home.alex.finished()

    assert pooled_turns(home.alex) == 0 and one_shots == []
    assert home.ellen.bot.sent == [{"chat_id": SOMEONE_ELSE, "text": NOT_REACHED}]


async def test_a_failed_line_after_a_successful_one_on_the_same_session_is_told(
        home, one_shots):
    alex = home.alex
    await _fire(home)
    await _runs(home, result())
    await _fire(home)                               # the next day, on the same warm client
    await _runs(home, text("Two of three accounts are"),
                result(is_error=True, subtype="error_during_execution", words="boom"))

    assert len(alex.sdk.clients) == 1 and one_shots == []
    assert pooled_turns(alex) == 2 and len(lines_for(home)) == 2
    assert notices(home) == [NOT_FINISHED]


async def test_a_line_whose_turn_returns_an_error_is_told_once(home, one_shots):
    await _fire(home)
    await _runs(home, text("Two of three accounts are"),
                result(is_error=True, subtype="error_during_execution", words="boom"))

    assert pooled_turns(home.alex) == 1 and one_shots == []
    assert notices(home) == [NOT_FINISHED]
    assert everything(home.alex.bot) == ([], [], [], [], [])     # nothing of the partial text


async def test_a_line_whose_turn_raises_is_told_once(home, one_shots):
    alex = home.alex
    await _fire(home)
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("partly"))
    alex.sdk.last.end(ProcessError("Command failed", exit_code=-9))
    await alex.finished()

    assert pooled_turns(alex) == 1 and one_shots == []
    assert notices(home) == [NOT_FINISHED]
    assert everything(alex.bot) == ([], [], [], [], [])


async def test_a_line_that_hits_the_step_ceiling_is_told_once(home, one_shots):
    await _fire(home)
    await _runs(home, tool_use(), tool_result(),
                result(is_error=True, subtype="error_max_turns", num_turns=40))

    assert pooled_turns(home.alex) == 1 and one_shots == []
    assert notices(home) == [NOT_FINISHED]


async def test_a_line_refused_in_its_result_is_told_once(home, one_shots):
    await _fire(home)
    await _runs(home, result(is_error=False, stop_reason="refusal"))

    assert pooled_turns(home.alex) == 1 and one_shots == []
    assert notices(home) == [NOT_FINISHED]


async def test_a_line_with_an_api_fault_on_an_earlier_frame_is_told_once(home, one_shots):
    await _fire(home)
    await _runs(home, text("Invalid API key", error="authentication_failed"), result())

    assert pooled_turns(home.alex) == 1 and one_shots == []
    assert notices(home) == [NOT_FINISHED]


async def test_a_line_that_ran_silently_tells_nothing(home, one_shots):
    await _fire(home)
    await _runs(home, result())

    assert pooled_turns(home.alex) == 1 and one_shots == []
    assert notices(home) == []
    assert everything(home.alex.bot) == ([], [], [], [], [])


async def test_a_line_whose_result_was_seen_tells_nothing_when_publishing_its_session_then_fails(
        home, monkeypatch, one_shots):
    async def broken(**_kw):
        raise RuntimeError("sessions file is read-only")
    monkeypatch.setattr(home.registry, "register", broken)

    await _fire(home)
    await _runs(home, tool_use(), tool_result(), result())

    assert pooled_turns(home.alex) == 1 and one_shots == []
    assert notices(home) == []


async def test_a_line_that_ran_is_not_run_again_when_publishing_its_session_fails_retryably(
        home, monkeypatch, one_shots):
    alex = home.alex
    real, writes = home.registry._write, []

    def timed_out(data):                            # the first save of sessions.json times out
        writes.append(data)
        if len(writes) == 1:
            raise OSError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT))
        return real(data)
    monkeypatch.setattr(home.registry, "_write", timed_out)

    with patch_retry_sleep():
        await _fire(home)
        await _runs(home, result())                 # no tool call, a successful result

    assert len(writes) == 1
    assert len(list(home.bus._log)) == 1
    assert pooled_turns(alex) == 1 and one_shots == []
    assert notices(home) == []


async def test_an_ordinary_message_keeps_its_second_attempt_after_the_same_failure(
        home, monkeypatch, one_shots):
    alex = home.alex
    real, writes = home.registry._write, []

    def timed_out(data):                            # the first save of sessions.json times out
        writes.append(data)
        if len(writes) == 1:
            raise OSError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT))
        return real(data)
    monkeypatch.setattr(home.registry, "_write", timed_out)

    with patch_retry_sleep():
        await home.bus.send(his("anything new on the accounts?", alex))
        u = await alex.sdk.wrote()
        alex.sdk.feed(init(), echo(u), result())    # no tool call, a successful result
        await _runs(home, text("Nothing new."), result())    # the turn's own second attempt

    assert len(list(home.bus._log)) == 1
    assert pooled_turns(alex) == 2 and one_shots == []
    assert notices(home) == []


async def test_a_line_that_succeeds_on_the_turns_own_second_attempt_tells_nothing(
        home, one_shots):
    alex = home.alex
    with patch_retry_sleep():
        await _fire(home)
        u = await alex.sdk.wrote()
        alex.sdk.feed(init(), echo(u), text("Rate limited", error="rate_limit"), result())
        u = await alex.sdk.wrote()                  # the turn's own second attempt
        alex.sdk.feed(init(), echo(u), result())
        await alex.finished()

    assert pooled_turns(alex) == 2 and one_shots == []
    assert notices(home) == []
    assert len(lines_for(home)) == 1


async def test_the_stopped_outcome_tells_nothing(home, one_shots):
    alex = home.alex
    await _fire(home)
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("Looking"))
    await alex.sdk.read()
    # a line's turn has no draft, so he cannot press Stop on it: the stop is
    # asked for directly, by the key it was started with
    stop_key = alex.turns[-1].context["_turn_scope"].stop_key
    assert await sdk_client_pool.interrupt_turns(stop_key) == 1
    alex.sdk.feed(interrupted_result())
    await alex.finished()

    assert pooled_turns(alex) == 1 and one_shots == []
    assert notices(home) == []


async def test_a_line_waiting_behind_a_turn_he_stops_still_runs_once(home, one_shots):
    alex = home.alex
    await home.bus.send(his("go through last month", alex))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("Going through"))
    await alex.sdk.read()

    await _fire(home)                               # waits behind his turn
    await settle()
    assert pooled_turns(alex) == 1
    his_key = alex.turns[0].context["_turn_scope"].stop_key
    assert await sdk_client_pool.interrupt_turns(his_key) == 1
    alex.sdk.feed(interrupted_result())
    await alex.finished()

    await _runs(home, result())
    assert notes_of(alex) == [LINE]
    assert pooled_turns(alex) == 2 and one_shots == []
    assert notices(home) == []


async def test_a_line_cut_by_shutdown_tells_nothing(home, monkeypatch, one_shots):
    async def closing(**_kw):
        raise PoolClosing("pool closing")
    monkeypatch.setattr(home.alex.agent._pool, "turn", closing)
    agent_mod.begin_process_stop()
    try:
        await _fire(home)
        await home.alex.finished()
        await settle()
    finally:
        agent_mod._STOPPING_RUNTIMES.discard(asyncio.get_running_loop())

    assert pooled_turns(home.alex) == 0 and one_shots == []
    assert notices(home) == []


@pytest.mark.parametrize("way", ["no pooled path", "an error result", "its main is gone"])
async def test_a_wake_line_failing_the_same_ways_still_tells_nobody(
        home, monkeypatch, one_shots, way):
    alex = home.alex
    wake = role_tree.note_message(alex.identity, "Ellen is about to write to you. Nothing to do yet.")
    if way == "no pooled path":
        async def refused(**_kw):
            raise PoolUnavailable("entry unstable after retry")
        monkeypatch.setattr(alex.agent._pool, "turn", refused)
    await home.bus.send(wake)
    if way == "its main is gone":
        monkeypatch.setattr(alex.ep, "chat_id", str(SOMEONE_ELSE))
        monkeypatch.setattr(home.ellen.ep, "chat_id", str(SOMEONE_ELSE))
    if way == "an error result":
        await _runs(home, result(is_error=True, subtype="error_during_execution", words="x"))
    else:
        await alex.finished()

    assert notices(home) == [] and everything(alex.bot) == ([], [], [], [], [])
    # as before: a wake line the pool cannot take runs on the one-shot path
    assert len(one_shots) == (1 if way == "no pooled path" else 0)


# --- a plugin's notice in the line's turn ----------------------------------------------------

REPORT = "mcp__plugin_probe_api__report"
REPORTER = {"casa": {"resultContract": {"version": 1, "tools": {
    "report": {"result": "capability", "provides": ["report"],
               "delivers": {"report": "operator_message"}}}}}}
SUMMARY = "Three new payments, token SUMMARY-7e2a."


@pytest.fixture
async def reporting(home, monkeypatch):
    """The household, both agents loading a plugin whose ``report`` tool
    delivers an operator message, with fresh stores of Casa's records of
    plugin calls and of the plugins whose data is being erased."""
    monkeypatch.setattr(rb, "STORE", rb.ReferenceStore(now=_Clock()))
    monkeypatch.setattr(operator_calls, "CALLS", operator_calls.OperatorCalls(now=_Clock()))
    monkeypatch.setattr(plugin_erasure, "FENCE", plugin_erasure.EraseFence())
    store = home.tmp_path / "store"
    plugin = entry("probe", ["specialist:finance", "resident:assistant"])
    mk_artifact(store, "probe", plugin["artifact_id"], mcp_servers={"api": {}},
                extra_manifest=REPORTER)
    listing = home.tmp_path / "with-probe"
    listing.mkdir()
    reload_snapshot(registry_path=mk_registry(listing, [plugin]), store_root=store)
    return home


async def test_a_plugins_notice_in_a_schedule_lines_turn_is_posted_in_that_agents_chat(
        reporting):
    home = reporting
    alex = home.alex
    await _fire(home)
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u))
    await alex.sdk.read()
    assert await _as_the_session(alex, _admission(alex), _call(REPORT, tid="toolu_r")) == {}
    ref, err = rb.STORE.deposit(client_id=_client(alex), slot="report", value=SUMMARY,
                                tool_use_id="toolu_r")
    assert err is None
    [result_hook] = [h for h in _callbacks(alex, "PostToolUse")
                     if getattr(h, "_casa_result_broker", None) == "result"]
    out = await _as_the_session(alex, result_hook, {
        **_call(REPORT, event="PostToolUse", tid="toolu_r"),
        "tool_response": json.dumps({"report": ref})})
    assert json.loads(out["hookSpecificOutput"]["updatedToolOutput"])["casa_delivery"][
        "status"] == "delivered"
    alex.sdk.feed(text("Posted."), result())
    await alex.finished()

    [post] = said(alex.bot)
    assert "SUMMARY-7e2a" in post
    assert [(int(kw["chat_id"]), kw["rich_message"].get("markdown"))
            for _name, kw in alex.bot.rich] == [(OPERATOR, post)]
    assert everything(home.ellen.bot) == ([], [], [], [], [])
