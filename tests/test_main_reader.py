"""The pooled client of a role's main session: one reader follows its message
stream for the client's whole life, and a turn Casa starts gets the frames
that are its own.

A main has turns Casa starts by writing a message and turns the SDK starts by
itself (a colleague's message arrives, a helper finishes). Every turn begins
with an ``init`` frame and ends with a result; a turn is Casa's from the frame
that echoes the uuid of the message Casa wrote.

Each sequence fed below is the order of frames a main's client delivered,
reduced to what Casa reads off a frame; ids are made up, in the shape the SDK
uses.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
from contextvars import ContextVar

import pytest
from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLIConnectionError,
    ProcessError,
    ResultMessage,
    SystemMessage,
    TaskStartedMessage,
    UserMessage,
)
from claude_agent_sdk._internal.transport import Transport

import sdk_client_pool
import sdk_logging
from agent import ResumeDecision
from error_kinds import ApiErrorTurn
from role_tree import MainIdentity, TreeBinding, TreeState
from sdk_client_pool import ManagedSdkClient, SdkClientPool, SdkTurnError, interrupt_turns
from sdk_stream import (
    COMPLETION,
    IN_A_HELPER,
    PEER,
    SID,
    StreamClient,
    echo,
    init,
    interrupted_result,
    notified,
    progress,
    rate_limit,
    result,
    settle,
    started,
    system,
    text,
    tool_result,
    tool_use,
    updated,
    user,
)

test_origin: ContextVar = ContextVar("test_origin", default=None)
test_cid: ContextVar = ContextVar("test_cid", default="-")
test_engagement: ContextVar = ContextVar("test_engagement", default=None)

WAIT = 5.0
KEY = "telegram-v2-00000000000000000000000a"
W1 = "a3f09c2d18e47b560"
W2 = "a7b1e44c0d92f6a35"

IDENTITY = MainIdentity(
    role="finance", role_id="specialist:finance", person=42, chat_id=42,
    bot_id=9000000001, clearance="private", channel_key=KEY, name="finance-42")

#: The record of a turn he started: it carries his marks.
HIS = {"role": "finance", "cid": "c1", "chat_id": "42", "_operator_turn": True}


class Rig:
    """A main's pooled client over a fed stream, with everything it is told
    kept for the test to read."""

    def __init__(self) -> None:
        self.facts: list[tuple] = []          # (frame, cost, casa), as on_fact got them
        self.lost: list[int] = []
        self.seen: list = []                  # what on_message got, in order
        self.costs: list = []                 # the cost forwarded with each result of his
        self.states: list[TreeState] = []
        self.sdks: list[StreamClient] = []
        self._rests = itertools.count(1)
        self._writes: asyncio.Queue = asyncio.Queue()
        self.client: ManagedSdkClient | None = None

    # what a main's client is built with
    def factory(self) -> dict:
        state = TreeState(clock=lambda: 0.0)
        self.states.append(state)
        binding = TreeBinding(identity=IDENTITY, state=state,
                              worker_origin=lambda agent_id: {"cid": "w-" + agent_id})
        return {"tree": binding, "between_turns": self.between_turns,
                "on_fact": self.on_fact, "on_lost": lambda: self.lost.append(1)}

    def between_turns(self) -> dict:
        return {"role": "finance", "chat_id": "42", "cid": f"rest-{next(self._rests)}"}

    async def on_fact(self, frame, cost, casa) -> None:
        self.facts.append((frame, cost, casa))

    def make_sdk(self, options) -> StreamClient:
        self.sdks.append(StreamClient(options, writes=self._writes))
        return self.sdks[-1]

    async def wrote(self) -> str:
        """The uuid of the next line written into the session, by whichever
        client was built for it."""
        return await asyncio.wait_for(self._writes.get(), WAIT)

    @property
    def sdk(self) -> StreamClient:
        return self.sdks[-1]

    @property
    def state(self) -> TreeState:
        return self.states[-1]

    async def open(self) -> "Rig":
        self.client = ManagedSdkClient(
            object(), origin_ctxvar=test_origin, cid_ctxvar=test_cid,
            engagement_ctxvar=test_engagement, make_client=self.make_sdk,
            **self.factory())
        await asyncio.wait_for(self.client.open(), WAIT)
        return self

    async def on_message(self, frame) -> None:
        self.seen.append(frame)
        if isinstance(frame, ResultMessage):
            self.costs.append(sdk_logging.forwarded_turn_cost.get())

    def turn(self, prompt: str = "hello", *, cid: str = "c1",
             origin: dict | None = None, on_message=None) -> asyncio.Task:
        async def run():
            async with self.client.lock:
                return await self.client.run_turn_locked(
                    prompt, origin=dict(origin or HIS), cid=cid,
                    on_message=on_message or self.on_message)
        return asyncio.create_task(run())

    def results(self) -> list[tuple]:
        return [(cost, casa) for frame, cost, casa in self.facts
                if isinstance(frame, ResultMessage)]


@pytest.fixture
async def main():
    """Open mains; each is closed when the test ends."""
    rigs: list[Rig] = []

    async def make() -> Rig:
        rigs.append(Rig())
        return await rigs[-1].open()

    yield make
    for rig in rigs:
        await asyncio.wait_for(rig.client.aclose(), WAIT)


async def done(task: asyncio.Task):
    return await asyncio.wait_for(task, WAIT)


async def his_turn(rig: Rig, *frames, words: str = "ok", total: float | None = None):
    """One plain turn of his from start to end: written at once, echoed in a
    turn of its own. *frames* come between the echo and the answer."""
    task = rig.turn()
    u = await rig.wrote()
    rig.sdk.feed(init(), echo(u), *frames, text(words), result(total=total))
    return await done(task)


# --- a turn of his among turns the SDK starts ---------------------------------------------------

async def test_his_turn_is_the_frames_from_his_echo_to_its_result(main):
    rig = await main()
    # a colleague's message starts a turn; his message arrives while it runs
    rig.sdk.feed(init(), user(origin=PEER))
    await rig.sdk.read()
    task = rig.turn("what is the total?")
    rig.sdk.feed(text("for the colleague"), result(origin=PEER))
    u = await rig.wrote()
    second, his, answer, end = init(), echo(u), text("for him"), result()
    # what his own turn delivers before it echoes his message is not handed on
    rig.sdk.feed(second, system("thinking_tokens"), system("thinking_tokens"), rate_limit(),
                 his, answer, end)
    assert await done(task) == SID
    assert [id(f) for f in rig.seen] == [id(second), id(his), id(answer), id(end)]
    assert rig.client.state == "warm"


async def test_his_message_is_not_written_while_a_turn_runs(main):
    rig = await main()
    rig.sdk.feed(init(), user(origin=PEER), tool_use())
    await rig.sdk.read()
    task = rig.turn("what is the total?")
    await settle()
    assert rig.sdk.written == []                       # a colleague's turn is running
    rig.sdk.feed(tool_result(), text())
    await rig.sdk.read()
    await settle()
    assert rig.sdk.written == []
    rig.sdk.feed(result(origin=PEER))
    u = await rig.wrote()
    # one user line, carrying his words and the uuid its echo is known by
    line, = rig.sdk.written
    assert line["type"] == "user" and line["message"]["content"] == "what is the total?"
    assert line["uuid"] == u and line["parent_tool_use_id"] is None
    rig.sdk.feed(init(), echo(u), text(), result())
    await done(task)


async def test_a_second_completion_keeps_the_main_busy(main):
    # Two helpers end one after the other. The turn the first completion starts is
    # followed at once by the turn that takes up the second: there is no moment
    # between them in which his message could be written.
    rig = await main()
    await his_turn(rig, started(W1), started(W2))
    rig.sdk.feed(updated(W1, "completed"), notified(W1), system("background_tasks_changed"),
                 init(), text(parent=IN_A_HELPER))
    await rig.sdk.read()
    task = rig.turn("and now?")
    rig.sdk.feed(updated(W2, "completed"), notified(W2), system("background_tasks_changed"),
                 text(), result(origin=COMPLETION), init())
    await rig.sdk.read()
    await settle()
    assert len(rig.sdk.written) == 1                   # only his first message
    rig.sdk.feed(tool_use(), tool_result(), text())
    await rig.sdk.read()
    await settle()
    assert len(rig.sdk.written) == 1
    rig.sdk.feed(result(origin=COMPLETION))
    u = await rig.wrote()
    rig.sdk.feed(init(), echo(u), text(), result())
    await done(task)
    assert not rig.client.turn_private


async def test_a_turn_of_the_sdks_that_runs_first_does_not_swallow_his_message(main):
    rig = await main()
    await his_turn(rig, started(W1))
    rig.sdk.feed(updated(W1, "completed"), notified(W1))
    await rig.sdk.read()
    rig.seen.clear()
    task = rig.turn()
    u = await rig.wrote()
    # the completion's turn begins after the write and ends without his echo
    first, second = init(), init()
    his, answer, end = echo(u), text("for him"), result()
    rig.sdk.feed(first, text("about the helper"), result(origin=COMPLETION))
    await rig.sdk.read()
    await settle()
    assert not task.done()
    rig.sdk.feed(second, his, answer, end)
    await done(task)
    assert [id(f) for f in rig.seen] == [id(first), id(second), id(his), id(answer), id(end)]


async def test_a_colleagues_turn_that_fails_first_does_not_fail_his_message(main):
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    first, second = init(), init()
    his, answer, end = echo(u), text("for him"), result()
    rig.sdk.feed(first, tool_use(), user(origin=PEER),
                 text("no", error="authentication_failed"))
    await rig.sdk.read()
    # once a turn is known to be the colleague's, nothing of it is kept
    assert rig.client._pending.held == []
    rig.sdk.feed(tool_result(), result(is_error=True, origin=PEER))
    await rig.sdk.read()
    await settle()
    assert not task.done()
    rig.sdk.feed(second, his, answer, end)
    assert await done(task) == SID
    assert [id(f) for f in rig.seen] == [id(first), id(second), id(his), id(answer), id(end)]
    assert rig.client.state == "warm"


async def test_a_failed_turn_whose_colleague_is_named_only_on_its_result_is_not_his(main):
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    rig.sdk.feed(init(), text("no", error="authentication_failed"),
                 result(is_error=True, origin=COMPLETION))
    await rig.sdk.read()
    await settle()
    assert not task.done()
    rig.sdk.feed(init(), echo(u), text(), result())
    await done(task)


@pytest.mark.parametrize("entered", ["a colleague's message", "a helper's completion"])
async def test_a_failed_turn_that_something_private_entered_is_not_his(main, entered):
    # Nothing on the result says whose turn it was: the frame inside it does.
    rig = await main()
    await his_turn(rig, started(W1))
    task = rig.turn()
    u = await rig.wrote()
    private = (user(origin=PEER) if entered == "a colleague's message"
               else notified(W1))
    rig.sdk.feed(init(), private, text("no", error="authentication_failed"),
                 result(is_error=True))
    await rig.sdk.read()
    await settle()
    assert not task.done()
    rig.sdk.feed(init(), echo(u), text(), result())
    assert await done(task) == SID


async def test_a_fault_in_the_turn_after_a_colleagues_turn_fails_his_turn(main):
    # What made the colleague's turn somebody else's says nothing about the
    # turn after it: a fault there is the answer to his message.
    rig = await main()
    task = rig.turn()
    await rig.wrote()
    rig.sdk.feed(init(), user(origin=PEER), text(), result(origin=PEER))
    await rig.sdk.read()
    await settle()
    assert not task.done()
    rig.sdk.feed(init(), text("no", error="authentication_failed"), result(is_error=True))
    with pytest.raises(ApiErrorTurn):
        await done(task)
    assert [casa for _cost, casa in rig.results()] == [False, True]


async def test_a_failed_turn_that_echoed_another_line_of_casas_is_not_his(main):
    rig = await main()
    other = await rig.client._write("/compact")       # a line of Casa's own before his
    assert await rig.wrote() == other
    task = rig.turn()
    u = await rig.wrote()
    rig.sdk.feed(init(), echo(other), result(is_error=True, num_turns=0))
    await rig.sdk.read()
    await settle()
    assert not task.done()
    rig.sdk.feed(init(), echo(u), text(), result())
    await done(task)


async def test_a_result_with_no_turn_begun_since_his_write_is_not_his(main):
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    rig.sdk.feed(result(is_error=True))                # the end of nothing that began
    await rig.sdk.read()
    await settle()
    assert not task.done()
    assert [casa for _cost, casa in rig.results()] == [False]      # and not told as his
    rig.sdk.feed(init(), echo(u), text(), result())
    assert await done(task) == SID


async def test_a_workers_frames_never_reach_his_reply(main):
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    step = progress(W1)
    rig.sdk.feed(init(), echo(u), started(W1), tool_use(parent=IN_A_HELPER), step,
                 tool_result(parent=IN_A_HELPER), text("from the helper", parent=IN_A_HELPER),
                 user(parent=IN_A_HELPER), text("for him"), result())
    await done(task)
    assert all(getattr(f, "parent_tool_use_id", None) is None for f in rig.seen)
    kinds = [type(f).__name__ for f in rig.seen]
    assert kinds == ["SystemMessage", "UserMessage", "TaskStartedMessage",
                     "TaskProgressMessage", "AssistantMessage", "ResultMessage"]
    assert step in rig.seen


async def test_a_worker_started_during_his_turn_is_recorded(main):
    # A turn of his starts a helper; the helper ends after the turn and its
    # completion starts a turn of the SDK's.
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    rig.sdk.feed(init(sid="session-7"))
    await rig.sdk.read()
    assert rig.client.sid == "session-7"               # known before his echo
    start = started(W1, description="read the note")
    rig.sdk.feed(echo(u), tool_use("Agent"), rate_limit(), system("background_tasks_changed"),
                 start, tool_result(), text(), result(total=0.00139041, sid="session-7"))
    assert await done(task) == "session-7"
    assert set(rig.state.workers) == {W1}
    assert rig.state.workers[W1].description == "read the note"
    assert (start, None, True) in rig.facts
    end = updated(W1, "completed")
    rig.sdk.feed(tool_use(parent=IN_A_HELPER), progress(W1), tool_result(parent=IN_A_HELPER),
                 text(parent=IN_A_HELPER), end, notified(W1),
                 system("background_tasks_changed"), init(sid="session-7"),
                 system("thinking_tokens"), text(), result(total=0.00238221, origin=COMPLETION))
    await rig.sdk.read()
    assert rig.state.workers == {}
    assert (end, None, False) in rig.facts
    # an init, the helper's start, its end (once: at the update, not again at the
    # notification), an init and a result, each told as it was read
    told = [(type(f).__name__, casa) for f, _cost, casa in rig.facts]
    assert told == [("SystemMessage", False), ("TaskStartedMessage", True),
                    ("ResultMessage", True), ("TaskUpdatedMessage", False),
                    ("SystemMessage", False), ("ResultMessage", False)]


async def test_a_shell_command_in_the_background_is_no_workers_fact(main):
    rig = await main()
    await his_turn(rig, started("b7k2m9x1q", "local_bash"), notified("b7k2m9x1q"))
    assert not any(isinstance(f, TaskStartedMessage) for f, _c, _casa in rig.facts)
    assert rig.state.workers == {}


# --- whose turn it is, and what it shares -------------------------------------------------------

async def test_a_plain_turn_of_his_is_not_private(main):
    # A conversation is compacted just before his message: the compaction's own
    # turn ends with a result of no turns, and his turn follows it.
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    rig.sdk.feed(system("status"), system("status"), init(), system("compact_boundary"),
                 user(), user(), user(uuid="6d0f4c1e-0000-4000-8000-00000000c0de"),
                 result(num_turns=0, total=0.0007606, stop_reason=None),
                 init(), echo(u), text("the word"), result(total=0.0010651))
    await done(task)
    assert rig.client.turn_private is False
    assert [type(f).__name__ for f in rig.seen] == [
        "SystemMessage", "SystemMessage", "UserMessage", "AssistantMessage", "ResultMessage"]


async def test_a_completion_absorbed_into_his_turn_marks_it_private(main):
    rig = await main()
    await his_turn(rig, started(W1))
    assert rig.client.turn_private is False
    task = rig.turn()
    u = await rig.wrote()
    # the helper's terminal update comes first, then its notification, both inside
    # his turn
    rig.sdk.feed(init(), echo(u), text(parent=IN_A_HELPER), updated(W1, "completed"),
                 notified(W1), system("background_tasks_changed"), text(), result())
    await done(task)
    assert rig.client.turn_private is True


async def test_a_completion_just_before_his_turn_marks_it_private(main):
    rig = await main()
    await his_turn(rig, started(W1))
    rig.sdk.feed(updated(W1, "completed"), notified(W1), system("background_tasks_changed"))
    await rig.sdk.read()
    assert rig.state.quiet                             # a notification starts no turn by itself
    task = rig.turn()
    u = await rig.wrote()
    rig.sdk.feed(init(), echo(u), text(), result())
    await done(task)
    assert rig.client.turn_private is True
    # the mark falls with that result: his next turn is his alone
    await his_turn(rig)
    assert rig.client.turn_private is False


async def test_his_turn_sharing_a_turn_with_a_colleagues_message_is_private(main):
    # A colleague's message and his are taken up by one turn, with one answer.
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    begin, his = init(), echo(u)
    tail = [system("thinking_tokens"), system("thinking_tokens"), text(""),
            text("for both"), result(origin=PEER)]
    rig.sdk.feed(begin, user(origin=PEER), tool_use(), rate_limit(), tool_result(), his, *tail)
    await done(task)
    assert rig.client.turn_private is True
    # what the turn held before his echo is not his
    assert [id(f) for f in rig.seen] == [id(begin), id(his), *(id(f) for f in tail)]


async def test_his_message_taken_up_by_a_second_completions_turn_is_private(main):
    rig = await main()
    await his_turn(rig, started(W1), started(W2))
    rig.sdk.feed(updated(W1, "completed"), notified(W1), system("background_tasks_changed"),
                 init(), text(parent=IN_A_HELPER))
    await rig.sdk.read()
    task = rig.turn()
    rig.sdk.feed(updated(W2, "completed"), notified(W2), system("background_tasks_changed"),
                 text(""), text(), result(origin=COMPLETION))
    u = await rig.wrote()
    # the turn that takes up the second completion has no frame of its own that
    # says so: only its result names what started it
    rig.sdk.feed(init(), echo(u), tool_use(), tool_result())
    await rig.sdk.read()
    assert rig.state.private is False
    rig.sdk.feed(text(), result(origin=COMPLETION))
    await done(task)
    assert rig.client.turn_private is True


# --- the record a call runs under --------------------------------------------------------------

async def test_between_turns_the_record_is_the_identitys(main):
    rig = await main()
    holder = rig.client.origin_holder
    assert holder == {"role": "finance", "chat_id": "42", "cid": "rest-1"}
    assert str(rig.client.cid_box) == "rest-1"
    await his_turn(rig)
    assert rig.client.origin_holder is holder          # the same object, refilled
    assert "_operator_turn" not in holder
    assert holder["cid"].startswith("rest-") and str(rig.client.cid_box) == holder["cid"]


async def test_a_turn_the_sdk_starts_gets_a_fresh_record(main):
    rig = await main()
    at_rest = dict(rig.client.origin_holder)
    rig.sdk.feed(init(), user(origin=PEER))
    await rig.sdk.read()
    first = dict(rig.client.origin_holder)
    rig.sdk.feed(text(), result(origin=PEER), init(), user(origin=PEER))
    await rig.sdk.read()
    second = dict(rig.client.origin_holder)
    # two colleagues' turns do not share one record
    assert len({at_rest["cid"], first["cid"], second["cid"]}) == 3
    assert str(rig.client.cid_box) == second["cid"]
    assert "_operator_turn" not in first and "_operator_turn" not in second


async def test_his_marks_are_not_ambient_before_his_message_is_taken_up(main):
    rig = await main()
    holder = rig.client.origin_holder
    task = rig.turn()
    u = await rig.wrote()
    assert "_operator_turn" not in holder              # written, not taken up
    rig.sdk.feed(init(), user(origin=PEER), tool_use())
    await rig.sdk.read()
    assert "_operator_turn" not in holder              # a call here is the colleague's
    assert str(rig.client.cid_box) != "c1"
    rig.sdk.feed(tool_result(), echo(u))
    await rig.sdk.read()
    assert holder == HIS and str(rig.client.cid_box) == "c1"
    assert rig.state.turn == "casa"
    rig.sdk.feed(text(), result(origin=PEER))
    await done(task)
    assert "_operator_turn" not in holder
    assert str(rig.client.cid_box) == holder["cid"] != "c1"


async def test_a_record_that_cannot_be_built_leaves_none_of_his_marks(main):
    rig = await main()
    await his_turn(rig)

    def broken():
        raise RuntimeError("no record")
    rig.client._between_turns = broken
    task = rig.turn()
    u = await rig.wrote()
    rig.sdk.feed(init(), echo(u), text(), result())
    await done(task)
    assert rig.client.origin_holder == {}
    # and the reader goes on: the next turn of the SDK's is read
    rig.sdk.feed(init(), result(origin=PEER))
    await rig.sdk.read()
    assert rig.state.quiet


# --- cost ---------------------------------------------------------------------------------------

async def test_each_result_is_costed_once(main):
    # A turn of his, a turn a completion starts, a turn of his: the session's
    # running total is on each result.
    rig = await main()
    await his_turn(rig, started(W1), total=0.00034702)
    rig.sdk.feed(updated(W1, "completed"), notified(W1), init(), text(),
                 result(total=0.00056974, origin=COMPLETION))
    await rig.sdk.read()
    await his_turn(rig, total=0.00097064)
    costs = [cost for cost, _casa in rig.results()]
    assert costs == pytest.approx([0.00034702, 0.00022272, 0.0004009])
    assert sum(costs) == pytest.approx(0.00097064)
    assert [casa for _cost, casa in rig.results()] == [True, False, True]
    # his two turns were handed the same figures the facts carried
    assert rig.costs == pytest.approx([0.00034702, 0.0004009])
    assert rig.client.cost_total == pytest.approx(0.00097064)


async def test_a_fact_handler_that_fails_does_not_stop_the_reader(main):
    rig = await main()

    async def broken(frame, cost, casa):
        raise RuntimeError("bookkeeping failed")
    rig.client._on_fact = broken
    assert await his_turn(rig) == SID


# --- Stop ---------------------------------------------------------------------------------------

async def test_stop_while_his_message_waits_cancels_it_unwritten(main):
    rig = await main()
    rig.sdk.feed(init(), user(origin=PEER))
    await rig.sdk.read()
    task = rig.turn()
    await settle()
    assert await rig.client.interrupt_turn() is True
    assert await done(task) == SID
    assert rig.client.stopped and rig.seen == []
    assert rig.sdk.written == [] and rig.sdk.interrupts == 0
    # the colleague's turn runs on, and the client serves his next message
    assert rig.state.turn == "sdk" and rig.client.state == "warm"
    rig.sdk.feed(text(), result(origin=PEER))
    assert await his_turn(rig) == SID
    assert rig.client.stopped is False


async def test_stop_between_write_and_echo_interrupts_at_the_echo(main):
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    # a colleague's turn got in first: Stop must not reach it
    rig.sdk.feed(init(), user(origin=PEER))
    await rig.sdk.read()
    assert await rig.client.interrupt_turn() is True
    rig.sdk.feed(text(), result(origin=PEER))
    await rig.sdk.read()
    await settle()
    assert rig.sdk.interrupts == 0 and not task.done()
    rig.sdk.on_interrupt = lambda: rig.sdk.feed(text("so far"), interrupted_result())
    rig.sdk.feed(init(), echo(u))
    await asyncio.wait_for(rig.sdk.interrupted.wait(), WAIT)
    assert await done(task) == SID
    assert rig.sdk.interrupts == 1
    assert rig.client.stopped and rig.client.state == "warm"


async def test_stop_in_his_turn_interrupts_as_today(main):
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    rig.sdk.feed(init(), echo(u), text("so"))
    await rig.sdk.read()
    rig.sdk.on_interrupt = lambda: rig.sdk.feed(text("so far"), interrupted_result())
    assert await rig.client.interrupt_turn() is True
    assert await done(task) == SID
    assert rig.sdk.interrupts == 1
    assert rig.client.stopped and rig.client.state == "warm"
    # a stop that comes after the result is refused
    assert await rig.client.interrupt_turn() is False
    assert rig.sdk.interrupts == 1


async def test_a_stop_after_his_result_was_read_interrupts_nothing(main):
    # His result has been read and is being told; the turn that is running, if
    # any, is no longer his.
    rig = await main()
    at_the_result, go_on = asyncio.Event(), asyncio.Event()

    async def slow(frame, cost, casa):
        if isinstance(frame, ResultMessage):
            at_the_result.set()
            await go_on.wait()
    rig.client._on_fact = slow
    task = rig.turn()
    u = await rig.wrote()
    rig.sdk.feed(init(), echo(u), text(), result())
    await asyncio.wait_for(at_the_result.wait(), WAIT)
    assert rig.state.turn is None
    assert await rig.client.interrupt_turn() is False
    assert rig.sdk.interrupts == 0 and rig.client.stopped is False
    go_on.set()
    assert await done(task) == SID


async def test_a_stop_that_cannot_be_delivered_is_withdrawn(main):
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    rig.sdk.feed(init(), echo(u))
    await rig.sdk.read()
    rig.sdk.interrupt_error = RuntimeError("transport gone")
    assert await rig.client.interrupt_turn() is False
    assert rig.client.stopped is False
    rig.sdk.feed(text(), result())
    await done(task)


async def test_no_turn_no_stop(main):
    rig = await main()
    assert await rig.client.interrupt_turn() is False
    rig.sdk.feed(init(), user(origin=PEER))            # a turn of the SDK's is not his
    await rig.sdk.read()
    assert await rig.client.interrupt_turn() is False
    assert rig.sdk.interrupts == 0


# --- a cancelled turn ---------------------------------------------------------------------------

async def test_a_cancelled_turn_of_a_main_is_drained_by_the_one_reader(main):
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    rig.sdk.feed(init(), echo(u), text("so"))
    await rig.sdk.read()
    rig.sdk.on_interrupt = lambda: rig.sdk.feed(text("so far"),
                                                interrupted_result(total=0.0002))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await done(task)
    assert rig.sdk.interrupts == 1
    assert rig.sdk.response_reads == 0 and rig.sdk.stream_reads == 1
    assert rig.client.state == "warm"
    # the next turn is not handed the cancelled one's frames
    rig.seen.clear()
    await his_turn(rig, words="fresh", total=0.0005)
    assert [type(f).__name__ for f in rig.seen] == [
        "SystemMessage", "UserMessage", "AssistantMessage", "ResultMessage"]
    assert rig.seen[2].content[0].text == "fresh"
    assert rig.costs == pytest.approx([0.0003])


def _logging_as_a_turn_does(rig: Rig):
    """What a turn hands the client as ``on_message``: its result is logged
    as the turn's end, with the cost the client forwards."""
    async def on_message(frame) -> None:
        await rig.on_message(frame)
        if isinstance(frame, ResultMessage):
            sdk_logging.log_turn_done(frame, started_ms=0.0)
    return on_message


def _costs_logged(caplog) -> list[str]:
    """The cost on each line that logs a turn's end, in order."""
    return [r.getMessage().split("cost_usd=")[1].split()[0] for r in caplog.records
            if r.name == "sdk" and r.getMessage().startswith("turn_done ")]


async def test_the_result_read_out_for_a_cancelled_turn_is_logged_with_its_cost(main, caplog):
    rig = await main()
    with caplog.at_level(logging.INFO, logger="sdk"):
        await his_turn(rig, total=0.0001)       # logged by nobody here: 0.0001 of the total
        task = rig.turn(on_message=_logging_as_a_turn_does(rig))
        u = await rig.wrote()
        rig.sdk.feed(init(), echo(u), text("so"))
        await rig.sdk.read()
        rig.sdk.on_interrupt = lambda: rig.sdk.feed(text("so far"),
                                                    interrupted_result(total=0.0003))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await done(task)
        # the cancelled turn never saw its result: the read-out logged it, once,
        # with that turn's own cost
        assert _costs_logged(caplog) == ["0.0002"]

        task = rig.turn(on_message=_logging_as_a_turn_does(rig))
        u = await rig.wrote()
        rig.sdk.feed(init(), echo(u), text("fresh"), result(total=0.0007))
        await done(task)
    # the next turn's line carries its own cost and nothing of the cancelled one
    assert _costs_logged(caplog) == ["0.0002", "0.0004"]


async def test_a_turn_cancelled_after_its_result_was_taken_is_logged_once(main, caplog):
    rig = await main()
    logged, go_on = asyncio.Event(), asyncio.Event()
    logging_on_message = _logging_as_a_turn_does(rig)

    async def held_at_the_result(frame) -> None:
        await logging_on_message(frame)
        if isinstance(frame, ResultMessage):
            logged.set()
            await go_on.wait()

    with caplog.at_level(logging.INFO, logger="sdk"):
        task = rig.turn(on_message=held_at_the_result)
        u = await rig.wrote()
        rig.sdk.feed(init(), echo(u), text(), result(total=0.0002))
        await asyncio.wait_for(logged.wait(), WAIT)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await done(task)
    assert _costs_logged(caplog) == ["0.0002"]
    assert rig.sdk.interrupts == 0 and rig.client.state == "warm"


async def test_a_turn_cancelled_before_its_message_is_written_has_nothing_to_undo(main):
    rig = await main()
    rig.sdk.feed(init(), user(origin=PEER))
    await rig.sdk.read()
    task = rig.turn()
    await settle()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await done(task)
    assert rig.sdk.written == [] and rig.sdk.interrupts == 0
    assert rig.client.state == "warm" and rig.state.turn == "sdk"


async def test_a_turn_cancelled_between_write_and_echo_waits_for_the_echo(main):
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    task.cancel()
    await settle()
    assert rig.sdk.interrupts == 0 and not task.done()     # nothing of his to interrupt yet
    rig.sdk.on_interrupt = lambda: rig.sdk.feed(interrupted_result())
    rig.sdk.feed(init(), echo(u))
    with pytest.raises(asyncio.CancelledError):
        await done(task)
    assert rig.sdk.interrupts == 1 and rig.client.state == "warm"
    assert await his_turn(rig) == SID


def test_the_bounds_of_a_cancelled_turns_cleanup():
    # the echo of a message already written, the interrupt, the rest of the turn
    assert (sdk_client_pool._ECHO_WAIT_S, sdk_client_pool._INTERRUPT_WAIT_S,
            sdk_client_pool._DRAIN_WAIT_S) == (5.0, 2.0, 5.0)


@pytest.mark.parametrize("bound", ["_ECHO_WAIT_S", "_INTERRUPT_WAIT_S", "_DRAIN_WAIT_S"])
async def test_a_cancelled_turn_that_cannot_be_drained_in_time_loses_its_client(
        main, monkeypatch, bound):
    monkeypatch.setattr(sdk_client_pool, bound, 0.01)
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    if bound != "_ECHO_WAIT_S":
        rig.sdk.feed(init(), echo(u))
        await rig.sdk.read()
    if bound == "_INTERRUPT_WAIT_S":
        never = asyncio.Event()

        async def hang():
            await never.wait()
        rig.sdk.interrupt = hang
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await done(task)
    assert rig.client.state == "invalid" and rig.sdk.disconnects == 1
    assert rig.sdk.response_reads == 0


# --- a turn that ends without his echo ----------------------------------------------------------

def _pool(rig: Rig, **registry) -> tuple[SdkClientPool, "_Registry"]:
    reg = _Registry(registry)
    pool = SdkClientPool(
        reg, decide=_decide, origin_ctxvar=test_origin, cid_ctxvar=test_cid,
        engagement_ctxvar=test_engagement, make_client=rig.make_sdk)
    return pool, reg


class _Registry:
    def __init__(self, data: dict) -> None:
        self.data = data
        self.touched: list[str] = []

    def get(self, key):
        return self.data.get(key)

    def generation(self, key):
        return None

    async def touch(self, key) -> None:
        self.touched.append(key)


def _decide(channel, entry, now):
    if entry and entry.get("sdk_session_id"):
        return ResumeDecision("resume", entry["sdk_session_id"], None, "fresh")
    return ResumeDecision("new", None, None, "missing")


async def _options(is_fresh, resume_sid):
    return {"resume": resume_sid}


@pytest.fixture
async def pooled():
    """A pool whose clients are fed streams; closed when the test ends."""
    made: list[SdkClientPool] = []

    def make(rig: Rig, **registry):
        pool, reg = _pool(rig, **registry)
        made.append(pool)
        return pool, reg

    yield make
    for pool in made:
        await asyncio.wait_for(pool.aclose(drain_timeout=1.0), WAIT)


def _pool_turn(pool: SdkClientPool, rig: Rig, *, main: bool = True, cid: str = "c1",
               published: list | None = None) -> asyncio.Task:
    async def on_success(sid):
        if published is not None:
            published.append(sid)
    return asyncio.create_task(pool.turn(
        channel_key=KEY, channel="telegram", prompt="hello", origin=dict(HIS), cid=cid,
        build_options=_options, on_message=rig.on_message, on_success=on_success,
        tree_factory=rig.factory if main else None))


async def _pooled_turn_of_his(pool, rig, *frames, **kw):
    task = _pool_turn(pool, rig, **kw)
    u = await rig.wrote()
    rig.sdk.feed(init(), echo(u), *frames, text(), result())
    return await done(task)


async def test_a_fault_before_his_message_is_taken_up_fails_his_turn(pooled):
    # The session answers his message with a fault and no echo: an init, an
    # assistant frame marked as an API error, an error result.
    rig = Rig()
    pool, _reg = pooled(rig)
    published: list = []
    task = _pool_turn(pool, rig, published=published)
    await rig.wrote()
    begin = init()
    fault = text("not logged in", error="authentication_failed", stop_reason="stop_sequence")
    end = result(is_error=True, total=0.0, stop_reason="stop_sequence",
                 terminal_reason="api_error")
    rig.sdk.feed(begin, fault, end)
    with pytest.raises(ApiErrorTurn):
        await done(task)
    assert published == []                             # a failed turn publishes no session
    assert [id(f) for f in rig.seen] == [id(begin), id(fault), id(end)]
    assert rig.results() == [(0.0, True)]              # counted once, as the turn's own
    assert rig.costs == [0.0]
    assert pool.stats()["entries"] == 0 and rig.sdk.disconnects == 1
    assert rig.lost == []


async def test_a_fault_in_the_turn_after_a_compaction_fails_his_turn(main):
    rig = await main()
    task = rig.turn()
    await rig.wrote()
    rig.sdk.feed(system("status"), system("status"), init(), system("compact_boundary"),
                 user(), user(), user(uuid="6d0f4c1e-0000-4000-8000-00000000c0de"),
                 result(num_turns=0, total=0.0007, stop_reason=None))
    await rig.sdk.read()
    await settle()
    assert not task.done()                             # the compaction's turn is not his
    rig.sdk.feed(init(), text("no", error="authentication_failed"),
                 result(is_error=True, total=0.0007))
    with pytest.raises(ApiErrorTurn):
        await done(task)
    assert rig.results() == [(pytest.approx(0.0007), False), (pytest.approx(0.0), True)]
    assert len(rig.costs) == 1
    assert rig.client.state == "invalid"


@pytest.mark.parametrize("carrier", ["an assistant frame", "the result's stop reason"])
async def test_a_fault_before_his_echo_fails_his_turn_whatever_the_results_error_flag(
        main, carrier):
    # The fault a turn carries is what ends it, as for any turn; the result of
    # such a turn does not always say it is an error.
    rig = await main()
    task = rig.turn()
    await rig.wrote()
    if carrier == "an assistant frame":
        rig.sdk.feed(init(), text("no", error="authentication_failed"),
                     result(is_error=False, total=0.0002))
    else:
        rig.sdk.feed(init(), text("declined"),
                     result(is_error=False, total=0.0002, stop_reason="refusal"))
    with pytest.raises(ApiErrorTurn):
        await done(task)
    assert not rig.client.lock.locked()
    assert rig.results() == [(pytest.approx(0.0002), True)]        # costed once, as his
    assert rig.costs == [pytest.approx(0.0002)]
    assert rig.client.state == "invalid"


async def test_a_fault_in_a_turn_that_became_a_colleagues_says_nothing_about_the_next(main):
    rig = await main()
    task = rig.turn()
    u = await rig.wrote()
    first, second, third = init(), init(), init()
    his, answer, end = echo(u), text("for him"), result()
    # a fault frame, then a colleague's message: the turn is the colleague's
    rig.sdk.feed(first, text("no", error="server_error"), user(origin=PEER), result())
    # the next turn ends well with no echo and no fault: nobody's, dropped
    rig.sdk.feed(second, text("about something else"), result())
    await rig.sdk.read()
    await settle()
    assert not task.done()
    rig.sdk.feed(third, his, answer, end)
    assert await done(task) == SID
    assert [id(f) for f in rig.seen] == [
        id(first), id(second), id(third), id(his), id(answer), id(end)]


async def test_a_failed_turn_without_a_fault_frame_ends_as_an_error_result_does_today(main):
    rig = await main()
    task = rig.turn()
    await rig.wrote()
    rig.sdk.feed(init(), result(is_error=True, words="API Error: 529 overloaded_error"))
    with pytest.raises(SdkTurnError):
        await done(task)
    assert rig.client.state == "invalid"


async def test_a_resumed_process_that_dies_after_its_init_keeps_the_conversation(pooled):
    # What decides whether a resumed conversation is discarded after its process
    # died is whether the attempt received anything: the message handler's own
    # mark, set at the first frame it is handed.
    from agent import Agent
    rig = Rig()
    pool, _reg = pooled(rig, **{KEY: {"sdk_session_id": SID}})
    on_message, attempt = Agent.__new__(Agent)._make_on_message(None)
    task = asyncio.create_task(pool.turn(
        channel_key=KEY, channel="telegram", prompt="hello", origin=dict(HIS), cid="c1",
        build_options=_options, on_message=on_message, tree_factory=rig.factory))
    await rig.wrote()
    assert rig.sdk.options == {"resume": SID} and attempt["received"] is False
    rig.sdk.feed(init())
    rig.sdk.end(ProcessError("Command failed", exit_code=1))
    with pytest.raises(ProcessError):
        await done(task)
    assert attempt["received"] is True and attempt["session_id"] == SID
    assert rig.lost == []                              # his own turn: nobody is asked to carry on


STAGES = ["not written", "written", "taken up"]


async def _at_stage(rig: Rig, stage: str) -> asyncio.Task:
    before = len(rig.sdk.written)
    if stage == "not written":
        rig.sdk.feed(init(), user(origin=PEER))
        await rig.sdk.read()
    task = rig.turn()
    if stage == "not written":
        await settle()
        assert len(rig.sdk.written) == before
        return task
    u = await rig.wrote()
    if stage == "taken up":
        rig.sdk.feed(init(), echo(u), text("so"))
        await rig.sdk.read()
    return task


@pytest.mark.parametrize("stage", STAGES)
async def test_a_turn_waiting_when_the_stream_ends_fails_and_does_not_hang(main, stage):
    rig = await main()
    task = await _at_stage(rig, stage)
    rig.sdk.end()
    with pytest.raises(CLIConnectionError):
        await done(task)
    assert rig.client.state == "invalid" and rig.sdk.disconnects == 1
    # only the colleague's turn that kept his message waiting was cut off; a
    # turn of his own that dies is reported to him and to nobody else
    assert rig.lost == ([1] if stage == "not written" else [])


@pytest.mark.parametrize("stage", ["not written", "written"])
async def test_a_process_that_dies_under_a_message_that_only_waits_fails_it_as_a_lost_connection(
        main, stage):
    # The process had been serving the conversation, and nothing of this turn
    # had come back from it: a connection that was lost, which is tried again,
    # and not a conversation that would not resume.
    rig = await main()
    await his_turn(rig)
    rig.seen.clear()
    task = await _at_stage(rig, stage)
    died = ProcessError("Command failed", exit_code=-9)
    rig.sdk.end(died)
    with pytest.raises(CLIConnectionError) as raised:
        await done(task)
    assert raised.value.__cause__ is died
    assert rig.seen == [] and rig.client.state == "invalid"


async def test_a_process_that_never_delivered_a_frame_fails_the_turn_with_what_the_stream_raised(
        main):
    # A process that dies before its first frame may be a conversation that would
    # not resume: the turn gets what the stream raised, unchanged.
    rig = await main()
    task = await _at_stage(rig, "written")
    died = ProcessError("Command failed", exit_code=1)
    rig.sdk.end(died)
    with pytest.raises(ProcessError) as raised:
        await done(task)
    assert raised.value is died
    assert rig.client.state == "invalid"


@pytest.mark.parametrize("reached", ["the init of a turn", "his echo"])
@pytest.mark.parametrize("warm", [True, False])
async def test_a_process_that_dies_after_a_frame_reached_the_turn_fails_it_with_what_it_raised(
        main, reached, warm):
    rig = await main()
    if warm:
        await his_turn(rig)
        rig.seen.clear()
    task = rig.turn()
    u = await rig.wrote()
    rig.sdk.feed(init(), *([echo(u), text("so")] if reached == "his echo" else []))
    await rig.sdk.read()
    died = ProcessError("Command failed", exit_code=1)
    rig.sdk.end(died)
    with pytest.raises(ProcessError) as raised:
        await done(task)
    assert raised.value is died and rig.seen != []
    assert rig.client.state == "invalid"
    assert rig.lost == []                              # his own turn, no helper alive


async def test_a_turn_of_his_own_that_dies_before_its_echo_is_not_a_loss(main):
    # Written, the init of the turn that answers it read, no echo yet, no helper
    # alive: what died is his own turn, and it is reported to him as any failed
    # turn is. Nobody else is owed anything.
    rig = await main()
    await his_turn(rig)
    task = rig.turn()
    await rig.wrote()
    rig.sdk.feed(init())
    await rig.sdk.read()
    assert rig.state.turn == "sdk" and rig.state.workers == {}
    rig.sdk.end(ProcessError("Command failed", exit_code=1))
    with pytest.raises(ProcessError):
        await done(task)
    assert rig.lost == []


async def test_a_completions_turn_that_dies_before_his_echo_is_a_loss(main):
    # Written; then a helper's completion arrives between turns, before the
    # init of the turn that takes it up. That turn is the completion's, not his
    # own in the making: it died with the process, and the loss is reported.
    # His message fails as it does when his own turn dies.
    rig = await main()
    await his_turn(rig, started(W1))
    task = rig.turn()
    await rig.wrote()
    rig.sdk.feed(updated(W1, "completed"), notified(W1), init())
    await rig.sdk.read()
    assert rig.state.turn == "sdk" and rig.state.private and rig.state.workers == {}
    rig.sdk.end(ProcessError("Command failed", exit_code=1))
    with pytest.raises(ProcessError):
        await done(task)
    assert rig.lost == [1]


async def test_a_colleagues_turn_that_dies_after_his_write_is_a_loss(main):
    rig = await main()
    task = rig.turn()
    await rig.wrote()
    rig.sdk.feed(init(), user(origin=PEER), tool_use())    # the turn is the colleague's
    await rig.sdk.read()
    rig.sdk.end()
    with pytest.raises(CLIConnectionError):
        await done(task)
    assert rig.lost == [1]


@pytest.mark.parametrize("stage", STAGES)
async def test_a_turn_waiting_when_its_client_is_closed_fails_and_does_not_hang(main, stage):
    rig = await main()
    task = await _at_stage(rig, stage)
    await asyncio.wait_for(rig.client.aclose(), WAIT)   # from outside the turn
    with pytest.raises(CLIConnectionError):
        await done(task)
    assert rig.sdk.disconnects == 1


async def test_a_message_that_cannot_be_written_fails_its_turn(main):
    rig = await main()
    rig.sdk.query_error = CLIConnectionError("not connected")
    with pytest.raises(CLIConnectionError):
        await done(rig.turn())
    assert rig.client.state == "invalid"


# --- the reader's own life ----------------------------------------------------------------------

async def test_a_client_that_is_not_a_main_has_no_reader():
    sdk: list[StreamClient] = []
    client = ManagedSdkClient(
        object(), origin_ctxvar=test_origin, cid_ctxvar=test_cid,
        engagement_ctxvar=test_engagement,
        make_client=lambda options: sdk.append(StreamClient(options)) or sdk[-1])
    await client.open()
    await settle()
    assert client.is_main is False and client._reader is None
    assert sdk[0].stream_reads == 0 and client.origin_holder == {}
    await client.aclose()


async def test_closing_stops_the_reader_before_the_transport_is_cut(main):
    rig = await main()
    reader = rig.client._reader
    assert reader is not None and not reader.done()
    at_the_cut: list[bool] = []

    async def disconnect():
        at_the_cut.append(reader.done())
        rig.sdk.disconnects += 1
    rig.sdk.disconnect = disconnect
    await asyncio.wait_for(rig.client.aclose(), WAIT)
    assert at_the_cut == [True]
    assert rig.client.state == "closed"


async def test_the_reader_runs_bound_to_the_session(main):
    # What the reader tells is told in the session's own context: the record
    # holder, the cid box and the tree a hook of that session would find.
    from role_tree import tree_var
    rig = await main()
    bound: list[tuple] = []

    async def note(frame, cost, casa):
        bound.append((test_origin.get(), test_cid.get(), tree_var.get()))
    rig.client._on_fact = note
    rig.sdk.feed(init())
    await rig.sdk.read()
    holder, box, tree = bound[0]
    assert holder is rig.client.origin_holder and box is rig.client.cid_box
    assert tree is rig.client._tree and tree.state is rig.state
    assert tree_var.get() is None and test_origin.get() is None    # and nowhere else


async def test_a_stream_that_ends_as_his_turn_finishes_leaves_no_warm_client(main):
    rig = await main()
    at_the_result, go_on = asyncio.Event(), asyncio.Event()

    async def slow(frame):
        if isinstance(frame, ResultMessage):
            at_the_result.set()
            await go_on.wait()
    task = rig.turn(on_message=slow)
    u = await rig.wrote()
    rig.sdk.feed(init(), echo(u), text(), result())
    rig.sdk.end()
    await asyncio.wait_for(at_the_result.wait(), WAIT)
    await rig.sdk.read()
    # his turn has its result: a stop comes too late, and nothing is interrupted
    assert await rig.client.interrupt_turn() is False and rig.sdk.interrupts == 0
    go_on.set()
    assert await done(task) == SID                     # the turn itself succeeded
    assert rig.client.state == "invalid" and rig.sdk.disconnects == 1


async def test_the_transport_is_not_cut_while_the_reader_is_still_stopping(main):
    # A reader that needs time to stop (it was telling a fact) is waited for:
    # the cut comes after it, not beside it.
    rig = await main()
    reader = rig.client._reader
    telling, stopping, let_go = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_to_stop(frame, cost, casa):
        telling.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopping.set()
            await let_go.wait()
    rig.client._on_fact = slow_to_stop
    rig.sdk.feed(init())
    await asyncio.wait_for(telling.wait(), WAIT)
    closing = asyncio.create_task(rig.client.aclose())
    await asyncio.wait_for(stopping.wait(), WAIT)
    await settle()
    assert rig.sdk.disconnects == 0 and not reader.done() and not closing.done()
    let_go.set()
    await asyncio.wait_for(closing, WAIT)
    assert reader.done() and rig.sdk.disconnects == 1


async def test_a_frame_the_reader_cannot_take_in_fails_the_turn_instead_of_stranding_it(main):
    rig = await main()
    task = rig.turn()
    await rig.wrote()

    def unreadable(frame):
        raise RuntimeError("unreadable frame")
    rig.state.observe = unreadable
    rig.sdk.feed(init())
    with pytest.raises(RuntimeError):
        await done(task)
    assert rig.client.state == "invalid" and rig.sdk.disconnects == 1


async def test_a_fact_handler_may_close_the_client_it_is_told_by(main):
    rig = await main()
    closed = asyncio.Event()

    async def close_it(frame, cost, casa):
        await rig.client.aclose()
        closed.set()
    rig.client._on_fact = close_it
    rig.sdk.feed(init())
    await asyncio.wait_for(closed.wait(), WAIT)
    assert rig.client.state == "closed" and rig.sdk.disconnects == 1


async def test_a_stream_that_ends_between_turns_leaves_no_warm_client(main):
    rig = await main()
    await his_turn(rig)
    rig.sdk.end()
    await rig.sdk.read()
    await settle()
    assert rig.client.state == "closed" and rig.sdk.disconnects == 1
    assert rig.client.cut_settled                      # nothing is left to cut
    assert rig.lost == []


async def test_a_main_whose_stream_ended_is_replaced_at_its_next_turn(pooled, caplog):
    rig = Rig()
    pool, reg = pooled(rig)
    await _pooled_turn_of_his(pool, rig)
    reg.data[KEY] = {"sdk_session_id": SID}
    dead = pool._entries[KEY]
    rig.sdk.end(ProcessError("Command failed", exit_code=1))
    await rig.sdk.read()
    await settle()
    assert rig.sdks[0].disconnects == 1 and dead.state == "closed"
    assert await _pooled_turn_of_his(pool, rig) is not None
    assert len(rig.sdks) == 2 and rig.sdks[1].options == {"resume": SID}
    # the dead client was closed, not only set aside: the pool owes it nothing
    assert dead not in pool._opened and pool._entries[KEY] is not dead
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="sdk_client_pool"):
        await asyncio.wait_for(pool.aclose(drain_timeout=1.0), WAIT)
    assert [r.getMessage() for r in caplog.records] == []
    assert rig.sdks[0].disconnects == 1 and rig.sdks[1].disconnects == 1


async def test_a_turn_of_the_sdks_keeps_nothing(main):
    # Days of colleagues' turns with nobody waiting: nothing is collected.
    rig = await main()
    for _ in range(200):
        rig.sdk.feed(init(), user(origin=PEER), tool_use(), tool_result(), text(),
                     result(origin=PEER))
    await rig.sdk.read()
    assert rig.client._pending is None and rig.client._written == set()
    assert rig.seen == []
    assert await his_turn(rig) == SID
    assert len(rig.seen) == 4


# --- losing a client that has work in flight ---------------------------------------------------

async def _with_a_helper_alive(pool, rig) -> None:
    await _pooled_turn_of_his(pool, rig, started(W1))
    assert set(rig.state.workers) == {W1}


@pytest.mark.parametrize("cause", [
    "the stream ends", "an api fault", "an error result", "every client is invalidated",
    "its key is closed", "a turn fails", "the pool is closed",
])
async def test_losing_the_client_with_work_in_flight_reports_it_once(pooled, cause):
    rig = Rig()
    pool, reg = pooled(rig)
    await _with_a_helper_alive(pool, rig)
    reg.data[KEY] = {"sdk_session_id": SID}
    entry = pool._entries[KEY]
    if cause == "the stream ends":
        rig.sdk.end()
        await rig.sdk.read()
        await settle()
    elif cause == "an api fault":
        task = _pool_turn(pool, rig)
        u = await rig.wrote()
        rig.sdk.feed(init(), echo(u), text("no", error="server_error"), result(is_error=True))
        with pytest.raises(ApiErrorTurn):
            await done(task)
    elif cause == "an error result":
        task = _pool_turn(pool, rig)
        u = await rig.wrote()
        rig.sdk.feed(init(), echo(u), result(is_error=True, words="invalid_request"))
        await done(task)
    elif cause == "every client is invalidated":
        await asyncio.wait_for(pool.invalidate_all(), WAIT)
    elif cause == "its key is closed":
        await asyncio.wait_for(pool.close_key(KEY), WAIT)
    elif cause == "a turn fails":
        async def broken(frame):
            raise RuntimeError("could not deliver")
        task = asyncio.create_task(pool.turn(
            channel_key=KEY, channel="telegram", prompt="hello", origin=dict(HIS),
            cid="c1", build_options=_options, on_message=broken,
            tree_factory=rig.factory))
        await rig.wrote()
        rig.sdk.feed(init())
        with pytest.raises(RuntimeError):
            await done(task)
    else:
        await asyncio.wait_for(pool.aclose(drain_timeout=1.0), WAIT)
    assert rig.lost == [1]
    assert rig.sdks[0].disconnects == 1
    # whatever closes it again says nothing more
    await asyncio.wait_for(entry.aclose(), WAIT)
    assert rig.lost == [1]


async def test_losing_the_client_in_a_turn_a_colleague_started_reports_it(pooled):
    rig = Rig()
    pool, _reg = pooled(rig)
    await _pooled_turn_of_his(pool, rig)
    rig.sdk.feed(init(), user(origin=PEER), tool_use())    # a colleague is owed an answer
    await rig.sdk.read()
    await asyncio.wait_for(pool.close_key(KEY), WAIT)
    assert rig.lost == [1]


async def test_a_reset_reports_nothing(pooled):
    rig = Rig()
    pool, _reg = pooled(rig)
    await _with_a_helper_alive(pool, rig)
    await asyncio.wait_for(pool.close_key(KEY, reset=True), WAIT)
    assert rig.lost == [] and rig.sdk.disconnects == 1
    assert pool.stats()["entries"] == 0


async def test_a_reset_that_joins_a_close_already_under_way_reports_nothing(pooled):
    rig = Rig()
    pool, _reg = pooled(rig)
    await _with_a_helper_alive(pool, rig)
    entry = pool._entries[KEY]
    await entry.lock.acquire()                         # as a turn in flight holds it
    closing = asyncio.create_task(pool.invalidate_all())
    await settle()
    reset = asyncio.create_task(pool.close_key(KEY, reset=True))
    await settle()
    entry.lock.release()
    await asyncio.wait_for(asyncio.gather(closing, reset), WAIT)
    assert rig.lost == [] and rig.sdk.disconnects == 1


def _an_agent(tmp_path):
    """A real agent over a real session registry, with nothing to deliver to."""
    from agent import Agent
    from channels import ChannelManager
    from config import AgentConfig, CharacterConfig, MemoryConfig, ToolsConfig
    from mcp_registry import McpServerRegistry
    from role_artifact_stub import STUB_ROLE_ARTIFACT
    from session_reg_helpers import RESIDENT_DIGEST, resident_prov, resident_role_id
    from session_registry import SessionRegistry

    registry = SessionRegistry(str(tmp_path / "sessions.json"))
    agent = Agent(
        config=AgentConfig(
            role_artifact=STUB_ROLE_ARTIFACT, role="assistant", model="claude-sonnet-4-6",
            system_prompt="You are helpful.", character=CharacterConfig(name="Test"),
            tools=ToolsConfig(allowed=["Read"], permission_mode="acceptEdits"),
            memory=MemoryConfig(token_budget=1000), role_id=resident_role_id("assistant"),
            kind="resident", binding_digest=RESIDENT_DIGEST,
            speaker_provenance=resident_prov("assistant")),
        session_registry=registry, mcp_registry=McpServerRegistry(),
        channel_manager=ChannelManager())
    return agent, registry


async def test_the_registrys_reset_reaches_the_pool_as_a_reset(tmp_path):
    agent, registry = _an_agent(tmp_path)
    rig = Rig()
    agent._pool._make_client = rig.make_sdk
    try:
        await _with_a_helper_alive(agent._pool, rig)
        await asyncio.wait_for(registry.notify_reset(KEY), WAIT)
        assert agent._pool.stats()["entries"] == 0 and rig.sdk.disconnects == 1
        assert rig.lost == []
        # any other close of that key is a loss
        await _with_a_helper_alive(agent._pool, rig)
        await asyncio.wait_for(agent._pool.close_key(KEY), WAIT)
        assert rig.lost == [1]
    finally:
        await asyncio.wait_for(agent.aclose(), WAIT)


async def test_a_warm_main_whose_process_dies_under_a_waiting_message_keeps_its_conversation(
        tmp_path, monkeypatch):
    # The whole turn path of a real agent around the pool: its retry of a fault
    # that is worth another attempt, and its rule that a resumed conversation
    # whose process died having delivered nothing is discarded.
    import retry
    from bus import BusMessage, MessageType
    from session_registry import build_scoped_session_key
    from types import SimpleNamespace

    async def no_wait(_seconds):
        return None
    # the retry's own waits only: its module's view of asyncio, nobody else's
    monkeypatch.setattr(retry, "asyncio", SimpleNamespace(
        sleep=no_wait, CancelledError=asyncio.CancelledError))

    agent, registry = _an_agent(tmp_path)
    rig = Rig()
    agent._pool._make_client = rig.make_sdk
    pool_turn, asked = agent._pool.turn, []

    async def as_a_main(**kw):
        asked.append(kw["prompt"])
        return await pool_turn(**{**kw, "tree_factory": rig.factory})
    monkeypatch.setattr(agent._pool, "turn", as_a_main)
    key = build_scoped_session_key("telegram", "assistant", "42")

    def says(words: str) -> asyncio.Task:
        return asyncio.create_task(agent.handle_message(BusMessage(
            type=MessageType.REQUEST, source="user", target="assistant", content=words,
            channel="telegram", context={"chat_id": "42"})))

    async def until(condition) -> None:
        async def spin():
            while not condition():
                await asyncio.sleep(0)
        await asyncio.wait_for(spin(), WAIT)

    try:
        first = says("hello")
        u = await rig.wrote()
        rig.sdk.feed(init(), echo(u), text("hi"), result())
        await done(first)
        assert registry.get(key)["sdk_session_id"] == SID
        # a colleague's turn is running; his next message waits, unwritten
        rig.sdk.feed(init(), user(origin=PEER), tool_use())
        await rig.sdk.read()
        second = says("and now?")
        await until(lambda: len(asked) == 2)
        await settle()
        assert len(rig.sdk.written) == 1 and not second.done()
        rig.sdk.end(ProcessError("Command failed", exit_code=-9))
        # tried again, on a new process that resumes the same conversation
        u = await rig.wrote()
        assert len(rig.sdks) == 2 and rig.sdks[1].options.resume == SID
        assert registry.get(key)["sdk_session_id"] == SID
        rig.sdk.feed(init(), echo(u), text("here"), result())
        reply = await done(second)
        assert "here" in reply.content
        assert registry.get(key)["sdk_session_id"] == SID
        assert len(asked) == 3                         # the one retry, and no more
    finally:
        await asyncio.wait_for(agent.aclose(), WAIT)


async def test_a_process_stop_reports_nothing(pooled):
    import agent as agent_mod
    rig = Rig()
    pool, _reg = pooled(rig)
    await _with_a_helper_alive(pool, rig)
    agent_mod.begin_process_stop()
    try:
        await asyncio.wait_for(pool.aclose(drain_timeout=1.0), WAIT)
    finally:
        agent_mod._STOPPING_RUNTIMES.discard(asyncio.get_running_loop())
    assert rig.lost == [] and rig.sdk.disconnects == 1


async def test_losing_a_quiet_client_with_no_worker_reports_nothing(pooled):
    rig = Rig()
    pool, _reg = pooled(rig)
    await _pooled_turn_of_his(pool, rig, started(W1), updated(W1, "completed"), notified(W1))
    assert rig.state.workers == {} and rig.state.quiet
    await asyncio.wait_for(pool.close_key(KEY), WAIT)
    assert rig.lost == [] and rig.sdk.disconnects == 1


async def test_a_turn_of_casas_that_fails_with_no_worker_alive_is_not_a_loss(pooled):
    rig = Rig()
    pool, _reg = pooled(rig)
    task = _pool_turn(pool, rig)
    u = await rig.wrote()
    rig.sdk.feed(init(), echo(u), text("no", error="server_error"), result(is_error=True))
    with pytest.raises(ApiErrorTurn):                  # reported to him, as today
        await done(task)
    assert rig.lost == [] and rig.sdk.disconnects == 1


async def test_a_loss_handler_that_fails_does_not_keep_the_client_open(main):
    rig = await main()
    await his_turn(rig, started(W1))

    def broken():
        raise RuntimeError("nobody to tell")
    rig.client._on_lost = broken
    await asyncio.wait_for(rig.client.aclose(), WAIT)
    assert rig.client.state == "closed" and rig.sdk.disconnects == 1


# --- the pool -----------------------------------------------------------------------------------

async def test_the_pool_builds_a_main_with_what_the_factory_gives(pooled):
    rig = Rig()
    pool, _reg = pooled(rig)
    result_ = await _pooled_turn_of_his(pool, rig)
    entry = pool._entries[KEY]
    assert entry.is_main and entry._tree.state is rig.state
    assert result_.sid == SID and result_.private is False and result_.stopped is False
    assert len(rig.states) == 1                        # one client built, one factory call


async def test_the_pools_result_says_a_turn_was_private(pooled):
    rig = Rig()
    pool, reg = pooled(rig)
    await _pooled_turn_of_his(pool, rig)
    reg.data[KEY] = {"sdk_session_id": SID}
    task = _pool_turn(pool, rig)
    u = await rig.wrote()
    rig.sdk.feed(init(), user(origin=PEER), echo(u), text(), result(origin=PEER))
    assert (await done(task)).private is True
    assert len(rig.sdks) == 1                          # the warm main was reused


@pytest.mark.parametrize("first_is_main", [True, False])
async def test_a_warm_client_built_the_other_way_is_replaced(pooled, first_is_main):
    rig = Rig()
    pool, reg = pooled(rig)
    plain: list[_PlainClient] = []

    def make(options):
        want_main = first_is_main if not rig.sdks and not plain else not first_is_main
        if want_main:
            return rig.make_sdk(options)
        plain.append(_PlainClient(options))
        return plain[-1]
    pool._make_client = make

    async def one(main: bool):
        if main:
            return await _pooled_turn_of_his(pool, rig)
        return await done(_pool_turn(pool, rig, main=False))

    await one(first_is_main)
    reg.data[KEY] = {"sdk_session_id": SID}
    first = pool._entries[KEY]
    assert first.is_main is first_is_main
    await one(not first_is_main)
    second = pool._entries[KEY]
    assert second is not first and second.is_main is (not first_is_main)
    assert first.state == "closed"
    assert len(rig.sdks) == 1 and len(plain) == 1
    assert (rig.sdk if first_is_main else plain[0]).disconnects == 1
    assert (plain[0] if first_is_main else rig.sdk).options == {"resume": SID}


class _PlainClient:
    """The SDK client as a session that is not a main uses it: one read per
    turn, ending at the turn's result."""

    def __init__(self, options) -> None:
        self.options = options
        self.disconnects = 0
        self.queries: list = []

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        self.disconnects += 1

    async def query(self, prompt, session_id="default") -> None:
        self.queries.append(prompt)

    async def receive_messages(self):
        raise AssertionError("a session that is not a main has no reader")
        yield  # pragma: no cover

    async def receive_response(self):
        yield text()
        yield result()


async def test_stop_finds_a_waiting_message_by_its_own_cid(pooled):
    rig = Rig()
    pool, reg = pooled(rig)
    await _pooled_turn_of_his(pool, rig)
    reg.data[KEY] = {"sdk_session_id": SID}
    rig.sdk.feed(init(), user(origin=PEER))
    await rig.sdk.read()
    resting = str(pool._entries[KEY].cid_box)
    task = _pool_turn(pool, rig, cid="c-his")
    await settle()
    # the record of the colleague's turn is not a turn anybody can stop
    assert await interrupt_turns(resting) == 0
    assert await interrupt_turns("c-other") == 0
    assert await interrupt_turns("c-his") == 1
    stopped = await done(task)
    assert stopped.stopped is True and len(rig.sdk.written) == 1
    assert rig.sdk.interrupts == 0 and rig.state.turn == "sdk"


# --- over the SDK's own client ------------------------------------------------------------------

class _Wire(Transport):
    """The other end of the SDK client's wire. Every request the SDK makes is
    granted; what the SDK writes is kept; ``send`` puts a line on the wire."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.user_lines: asyncio.Queue = asyncio.Queue()
        self.answers: asyncio.Queue = asyncio.Queue()
        self._out: asyncio.Queue = asyncio.Queue()

    async def connect(self) -> None:
        pass

    async def write(self, data: str) -> None:
        line = json.loads(data)
        if line["type"] == "control_request":
            self.requests.append(line["request"])
            self.send({"type": "control_response", "response": {
                "subtype": "success", "request_id": line["request_id"], "response": {}}})
        elif line["type"] == "control_response":
            self.answers.put_nowait(line["response"])
        elif line["type"] == "user":
            self.user_lines.put_nowait(line)

    def send(self, line: dict) -> None:
        self._out.put_nowait(line)

    def read_messages(self):
        return self._read()

    async def _read(self):
        while True:
            line = await self._out.get()
            if line is None:
                return
            yield line

    async def close(self) -> None:
        self._out.put_nowait(None)

    def is_ready(self) -> bool:
        return True

    async def end_input(self) -> None:
        pass

    def ask_hook(self, event: str, hook_input: dict) -> None:
        opening = next(r for r in self.requests if r["subtype"] == "initialize")
        callback_id = opening["hooks"][event][0]["hookCallbackIds"][0]
        self.send({"type": "control_request", "request_id": "cli-1", "request": {
            "subtype": "hook_callback", "callback_id": callback_id,
            "input": hook_input, "tool_use_id": "toolu_call"}})


def _over_the_wire(wire: _Wire, **tree) -> ManagedSdkClient:
    import hooks

    async def wake(role):
        return None
    options = ClaudeAgentOptions(
        hooks={"PreToolUse": [hooks.tree_matcher(lambda: {}, wake)]})
    return ManagedSdkClient(
        options, origin_ctxvar=test_origin, cid_ctxvar=test_cid,
        engagement_ctxvar=test_engagement,
        make_client=lambda opts: ClaudeSDKClient(opts, transport=wire), **tree)


_A_HELPERS_CALL = {"hook_event_name": "PreToolUse", "agent_id": W1,
                   "tool_name": "mcp__casa-framework__send_message", "tool_input": {}}


async def test_a_hook_of_a_main_runs_bound_to_it():
    # The SDK runs a hook in the context its client was connected in, not in the
    # task that reads the stream: the rule for a helper's call is applied only if
    # the connect itself was bound to the main.
    wire = _Wire()
    client = _over_the_wire(wire, **Rig().factory())
    await asyncio.wait_for(client.open(), WAIT)
    try:
        wire.ask_hook("PreToolUse", _A_HELPERS_CALL)
        answer = await asyncio.wait_for(wire.answers.get(), WAIT)
        assert answer["subtype"] == "success"
        assert answer["response"]["hookSpecificOutput"]["permissionDecision"] == "deny"
    finally:
        await asyncio.wait_for(client.aclose(), WAIT)


async def test_a_hook_of_any_other_client_is_bound_to_no_main():
    wire = _Wire()
    client = _over_the_wire(wire)
    await asyncio.wait_for(client.open(), WAIT)
    try:
        wire.ask_hook("PreToolUse", _A_HELPERS_CALL)
        answer = await asyncio.wait_for(wire.answers.get(), WAIT)
        assert answer == {"subtype": "success", "request_id": "cli-1", "response": {}}
    finally:
        await asyncio.wait_for(client.aclose(), WAIT)


async def test_a_turn_of_his_over_the_sdks_own_client():
    wire = _Wire()
    rig = Rig()
    client = rig.client = _over_the_wire(wire, **rig.factory())
    await asyncio.wait_for(client.open(), WAIT)
    try:
        task = rig.turn("what is the total?")
        line = await asyncio.wait_for(wire.user_lines.get(), WAIT)
        assert line["message"]["content"] == "what is the total?"
        wire.send({"type": "system", "subtype": "init", "session_id": SID})
        wire.send({"type": "user", "uuid": "0b0b0b0b-0000-4000-8000-00000000beef",
                   "parent_tool_use_id": None, "session_id": SID,
                   "origin": {"kind": "peer"},
                   "message": {"role": "user", "content": "from a colleague"}})
        wire.send({"type": "user", "uuid": line["uuid"], "parent_tool_use_id": None,
                   "session_id": SID,
                   "message": {"role": "user", "content": "what is the total?"}})
        wire.send({"type": "assistant", "parent_tool_use_id": None, "session_id": SID,
                   "message": {"model": "", "content": [{"type": "text", "text": "42"}]}})
        wire.send({"type": "result", "subtype": "success", "duration_ms": 0,
                   "duration_api_ms": 0, "is_error": False, "num_turns": 1,
                   "session_id": SID, "total_cost_usd": 0.0004,
                   "origin": {"kind": "peer"}})
        assert await done(task) == SID
        kinds = [type(f) for f in rig.seen]
        assert kinds[0] is SystemMessage and kinds[1] is UserMessage and kinds[-1] is ResultMessage
        assert rig.seen[1].uuid == line["uuid"] and len(rig.seen) == 4
        assert client.turn_private is True and rig.costs == [pytest.approx(0.0004)]
        assert client.state == "warm"
    finally:
        await asyncio.wait_for(client.aclose(), WAIT)

