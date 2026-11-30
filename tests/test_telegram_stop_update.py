"""Stop pressed on a reply's draft.

Telegram reports the press as an update, ``stopped_message_generation``,
naming the chat and the draft. The channel ends that draft's stream and asks
the SDK client pool to interrupt the turn that was writing it — and nothing
else: a press for a draft this channel is not writing, or one that names
another chat than the draft's, is ignored.

python-telegram-bot 22.8 has no field for this update: the payload is kept in
``Update.api_kwargs``, and only a handler that takes every update sees it. So
all of this runs against the real library, in a fresh interpreter (this
process imports a stub of it): each scenario starts an endpoint through
``TelegramChannel._rebuild`` over a canned Bot API, feeds it updates the way
a webhook does, and waits for every handler to finish. That is also what
shows the handlers of ordinary updates still run, on Casa's bot and on an
agent's own bot, whose updates pass its intake queue first.

The log line of a press needs none of that: it is read in this process, from
the handler called directly on a channel over a fake bot.
"""
from __future__ import annotations

import json
import logging
import pathlib
import subprocess
import sys
import types

import pytest

from channels.telegram import ALLOWED_UPDATES_AGENT, ALLOWED_UPDATES_CASA
from telegram_channel_double import _mk_channel_with_fake_bot

CODE = pathlib.Path(__file__).resolve().parents[1] / "casa" / "rootfs" / "opt" / "casa"

_SCENARIOS = r'''
import asyncio, json, logging, sys
sys.path.insert(0, sys.argv[1])
try:
    import httpx
    from telegram import Update
except ImportError:
    print(json.dumps({"skip": True})); raise SystemExit(0)

import channels.telegram as tg
import own_voice
import sdk_client_pool
from channels.telegram import TelegramChannel
from channels.telegram_draft import DraftStream

CHAT, CASA_BOT, AGENT_BOT = 42, 111, 222
update_ids = iter(range(1, 10_000))
interrupts = []          # the keys the pool was asked to stop a turn by
offered = []             # the updates an agent's bot offered its chat's lifecycle
called = []              # every Bot API method the endpoint called
_TEXT_CALLS = {"sendMessage", "sendMessageDraft", "editMessageText"}


def bot_api(request):
    name = request.url.path.rsplit("/", 1)[-1]
    called.append(name)
    result = True
    if name == "getMe":
        bot = int(request.url.path.split("/bot", 1)[1].split(":", 1)[0])
        result = {"id": bot, "is_bot": True, "first_name": "t", "username": "t_bot"}
    return httpx.Response(200, json={"ok": True, "result": result})


_request = tg._SurrogateSafeRequest
tg._SurrogateSafeRequest = lambda: _request(
    httpx_kwargs={"transport": httpx.MockTransport(bot_api)})


async def interrupt_turns(stop_key):
    interrupts.append(stop_key)
    return 1


async def intake(bot_id, update_json):
    offered.append(sorted(update_json))
    return "deliver"


sdk_client_pool.interrupt_turns = interrupt_turns
own_voice.intake = intake


class Scope:
    """What a draft reads and marks of the scope its turn's context carries."""
    stop_key = "k1"
    stop_pressed = False


def stop_update(draft_id, chat=CHAT):
    return {"update_id": next(update_ids), "stopped_message_generation": {
        "chat": {"id": chat, "type": "private"}, "draft_id": draft_id}}


def message_update():
    person = {"id": CHAT, "is_bot": False, "first_name": "Op"}
    return {"update_id": next(update_ids), "message": {
        "message_id": 5, "date": 1794339400, "text": "hello", "from": person,
        "chat": {"id": CHAT, "type": "private", "first_name": "Op"}}}


async def started(bot):
    """An endpoint brought up as in production, with the text handler
    replaced by one that records it ran."""
    del interrupts[:], offered[:]
    casa = bot == "casa"
    ch = TelegramChannel(
        bot_token=f"{CASA_BOT if casa else AGENT_BOT}:AA", chat_id=str(CHAT),
        default_agent="assistant" if casa else "finance", is_casa=casa,
        known_bot_id=None if casa else AGENT_BOT,
        webhook_url="https://casa.example")
    handled = []

    async def on_text(update, context=None):
        handled.append("text")

    ch.handle_update = on_text
    await ch._rebuild()
    return ch, handled


async def open_draft(ch):
    """Start a turn's draft on *ch*. Returns the id its draft calls carry
    and its stream."""
    sends, carried = [], []

    def new_stream(**kw):
        sends.append(kw["send"])
        return DraftStream(**kw)

    async def send_draft(target_chat, draft_id, text):
        carried.append(draft_id)

    ch._new_draft_stream = new_stream
    ch._send_draft = send_draft
    ch.create_on_token({"chat_id": str(CHAT), "cid": "c1", "_turn_scope": Scope()})
    await sends[0]("text")
    [(_chat, stream)] = ch._streams.values()
    return carried[0], stream


async def deliver(ch, *payloads):
    """Feed *payloads* as a webhook does, then wait for every handler."""
    for payload in payloads:
        assert await ch.process_webhook_update(payload) == "accepted"
    await ch._app.update_queue.join()
    await ch.stop()


async def stop(bot, draft=str, chat=CHAT, offset=0):
    ch, handled = await started(bot)
    draft_id, stream = await open_draft(ch)
    del called[:]
    await deliver(ch, stop_update(draft(draft_id + offset), chat))
    return {"carried": type(draft_id).__name__, "ended": stream.ended,
            "marked": stream.scope.stop_pressed,
            "interrupts": list(interrupts), "streams": len(ch._streams),
            "handled": handled, "offered": list(offered),
            "sent": [name for name in called if name in _TEXT_CALLS]}


async def message(bot):
    ch, handled = await started(bot)
    _draft_id, stream = await open_draft(ch)
    await deliver(ch, message_update())
    return {"ended": stream.ended, "interrupts": list(interrupts),
            "handled": handled, "offered": list(offered)}


async def failing_interrupt():
    ch, _handled = await started("casa")
    draft_id, stream = await open_draft(ch)
    logged = []
    handler = logging.Handler()
    handler.emit = lambda record: logged.append(record.levelname)
    logging.getLogger("channels.telegram").addHandler(handler)

    async def failing(cid):
        raise RuntimeError("the pool is gone")

    sdk_client_pool.interrupt_turns = failing
    try:
        await ch._on_stop_update(
            Update.de_json(stop_update(str(draft_id)), None), None)
        raised = None
    except Exception as exc:
        raised = repr(exc)
    finally:
        sdk_client_pool.interrupt_turns = interrupt_turns
        logging.getLogger("channels.telegram").removeHandler(handler)
        await ch.stop()
    return {"raised": raised, "ended": stream.ended, "logged": logged,
            "marked": stream.scope.stop_pressed}


SCENARIOS = {
    "stop:casa": lambda: stop("casa"),
    "stop:agent": lambda: stop("agent"),
    "stop:int-draft-id": lambda: stop("casa", draft=int),
    "stop:unknown-draft": lambda: stop("casa", offset=1),
    "stop:another-chat": lambda: stop("casa", chat=7),
    "message:casa": lambda: message("casa"),
    "message:agent": lambda: message("agent"),
    "failing-interrupt": failing_interrupt,
}


async def main():
    parsed = Update.de_json(stop_update("7"), None)
    out = {"api_kwargs": dict(parsed.api_kwargs)}
    for name, scenario in SCENARIOS.items():
        try:
            out[name] = await asyncio.wait_for(scenario(), timeout=20)
        except Exception as exc:
            out[name] = {"error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(out))


asyncio.run(main())
'''


@pytest.fixture(scope="module")
def ran() -> dict:
    proc = subprocess.run(
        [sys.executable, "-c", _SCENARIOS, str(CODE)],
        capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr[-3000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    if out.get("skip"):
        pytest.skip("python-telegram-bot not installed")
    return out


def _scenario(ran: dict, name: str) -> dict:
    # The library keeps the update's payload where the channel reads it. Once
    # it gains a field for this update, the payload moves there.
    assert ran["api_kwargs"] == {"stopped_message_generation": {
        "chat": {"id": 42, "type": "private"}, "draft_id": "7"}}
    got = ran[name]
    assert "error" not in got, got["error"]
    return got


@pytest.mark.parametrize("bot", ["casa", "agent"])
def test_stop_ends_the_stream_and_asks_by_the_drafts_stop_key(ran, bot):
    got = _scenario(ran, f"stop:{bot}")
    assert got["ended"] is True
    # once, with the stop key of the turn the draft was opened for, which is
    # not the turn's correlation id ("c1")
    assert got["interrupts"] == ["k1"]
    assert got["marked"] is True                # and the press is marked on that turn's scope
    assert got["streams"] == 0
    assert got["handled"] == []                 # it is nobody's message
    assert got["sent"] == []                    # nothing is sent to the chat
    # an agent's bot offers the update to its chat's lifecycle like any other
    assert got["offered"] == ([] if bot == "casa" else [
        ["stopped_message_generation", "update_id"]])


def test_stop_matches_a_string_draft_id_against_an_int(ran):
    # The draft calls carry the id as a number; the update names it as text.
    got = _scenario(ran, "stop:casa")
    assert got["carried"] == "int"
    assert got["ended"] is True and got["interrupts"] == ["k1"]
    # ... and as a number, which is what the API reference says it is.
    got = _scenario(ran, "stop:int-draft-id")
    assert got["ended"] is True and got["interrupts"] == ["k1"]


def test_stop_for_an_unknown_draft_is_ignored(ran):
    got = _scenario(ran, "stop:unknown-draft")
    assert got["ended"] is False
    assert got["interrupts"] == [] and got["marked"] is False
    assert got["streams"] == 1


def test_stop_from_another_chat_is_ignored(ran):
    got = _scenario(ran, "stop:another-chat")
    assert got["ended"] is False
    assert got["interrupts"] == [] and got["marked"] is False
    assert got["streams"] == 1


@pytest.mark.parametrize("bot", ["casa", "agent"])
def test_other_updates_do_not_reach_the_stop_path(ran, bot):
    got = _scenario(ran, f"message:{bot}")
    assert got["handled"] == ["text"]           # the message handler still ran
    assert got["ended"] is False
    assert got["interrupts"] == []
    assert got["offered"] == ([] if bot == "casa" else [["message", "update_id"]])


def test_stop_update_is_listed_for_both_bots():
    assert "stopped_message_generation" in ALLOWED_UPDATES_CASA
    assert "stopped_message_generation" in ALLOWED_UPDATES_AGENT


def test_a_failing_interrupt_does_not_raise(ran):
    got = _scenario(ran, "failing-interrupt")
    assert got["raised"] is None
    assert got["ended"] is True
    assert got["logged"] == ["ERROR"]
    # the press was marked on the turn's scope before the pool was asked: a
    # turn that still waits for its session ends there all the same
    assert got["marked"] is True


@pytest.mark.parametrize("reached", [1, 0])
async def test_a_press_is_logged_with_its_cid_and_the_turns_reached(
    monkeypatch, caplog, reached,
):
    # A press that reached no turn is logged too: the count is what tells
    # the two apart.
    ch, bot = _mk_channel_with_fake_bot()
    ch.create_on_token({"chat_id": "42", "cid": "c1"})
    [draft_id] = ch._streams
    asked_with = []

    async def interrupt_turns(stop_key):
        asked_with.append(stop_key)
        return reached

    monkeypatch.setattr("sdk_client_pool.interrupt_turns", interrupt_turns)
    press = types.SimpleNamespace(api_kwargs={"stopped_message_generation": {
        "chat": {"id": 42, "type": "private"}, "draft_id": draft_id}})

    with caplog.at_level(logging.INFO, logger="channels.telegram"):
        await ch._on_stop_update(press)

    assert ch._streams == {}
    # a draft opened with no turn scope has nothing to mark, and asks the
    # pool by the correlation id
    assert asked_with == ["c1"]
    assert [(r.levelname, r.getMessage()) for r in caplog.records
            if r.name == "channels.telegram"] == [
        ("INFO", f"Stop pressed on a draft (cid=c1): turns interrupted={reached}")]
    assert bot.send_message.await_count == 0


# --- Stop in an agent's main, with helpers running -------------------------------------------
#
# Driven over a real agent and its endpoint: the household of the main-session
# tests, whose session streams are fed by hand. The press reaches the real pool.

import sdk_client_pool  # noqa: E402
import session_gate  # noqa: E402
from role_tree import note_message  # noqa: E402
from test_main_turns import (  # noqa: E402,F401 — the household fixtures
    his, his_turn, home, household, notes_of, said, until,
)
from sdk_stream import (  # noqa: E402
    PEER, echo, init, interrupted_result, notified, result, settle, started, text,
    updated, user,
)

_W1, _W2 = "a3f09c2d18e47b560", "a7b1e44c0d92f6a35"


async def _press_stop(side, draft_id: str | None = None) -> None:
    """Stop pressed on the draft *side*'s endpoint is writing, or on the one
    named."""
    from own_voice_world import OPERATOR
    if draft_id is None:
        [draft_id] = side.ep._streams
    await side.ep._on_stop_update(types.SimpleNamespace(api_kwargs={
        "stopped_message_generation": {"chat": {"id": OPERATOR, "type": "private"},
                                       "draft_id": draft_id}}))


async def test_stop_tells_the_main_which_workers_ended(home):
    import asyncio

    alex = home.alex
    await his_turn(home, alex, "two things",
                   started(_W1, description="Check the bank statements"),
                   started(_W2, description="Find last year's invoice"))
    await home.bus.send(his("and one more", alex))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("Working on"))
    await alex.sdk.read()

    await _press_stop(alex)
    await asyncio.wait_for(alex.sdk.last.interrupted.wait(), 5.0)
    # the interrupt ends every helper alive, ahead of the turn's result
    alex.sdk.feed(updated(_W1, "killed"), notified(_W1, "stopped"),
                  updated(_W2, "killed"), notified(_W2, "stopped"), interrupted_result())
    await alex.finished()

    # one line of Casa's, once his turn has ended, naming what the Stop ended
    note = await alex.sdk.wrote()
    assert notes_of(alex) == [
        "The person pressed Stop. That also ended: Check the bank statements; "
        "Find last year's invoice. Start again only what is still wanted."]
    alex.sdk.feed(init(), echo(note), result())
    await alex.finished()
    assert len(alex.turns) == 3


async def test_a_stop_of_a_message_still_waiting_sends_no_note(home):
    alex = home.alex
    await his_turn(home, alex, "two things",
                   started(_W1, description="Check the bank statements"))
    # a colleague's turn is running: his next message waits, unwritten
    alex.sdk.feed(init(), user(origin=PEER))
    await alex.sdk.read()
    await home.bus.send(his("and one more", alex))
    await until(lambda: alex.entry().state == "in_turn")

    await _press_stop(alex)
    alex.sdk.feed(text("for the colleague"), result(origin=PEER))
    await alex.finished()
    await settle()
    assert notes_of(alex) == []
    assert len(alex.sdk.last.written) == 1          # nothing more was written


async def test_stop_reaches_a_message_that_still_waits_for_its_session(home):
    """A line of Casa's is being answered when his message arrives: it waits
    for the session and is in no pool yet. Stop on its draft ends it there."""
    import asyncio

    alex = home.alex
    await home.bus.send(note_message(alex.identity, "Ellen left a file for you."))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("Noted."))
    await alex.sdk.read()

    msg = his("what is the total?", alex)
    await home.bus.send(msg)
    await until(lambda: len(alex.ep._streams) == 1)                 # his draft is there
    await until(lambda: session_gate._SESSION_GATES[alex.key][1] == 2)
    [(_chat, stream)] = alex.ep._streams.values()
    # The press names the draft; the draft's stream carries the stop key of
    # his message's turn, and no pool runs a turn under it yet.
    stop_key = msg.context["_turn_scope"].stop_key
    assert stream.stop_key == stop_key != alex.entry().turn_stop_key
    assert stop_key != msg.context["cid"]

    await _press_stop(alex)
    assert alex.ep._streams == {}
    assert msg.context["_turn_scope"].stop_pressed is True      # marked on his turn itself
    alex.sdk.feed(result())
    await alex.finished()                           # the line's turn
    ended = asyncio.ensure_future(alex.finished())
    await until(lambda: ended.done() or len(alex.sdk.last.written) == 2)
    assert len(alex.sdk.last.written) == 1          # nothing of his was written
    assert await ended is msg                       # his turn ended where it waited

    assert said(alex.bot) == []                     # no reply, and no line about a failure
    assert alex.bot.sent == [] and alex.bot.edits == []
    assert notes_of(alex) == ["Ellen left a file for you."]         # no line about the stop
    assert len(alex.sdk.clients) == 1

    # his next message is answered as any is
    await his_turn(home, alex, "and now?", says="It is 42.")
    assert said(alex.bot) == ["It is 42."]
    assert alex.sdk.prompt().endswith("and now?")
    assert len(alex.sdk.last.written) == 2


async def test_a_stopped_message_that_waits_ends_unwritten_whatever_is_pressed_meanwhile(home):
    """The press is marked on the turn itself. Nothing counts the presses
    that come after it or reads a clock: his message ends unwritten when it
    reaches its session, however many other stops were asked meanwhile."""
    import asyncio

    alex = home.alex
    await home.bus.send(note_message(alex.identity, "Ellen left a file for you."))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("Noted."))
    await alex.sdk.read()
    msg = his("what is the total?", alex)
    await home.bus.send(msg)
    await until(lambda: len(alex.ep._streams) == 1
                and session_gate._SESSION_GATES[alex.key][1] == 2)

    await _press_stop(alex)
    # a hundred other presses, none of which finds a turn in a pool
    for n in range(100):
        assert await sdk_client_pool.interrupt_turns(f"another-turn-{n}") == 0

    alex.sdk.feed(result())
    await alex.finished()                           # the line's turn
    ended = asyncio.ensure_future(alex.finished())
    await until(lambda: ended.done() or len(alex.sdk.last.written) == 2)
    assert len(alex.sdk.last.written) == 1          # nothing of his was written
    assert await ended is msg
    assert said(alex.bot) == []


async def test_a_press_for_a_draft_whose_turn_has_ended_stops_no_later_turn(home):
    """A press is acted on only for a draft the channel is writing. A turn's
    end takes its draft off the channel, so a late press marks nothing and
    asks the pool nothing; and the mark is on a turn's own scope, so his next
    turn, even under the same correlation id, is not one Stop was pressed
    on."""
    alex = home.alex
    msg = his("hello", alex)
    await home.bus.send(msg)
    u = await alex.sdk.wrote()
    [draft_id] = alex.ep._streams
    alex.sdk.feed(init(), echo(u), text("hi"), result())
    await alex.finished()

    await _press_stop(alex, draft_id)

    assert msg.context["_turn_scope"].stop_pressed is False
    later = his("and now?", alex)
    later.context["cid"] = msg.context["cid"]
    await home.bus.send(later)
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("It is 42."), result())
    await alex.finished()
    assert later.context["_turn_scope"] is not msg.context["_turn_scope"]
    assert later.context["_turn_scope"].stop_pressed is False
    assert said(alex.bot) == ["hi", "It is 42."]


@pytest.mark.parametrize("pressed", ["while its session connects", "while it is answered",
                                     "after its result was read"])
async def test_the_mark_on_a_turn_that_has_its_session_changes_nothing_later(home, pressed):
    """The mark is read once: where a turn takes its session, before
    anything of it is made. Set on a turn that is past that point, it is
    never read: the turn ends as the press left it (connecting: the pool has
    no turn in flight to stop; answering: interrupted, its words so far
    delivered; its result already read: too late, the reply stands), and his
    next message is answered."""
    import asyncio

    alex = home.alex
    if pressed == "while its session connects":
        alex.sdk.connect_gate = asyncio.Event()
    msg = his("hello", alex)
    await home.bus.send(msg)
    if pressed == "while its session connects":
        await until(lambda: len(alex.sdk.clients) == 1 and len(alex.ep._streams) == 1)
        await _press_stop(alex)
        alex.sdk.connect_gate.set()
        u = await alex.sdk.wrote()
        alex.sdk.feed(init(), echo(u), text("hi"), result())
        reply, interrupts, stopped = "hi", 0, False
    elif pressed == "while it is answered":
        u = await alex.sdk.wrote()
        alex.sdk.feed(init(), echo(u), text("so"))
        await alex.sdk.read()
        alex.sdk.last.on_interrupt = lambda: alex.sdk.feed(text("far"), interrupted_result())
        await _press_stop(alex)
        reply, interrupts, stopped = "so\n\nfar", 1, True
    else:
        u = await alex.sdk.wrote()
        at_the_result, go_on = asyncio.Event(), asyncio.Event()
        tell = alex.entry()._on_fact

        async def held(frame, cost, casa):
            if type(frame).__name__ == "ResultMessage":
                at_the_result.set()
                await go_on.wait()
            await tell(frame, cost, casa)
        alex.entry()._on_fact = held
        alex.sdk.feed(init(), echo(u), text("hi"), result())
        await asyncio.wait_for(at_the_result.wait(), 5.0)
        await _press_stop(alex)
        go_on.set()
        reply, interrupts, stopped = "hi", 0, False
    await alex.finished()

    assert msg.context["_turn_scope"].stop_pressed is True
    assert alex.sdk.last.interrupts == interrupts and alex.entry().stopped is stopped
    assert said(alex.bot) == [reply]
    assert len(alex.sdk.last.written) == 1
    await his_turn(home, alex, "and now?", says="It is 42.")
    assert said(alex.bot) == [reply, "It is 42."]


# --- two turns under one correlation id ------------------------------------------------------
#
# The reports of two jobs started from one request run under that request's
# id, each with a draft of its own. A Stop is for the turn whose draft was
# pressed.

def _two_under_one_id(side):
    first, second = his("the first report", side), his("the second report", side)
    second.context["cid"] = first.context["cid"]
    return first, second


@pytest.mark.parametrize("pressed", ["the first", "the second"])
async def test_stop_on_one_of_two_waiting_turns_under_one_id_ends_that_one(home, pressed):
    alex = home.alex
    await home.bus.send(note_message(alex.identity, "Ellen left a file for you."))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("Noted."))
    await alex.sdk.read()

    # both wait for the session, the first ahead of the second
    first, second = _two_under_one_id(alex)
    await home.bus.send(first)
    await until(lambda: len(alex.ep._streams) == 1
                and session_gate._SESSION_GATES[alex.key][1] == 2)
    [first_draft] = alex.ep._streams
    await home.bus.send(second)
    await until(lambda: len(alex.ep._streams) == 2
                and session_gate._SESSION_GATES[alex.key][1] == 3)
    [second_draft] = [draft for draft in alex.ep._streams if draft != first_draft]
    stopped, other = (first, second) if pressed == "the first" else (second, first)

    await _press_stop(alex, first_draft if stopped is first else second_draft)
    # the press is marked on the scope of the turn whose draft it was
    assert stopped.context["_turn_scope"].stop_pressed is True
    assert other.context["_turn_scope"].stop_pressed is False
    alex.sdk.feed(result())
    assert await alex.finished() not in (first, second)     # the line's turn

    # the other one is written and answered; the stopped one ends where it waited
    u = await alex.sdk.wrote()
    assert alex.sdk.prompt().endswith(str(other.content))
    alex.sdk.feed(init(), echo(u), text("That one is done."), result())
    ended = [await alex.finished(), await alex.finished()]      # in either order
    assert first in ended and second in ended
    assert said(alex.bot) == ["That one is done."]
    assert len(alex.sdk.last.written) == 2


async def test_stop_on_a_waiting_turn_leaves_the_running_one_under_the_same_id(home):
    alex = home.alex
    running, waiting = _two_under_one_id(alex)
    await home.bus.send(running)
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("Working on it."))
    await alex.sdk.read()
    [running_draft] = alex.ep._streams
    await home.bus.send(waiting)
    await until(lambda: len(alex.ep._streams) == 2
                and session_gate._SESSION_GATES[alex.key][1] == 2)
    [waiting_draft] = [draft for draft in alex.ep._streams if draft != running_draft]

    await _press_stop(alex, waiting_draft)
    await settle()
    assert waiting.context["_turn_scope"].stop_pressed is True
    assert running.context["_turn_scope"].stop_pressed is False

    # the reply under way goes on to its end, and the waiting one is never written
    assert alex.sdk.last.interrupts == 0 and alex.entry().stopped is False
    assert list(alex.ep._streams) == [running_draft]
    alex.sdk.feed(text("Done."), result())
    ended = [await alex.finished(), await alex.finished()]      # in either order
    assert running in ended and waiting in ended
    assert said(alex.bot) == ["Working on it.\n\nDone."]
    assert len(alex.sdk.last.written) == 1
