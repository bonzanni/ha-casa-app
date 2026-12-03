"""A main session that lives for days: twelve quiet hours with helpers running.

A role's main session can start helpers that run in the background for hours.
When its conversation has been quiet for longer than its freshness window,
today's rule starts a fresh conversation at his next message, and a fresh
conversation would end the helpers. For a main with work in flight the
conversation is compacted in place instead: once no turn is running, Casa
writes ``/compact`` and his message right after it. The CLI runs the
compaction as a turn of its own ahead of his message; nothing of it reaches
his chat. After it, the session is told which helpers are still running.

Every other case keeps today's rule: a main with nothing in flight, and any
session that is not a main, start afresh.

The compaction's frames are those of a measured run on the pinned CLI (two
writes back to back on a quiet session: the compaction's status frames, its
own turn of zero model turns that echoes ``/compact``, then the echo of the
message, its reply and its result), reduced to what Casa reads off a frame,
with made-up ids. Every time is on a clock the test moves.
"""
from __future__ import annotations

import asyncio
import time
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

import pytest
from claude_agent_sdk import (
    AssistantMessage, CLIConnectionError, ProcessError, SystemMessage, UserMessage,
)

import hooks as hooks_mod
import role_tree
from agent import _resume_decision
from error_kinds import ApiErrorTurn
from role_tree import MainIdentity, TreeBinding, TreeState
from sdk_client_pool import SdkClientPool
from sdk_stream import (
    PEER, SID, StreamClient, echo, init, interrupted_result, notified, result, settle,
    started, text, updated, user,
)

test_origin: ContextVar = ContextVar("test_origin", default=None)
test_cid: ContextVar = ContextVar("test_cid", default="-")

WAIT = 5.0
HOUR = 3600.0
KEY = "telegram-v2-a1e0000000000000000000000000000"
ROLE_ID = "specialist:finance"
W1 = "a3f09c2d18e47b560"
W2 = "a7b1e44c0d92f6a35"
STARTED_AT = 1_795_000_000.0

IDENTITY = MainIdentity(
    role="finance", role_id=ROLE_ID, person=42, chat_id=42, bot_id=9000000001,
    clearance="private", channel_key=KEY, name="finance-42")


# --- the compaction's frames ------------------------------------------------------------------

def status(**data) -> SystemMessage:
    return SystemMessage(subtype="status", data={"type": "system", "subtype": "status",
                                                 "session_id": SID, **data})


def compaction(compact_uuid: str, *, outcome: str | None = "success") -> list:
    """The compaction's frames, as the CLI delivered them ahead of the echo of
    the message written after ``/compact``. *outcome* is what the status
    frame that ends the compaction reports (``None``: no such frame)."""
    frames = [status(status="compacting")]
    if outcome is not None:
        frames.append(status(status=None, compact_result=outcome))
    return [
        *frames,
        init(),
        SystemMessage(subtype="compact_boundary", data={
            "type": "system", "subtype": "compact_boundary", "session_id": SID,
            "compact_metadata": {"trigger": "manual", "pre_tokens": 615, "post_tokens": 779}}),
        UserMessage(content="This session is being continued from a previous conversation "
                            "that ran out of context. The summary below covers the earlier "
                            "portion of the conversation.\n\nSummary: ...",
                    uuid="5c0e1d2a-0000-4000-8000-00000000c001"),
        UserMessage(content="<local-command-stdout>Compacted </local-command-stdout>",
                    uuid="5c0e1d2a-0000-4000-8000-00000000c002"),
        echo(compact_uuid),
        result(num_turns=0, stop_reason=None, total=0.0008),
    ]


# --- the rig ----------------------------------------------------------------------------------

class _OneTurn:
    """The SDK client of a session that is not a main: each message is
    answered with a result."""

    def __init__(self, options) -> None:
        self.options = options
        self.written: list = []
        self.disconnects = 0

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        self.disconnects += 1

    async def query(self, prompt, session_id="default") -> None:
        self.written.append(prompt)

    async def receive_response(self):
        yield result()


class Rig:
    """One agent's pool over a session registry that holds one conversation,
    on a monotonic clock and a wall clock the test moves."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.wall = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)
        self.entry = {"agent": ROLE_ID, "sdk_session_id": SID,
                      "last_active": self.wall.isoformat(), "binding_digest": ""}
        self.clients: list = []
        self.builds: list[tuple[bool, str | None]] = []
        self.writes: asyncio.Queue = asyncio.Queue()
        self.state = TreeState(clock=lambda: STARTED_AT)
        self.pool = SdkClientPool(
            self, decide=self._decide, origin_ctxvar=test_origin, cid_ctxvar=test_cid,
            make_client=self._make,
            monotonic=lambda: self.now, wall_now=lambda: self.wall)

    # the registry, as the pool reads it
    def get(self, key):
        return dict(self.entry)

    def generation(self, key):
        return None

    async def touch(self, key) -> None:
        self.entry["last_active"] = self.wall.isoformat()

    async def publish(self, sid: str) -> None:
        self.entry.update(sdk_session_id=sid, last_active=self.wall.isoformat())

    def _decide(self, channel, entry, now):
        # the agent's own resume decision, on the rig's wall clock
        return _resume_decision(channel, entry, now, role_id=ROLE_ID, binding_digest="")

    def _make(self, options):
        client = (StreamClient(options, writes=self.writes) if options == "main"
                  else _OneTurn(options))
        self.clients.append(client)
        return client

    def _tree(self) -> dict:
        self.state = TreeState(clock=lambda: STARTED_AT)
        self.facts: list = []

        async def on_fact(frame, cost, casa) -> None:
            self.facts.append((frame, casa))
        return {"tree": TreeBinding(identity=IDENTITY, state=self.state,
                                    worker_origin=lambda agent_id: {"cid": "w-" + agent_id}),
                "on_fact": on_fact}

    def turn(self, prompt: str = "hello", *, cid: str = "c1", main: bool = True,
             handed: list | None = None, env_generation: int = 0) -> asyncio.Task:
        async def options(is_fresh, resume_sid):
            self.builds.append((is_fresh, resume_sid))
            return "main" if main else "other"

        async def on_message(frame) -> None:
            if handed is not None:
                handed.append(frame)
        return asyncio.create_task(self.pool.turn(
            channel_key=KEY, channel="telegram", prompt=prompt, origin={"cid": cid},
            cid=cid, build_options=options, on_message=on_message, on_success=self.publish,
            tree_factory=self._tree if main else None, env_generation=env_generation))

    async def wrote(self) -> str:
        return await asyncio.wait_for(self.writes.get(), WAIT)

    @property
    def client(self):
        return self.clients[-1]

    def quiet_hours(self, hours: float) -> None:
        self.now += hours * HOUR
        self.wall += timedelta(hours=hours)

    def entry_client(self):
        return self.pool._entries[KEY]


@pytest.fixture
async def rig(monkeypatch):
    monkeypatch.setattr(SdkClientPool, "_instances", [])
    monkeypatch.delenv("FRESHNESS_TELEGRAM_HOURS", raising=False)
    built = Rig()
    yield built
    await asyncio.wait_for(built.pool.aclose(drain_timeout=1.0), WAIT)


async def first_turn(rig: Rig, *frames) -> None:
    """His first turn in the main; *frames* come between its echo and its
    answer."""
    task = rig.turn("Remember the word HERON.")
    u = await rig.wrote()
    rig.client.feed(init(), echo(u), *frames, text("OK"), result())
    await asyncio.wait_for(task, WAIT)


def contents(client) -> list[str]:
    return [line["message"]["content"] for line in client.written]


# --- twelve quiet hours with work in flight ---------------------------------------------------

async def test_twelve_quiet_hours_with_work_in_flight_compacts_in_place(rig, caplog):
    await first_turn(rig, started(W1, description="Check the bank statements"))
    main = rig.client
    rig.quiet_hours(13)

    handed: list = []
    task = rig.turn("Which word did I ask you to remember?", handed=handed)
    compact_u, his_u = await rig.wrote(), await rig.wrote()
    # both lines are written before the stream has delivered anything
    assert contents(main)[-2:] == ["/compact", "Which word did I ask you to remember?"]
    assert main.written[-1]["uuid"] == his_u and main.written[-2]["uuid"] == compact_u

    frames = compaction(compact_u)
    his_init, his_echo = init(), echo(his_u)
    reply, his_result = text("WORD:HERON"), result(words="WORD:HERON")
    with caplog.at_level("WARNING", logger="sdk_client_pool"):
        main.feed(*frames, his_init, his_echo, reply, his_result)
        turn = await asyncio.wait_for(task, WAIT)
    assert [r for r in caplog.records if r.name == "sdk_client_pool"] == []

    # his reply is the text after his echo; of the compaction's frames only
    # the init of its turn reached his turn, as every turn's init does
    assert [f for f in handed if isinstance(f, AssistantMessage)] == [reply]
    assert handed == [frames[2], his_init, his_echo, reply, his_result]
    assert not any(f in handed for f in (*frames[:2], *frames[3:]))
    # the same conversation, on the same client, with its helper still alive
    assert (turn.sid, turn.resume_sid, turn.is_fresh) == (SID, SID, False)
    assert rig.clients == [main] and main.disconnects == 0
    assert rig.builds == [(False, SID)]
    assert rig.entry_client().helpers_alive() == ["Check the bank statements"]
    assert rig.entry["last_active"] == rig.wall.isoformat()


async def test_the_compaction_waits_for_a_quiet_main(rig, caplog):
    await first_turn(rig, started(W1))
    main = rig.client
    rig.quiet_hours(13)
    # a colleague's message has started a turn that is still running
    main.feed(init(), user(origin=PEER))
    await main.read()

    with caplog.at_level("INFO", logger="sdk_client_pool"):
        task = rig.turn("hello")
        await settle()
    assert contents(main) == ["Remember the word HERON."]     # neither line yet
    # what the pool logs then is what it decided, not something that happened
    [decided] = [r.getMessage() for r in caplog.records
                 if r.name == "sdk_client_pool" and "quiet past its window" in r.getMessage()]
    assert decided.endswith("with work in flight; its conversation is kept and "
                            "compacted ahead of the message")
    main.feed(text("for the colleague"), result(origin=PEER))
    compact_u, his_u = await rig.wrote(), await rig.wrote()
    assert contents(main)[1:] == ["/compact", "hello"]

    main.feed(*compaction(compact_u), init(), echo(his_u), text("hi"), result())
    turn = await asyncio.wait_for(task, WAIT)
    assert turn.sid == SID and main.disconnects == 0


@pytest.mark.parametrize("main", [True, False], ids=["a main", "not a main"])
async def test_twelve_quiet_hours_with_nothing_in_flight_starts_fresh(rig, main):
    task = rig.turn("Remember the word HERON.", main=main)
    if main:
        u = await rig.wrote()
        rig.client.feed(init(), echo(u), text("OK"), result())
    await asyncio.wait_for(task, WAIT)
    first = rig.client
    rig.quiet_hours(13)

    task = rig.turn("hello", main=main)
    if main:
        u = await rig.wrote()
        rig.client.feed(init(sid="new-session"), echo(u), text("hi"), result(sid="new-session"))
    turn = await asyncio.wait_for(task, WAIT)

    # a fresh conversation on a new client, as today; nothing compacted
    assert turn.is_fresh is True and turn.resume_sid is None
    assert rig.builds == [(False, SID), (True, None)]
    assert len(rig.clients) == 2 and first.disconnects == 1
    if main:
        assert contents(rig.client) == ["hello"]
        assert "/compact" not in contents(first)
    else:
        assert rig.client.written == ["hello"]


@pytest.mark.parametrize("change", [
    "its identity changed", "the registry names another conversation",
    "the turn is not a main's",
])
async def test_only_an_expired_conversation_of_its_own_main_is_compacted(rig, change):
    """A main with a helper running whose conversation the decision ends for
    any other reason, or whose client is not on the conversation the registry
    names, or a turn on its key that is not a main's: today's rule."""
    await first_turn(rig, started(W1))
    first = rig.client
    rig.quiet_hours(13)
    if change == "its identity changed":
        rig.entry["binding_digest"] = "an older binding"
    elif change == "the registry names another conversation":
        rig.entry["sdk_session_id"] = "another-session"

    main = change != "the turn is not a main's"
    task = rig.turn("hello", main=main)
    if main:
        u = await rig.wrote()
        rig.client.feed(init(sid="new-session"), echo(u), text("hi"), result(sid="new-session"))
    turn = await asyncio.wait_for(task, WAIT)

    assert (turn.is_fresh, turn.resume_sid) == (True, None)
    assert rig.builds == [(False, SID), (True, None)]
    assert first.disconnects == 1 and "/compact" not in contents(first)


async def test_the_compactions_own_turn_is_never_taken_for_his(rig):
    """The compaction's turn echoes the line Casa wrote for it, so whatever
    it ends with is not his turn's ending."""
    await first_turn(rig, started(W1))
    rig.quiet_hours(13)
    task = rig.turn("hello")
    compact_u, his_u = await rig.wrote(), await rig.wrote()
    *frames, _ = compaction(compact_u)
    rig.client.feed(*frames, result(is_error=True, subtype="error_during_execution",
                                    num_turns=0),
                    init(), echo(his_u), text("hi"), result(words="hi"))
    turn = await asyncio.wait_for(task, WAIT)
    assert turn.sid == SID and rig.entry_client().state == "warm"


async def test_a_main_with_work_in_flight_resumes_as_usual_within_its_window(rig):
    await first_turn(rig, started(W1))
    rig.quiet_hours(11)
    task = rig.turn("hello")
    u = await rig.wrote()
    assert contents(rig.client)[-1] == "hello"      # no compaction
    rig.client.feed(init(), echo(u), text("hi"), result())
    turn = await asyncio.wait_for(task, WAIT)
    assert (turn.resume_sid, turn.is_fresh) == (SID, False)


# --- a compaction that does not succeed ---------------------------------------------------------

@pytest.mark.parametrize("how", [
    "reported failed", "no outcome reported", "refused before running",
    "its turn ended in an error",
])
async def test_a_compaction_that_does_not_succeed_answers_his_message_as_it_is(
        rig, how, caplog):
    """Whatever way the compaction does not succeed, his message is answered
    on the conversation as it is: the client and its helper stay, nothing of
    the compaction reaches his turn, and one warning is logged. Any result
    before his echo is the compaction's own, whatever it says."""
    await first_turn(rig, started(W1, description="Check the bank statements"))
    main = rig.client
    rig.quiet_hours(13)
    handed: list = []
    task = rig.turn("hello", handed=handed)
    compact_u, his_u = await rig.wrote(), await rig.wrote()

    if how == "reported failed":
        ahead = [status(status="compacting"),
                 status(status=None, compact_result="failed", compact_error="overloaded"),
                 init(), echo(compact_u), result(num_turns=0, stop_reason=None)]
    elif how == "no outcome reported":
        ahead = compaction(compact_u, outcome=None)
    elif how == "refused before running":
        # as the pinned CLI answers /compact on a conversation it will not
        # compact: no status frame, an assistant text, and a result that is
        # not an error
        ahead = [init(), text("Error: No messages to compact"), echo(compact_u),
                 result(num_turns=0, stop_reason=None)]
    else:
        ahead = [status(status="compacting"), init(),
                 result(is_error=True, subtype="error_during_execution", num_turns=0)]
    reply = text("hi")
    with caplog.at_level("WARNING", logger="sdk_client_pool"):
        main.feed(*ahead, init(), echo(his_u), reply, result(words="hi"))
        turn = await asyncio.wait_for(task, WAIT)

    assert turn.sid == SID and turn.is_fresh is False
    assert [f for f in handed if isinstance(f, AssistantMessage)] == [reply]
    assert [f for f in handed if isinstance(f, UserMessage)] == [handed[-3]]   # his echo
    assert handed[-3].uuid == his_u
    assert main.disconnects == 0 and rig.entry_client().state == "warm"
    assert rig.entry_client().helpers_alive() == ["Check the bank statements"]
    warnings = [r.getMessage() for r in caplog.records
                if r.name == "sdk_client_pool" and r.levelname == "WARNING"]
    assert len(warnings) == 1 and "not compacted" in warnings[0]
    assert ("reported it failed" in warnings[0]) == (how == "reported failed")
    # the compaction's own result is told as a turn that is not his
    assert [casa for frame, casa in rig.facts if frame is ahead[-1]] == [False]
    assert "hello" not in warnings[0] and "overloaded" not in warnings[0]


async def test_after_the_compactions_turn_a_fault_before_his_echo_is_his(rig):
    """The compaction's turn ends at its result; a turn that then ends in an
    error without echoing his message is his, as at any other time, and
    fails his turn instead of leaving it waiting."""
    await first_turn(rig, started(W1))
    rig.quiet_hours(13)
    task = rig.turn("hello")
    compact_u, _his_u = await rig.wrote(), await rig.wrote()
    rig.client.feed(*compaction(compact_u), init(), text("", error="invalid_request"),
                    result(is_error=True, subtype="error_during_execution"))
    with pytest.raises(ApiErrorTurn):
        await asyncio.wait_for(task, WAIT)


# --- two lines written back to back: stop, cancellation, the stream's end ---------------------

async def test_a_stop_while_the_compaction_runs_stops_his_turn_at_its_echo(rig):
    await first_turn(rig, started(W1))
    main = rig.client
    rig.quiet_hours(13)
    task = rig.turn("hello", cid="c2")
    compact_u, his_u = await rig.wrote(), await rig.wrote()
    main.feed(status(status="compacting"))
    await main.read()

    assert await rig.entry_client().interrupt_turn() is True
    frames = compaction(compact_u)
    main.feed(*frames[1:])
    await main.read()
    assert main.interrupts == 0                      # the compaction is not stopped
    main.feed(init(), echo(his_u))
    await asyncio.wait_for(main.interrupted.wait(), WAIT)
    # the interrupt ends every helper alive, ahead of the turn's result
    main.feed(updated(W1, "killed"), notified(W1, "stopped"), interrupted_result())
    turn = await asyncio.wait_for(task, WAIT)

    assert turn.stopped is True and turn.sid == SID
    assert rig.entry_client().state == "warm" and main.disconnects == 0
    assert turn.stop_ended == ("a job",)


class _HeldWrite(StreamClient):
    """A client whose write of the line ``hold`` names (``"/compact"`` or his
    message) is delivered and then does not return until ``go``; the hook
    ``before_write`` runs ahead of the write of his message."""

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.hold: str | None = None
        self.go = asyncio.Event()
        self.held = asyncio.Event()
        self.before_write = None

    async def query(self, prompt, session_id="default") -> None:
        lines = [payload async for payload in prompt]
        compact = lines[0]["message"]["content"] == "/compact"
        if not compact and self.before_write is not None:
            await self.before_write()

        async def again():
            for line in lines:
                yield line
        await super().query(again(), session_id)
        if self.hold == ("/compact" if compact else "his"):
            self.held.set()
            await asyncio.wait_for(self.go.wait(), WAIT)


async def held_rig(rig: Rig) -> _HeldWrite:
    """His first turn done with a helper running, then twelve quiet hours."""
    def make(options):
        rig.clients.append(_HeldWrite(options, writes=rig.writes))
        return rig.clients[-1]
    rig.pool._make_client = make
    await first_turn(rig, started(W1, description="Check the bank statements"))
    rig.quiet_hours(13)
    return rig.client


async def test_a_cancellation_while_compact_is_written_writes_nothing_of_his(rig):
    """There is no await between the two writes: a cancellation lands in
    one of them. In the first, his message is never written; nothing is
    interrupted or closed, and the compaction runs on as a turn of the
    session's own."""
    main = await held_rig(rig)
    main.hold = "/compact"
    task = rig.turn("hello")
    compact_u = await rig.wrote()
    await asyncio.wait_for(main.held.wait(), WAIT)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, WAIT)

    assert contents(main)[-1] == "/compact"
    assert main.interrupts == 0 and main.disconnects == 0
    entry = rig.entry_client()
    assert entry.state == "warm" and entry.helpers_alive() == ["Check the bank statements"]
    main.feed(*compaction(compact_u))
    await main.read()
    assert entry.state == "warm" and entry.helpers_alive() == ["Check the bank statements"]


async def test_a_cancellation_while_his_message_is_written_stops_it_after_the_compaction(rig):
    """In the second write his message may have reached the session: it is
    taken as written. Once the compaction has run and his message is taken
    up, it is interrupted and read out, and the client stays warm with its
    helper."""
    main = await held_rig(rig)
    main.hold = "his"
    task = rig.turn("hello")
    compact_u, his_u = await rig.wrote(), await rig.wrote()
    await asyncio.wait_for(main.held.wait(), WAIT)

    task.cancel()
    await settle()
    main.feed(*compaction(compact_u))
    await main.read()
    assert main.interrupts == 0                      # the compaction is not stopped
    main.feed(init(), echo(his_u))
    await asyncio.wait_for(main.interrupted.wait(), WAIT)
    main.feed(interrupted_result())
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, WAIT)

    entry = rig.entry_client()
    assert entry.state == "warm" and main.disconnects == 0
    assert entry.helpers_alive() == ["Check the bank statements"]


@pytest.mark.parametrize("write", ["raises", "is taken"])
async def test_a_stream_that_ends_between_the_two_writes_fails_his_turn(rig, write):
    main = await held_rig(rig)

    async def stream_ends() -> None:
        main.end(ProcessError("the process exited", exit_code=1))
        await main.read()
        if write == "raises":
            raise CLIConnectionError("ProcessTransport is not ready for writing")
    main.before_write = stream_ends

    task = rig.turn("hello")
    with pytest.raises(CLIConnectionError):
        await asyncio.wait_for(task, WAIT)
    assert KEY not in rig.pool._entries and main.disconnects == 1


# --- a stop of his turn, and the helpers it ended -----------------------------------------------

async def test_a_stop_reports_the_helpers_that_ended_with_his_turn(rig):
    """The interrupt ends every helper alive in the session; each one's end
    comes as a ``killed`` update, then a ``stopped`` notification, ahead of
    the interrupted turn's result. Each is reported once; one that had ended
    before the stop is not."""
    done = "a0000000000000001"
    await first_turn(rig, started(W1, description="Check the bank statements"),
                     started(W2, description="Find last year's invoice"),
                     started(done, description="Already done"))
    rig.client.feed(updated(done, "completed"), notified(done))
    await rig.client.read()
    task = rig.turn("one more", cid="c2")
    u = await rig.wrote()
    rig.client.feed(init(), echo(u))
    await rig.client.read()
    assert await rig.entry_client().interrupt_turn() is True
    rig.client.feed(updated(W1, "killed"), notified(W1, "stopped"),
                    updated(W2, "killed"), notified(W2, "stopped"), interrupted_result())
    turn = await asyncio.wait_for(task, WAIT)
    assert turn.stopped is True
    assert turn.stop_ended == ("Check the bank statements", "Find last year's invoice")


async def test_a_stop_of_a_message_that_was_not_written_reports_none(rig):
    await first_turn(rig, started(W1, description="Check the bank statements"))
    rig.client.feed(init(), user(origin=PEER))      # a colleague's turn runs
    await rig.client.read()
    task = rig.turn("one more", cid="c2")
    await settle()
    assert await rig.entry_client().interrupt_turn() is True
    turn = await asyncio.wait_for(task, WAIT)
    assert turn.stopped is True and turn.stop_ended == ()
    assert rig.client.interrupts == 0


# --- after a compaction, the main is told its live helpers -------------------------------------

def _bound(state: TreeState):
    return TreeBinding(identity=IDENTITY, state=state,
                       worker_origin=lambda agent_id: {"cid": "w-" + agent_id})


async def _session_start(source: str, state: TreeState | None) -> dict:
    """The main's ``SessionStart`` callback, wrapped as a main's hooks are,
    run in a task bound to *state*'s main (none when *state* is None)."""
    [matcher] = role_tree.wrap_hooks(
        {"SessionStart": [hooks_mod.main_compaction_matcher()]})["SessionStart"]
    [hook] = matcher.hooks
    token = role_tree.tree_var.set(_bound(state) if state is not None else None)
    try:
        return await hook({"hook_event_name": "SessionStart", "source": source,
                           "session_id": SID}, None, {})
    finally:
        role_tree.tree_var.reset(token)


async def test_after_a_compaction_the_main_is_told_its_live_workers():
    state = TreeState(clock=lambda: STARTED_AT)
    state.observe(started(W1, description="Check the bank statements"))
    state.observe(started(W2, description="Find last year's invoice"))
    state.observe(started("a0000000000000001", description="Done already"))
    state.observe(updated("a0000000000000001", "completed"))

    out = await _session_start("compact", state)

    at = time.strftime("%H:%M", time.localtime(STARTED_AT))
    assert out == {"hookSpecificOutput": {
        "hookEventName": "SessionStart",
        "additionalContext": (
            "Your context was just summarised. If you are a helper doing one task, "
            "carry on with that task from where you were. Helpers running in this "
            f"conversation: {W1}: Check the bank statements, started {at}\n"
            f"{W2}: Find last year's invoice, started {at}")}}


async def test_a_helpers_description_is_one_bounded_line_in_the_compaction_context():
    state = TreeState(clock=lambda: STARTED_AT)
    state.observe(started(W1, description="Check the\nbank   statements."))
    state.observe(started(W2, description="x" * 500))

    context = (await _session_start("compact", state))["hookSpecificOutput"]["additionalContext"]

    at = time.strftime("%H:%M", time.localtime(STARTED_AT))
    first, second = context.split("\n")
    assert first == (
        "Your context was just summarised. If you are a helper doing one task, "
        "carry on with that task from where you were. Helpers running in this "
        f"conversation: {W1}: Check the bank statements, started {at}")
    label = second.removeprefix(f"{W2}: ").removesuffix(f", started {at}")
    assert len(label) == role_tree.HELPER_LABEL_MAX and label.endswith("[…]")


@pytest.mark.parametrize("source", ["startup", "resume", "clear"])
async def test_any_other_session_start_adds_nothing(source):
    state = TreeState(clock=lambda: STARTED_AT)
    state.observe(started(W1, description="Check the bank statements"))
    assert await _session_start(source, state) == {}
    # a compaction with no helper alive, or in a task bound to no main
    assert await _session_start("compact", TreeState()) == {}
    assert await _session_start("compact", None) == {}


# --- the plugin environment changed while the main has work in flight -------------------------

async def test_a_changed_plugin_environment_waits_for_a_main_with_work_in_flight(rig, caplog):
    """The pool is told at each turn how often the plugin environment has
    changed. A main built before the last change keeps its client, and the
    settings it started with, while a helper of its is alive; once the helper
    has ended, its next turn is on a new client that resumes the conversation."""
    await first_turn(rig, started(W1, description="Check the bank statements"))
    main = rig.client

    with caplog.at_level("INFO", logger="sdk_client_pool"):
        task = rig.turn("Any news?", env_generation=1)
        u = await rig.wrote()
        assert rig.clients == [main] and main.disconnects == 0
        main.feed(init(), echo(u), text("Not yet."), result())
        turn = await asyncio.wait_for(task, WAIT)
    assert rig.builds == [(False, SID)]
    assert rig.entry_client().helpers_alive() == ["Check the bank statements"]
    assert [r.getMessage() for r in caplog.records
            if r.name == "sdk_client_pool" and "plugin settings" in r.getMessage()] == [
        f"pool: {KEY} keeps the plugin settings it started with while it has work in flight"]

    main.feed(updated(W1, "completed"))
    await main.read()
    task = rig.turn("And now?", env_generation=1)
    u = await rig.wrote()
    assert len(rig.clients) == 2 and main.disconnects == 1
    rig.client.feed(init(), echo(u), text("Done."), result())
    turn = await asyncio.wait_for(task, WAIT)
    # the same conversation, resumed on the new client
    assert (turn.sid, turn.resume_sid, turn.is_fresh) == (SID, SID, False)
    assert rig.builds == [(False, SID), (False, SID)]
    assert contents(rig.client) == ["And now?"]

    # the new client is the current one: nothing replaces it at the next turn
    task = rig.turn("Thanks.", env_generation=1)
    u = await rig.wrote()
    rig.client.feed(init(), echo(u), text("ok"), result())
    await asyncio.wait_for(task, WAIT)
    assert len(rig.clients) == 2 and rig.client.disconnects == 0
