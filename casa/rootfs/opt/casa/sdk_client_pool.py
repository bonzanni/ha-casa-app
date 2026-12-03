"""Warm SDK-client pool for resident turns (spec 2026-07-11, AR-1..AR-10).

One ``ManagedSdkClient`` == one live conversation (subprocess + MCP
handshake kept warm across turns). ``SdkClientPool`` caches at most one
per ``channel_key`` per Agent, reconciled against the SessionRegistry —
the registry stays the sole source of truth for which conversation a key
is on; the pool only caches a live client *for* that conversation.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import logging
import os
import time
import uuid as uuid_mod
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Awaitable, Callable, NamedTuple

if TYPE_CHECKING:
    from error_kinds import ErrorKind
    from role_tree import TreeBinding

logger = logging.getLogger(__name__)

#: #881: how long a CANCELLED pool close may spend finishing the cleanup its
#: caller's bound cut short, for the whole call rather than per entry (the
#: salvage cuts concurrently). It bounds the SDK's own close protocol —
#: stdin EOF, a grace wait, then terminate/kill — not a lock wait.
SALVAGE_TIMEOUT = 20.0


class _CidBox:
    """Mutable cid holder. Bound into ``log_cid.cid_var`` in the client's
    connect context so log records created inside the SDK read task carry
    the *current turn's* cid (the read task snapshots contextvars at
    connect — F7); ``run_turn_locked`` rewrites ``value`` per turn."""

    def __init__(self) -> None:
        self.value = "-"

    def __str__(self) -> str:
        return self.value


class SdkTurnError(Exception):
    """CLI returned an is_error ResultMessage whose text classifies as a
    retryable fault (AR-5). Message text == the result text so
    error_kinds._classify_error routes it to RETRY_KINDS."""


class PoolUnavailable(Exception):
    """Pool is closing or the entry vanished twice — caller must run the
    turn on the per-turn bypass path instead (AR-7)."""


class PoolClosing(PoolUnavailable):
    """The refusal specifically means THIS POOL IS CLOSING (#882).

    One class with two meanings is what made the agent's fallback
    undiscriminating: "pool closing" and "entry unstable after retry" arrive at
    the same handler, and only the first is a teardown. Subclassing keeps every
    existing ``except PoolUnavailable`` arm working unchanged."""


def _default_make_client(options):
    from claude_agent_sdk import ClaudeSDKClient
    from claude_runtime import with_system_prompt_file
    return ClaudeSDKClient(with_system_prompt_file(options))


#: The stages of a turn Casa starts in a role's main session. Nothing is
#: written while another turn runs; a written message is nobody's turn until
#: the stream echoes it; from its echo to the next result the turn is Casa's.
_WAITING = "not written"
_WRITTEN = "written"
_TAKEN_UP = "taken up"

#: What a result names as its origin when its turn was started by another
#: session's message or by a background task's completion.
_PRIVATE_KINDS = ("peer", "task-notification")

#: Put on a submission's queue when no further frame can come.
_STREAM_OVER = object()

#: The line that has the CLI compact a main's conversation in place, and the
#: states of a compaction written ahead of a message while its turn runs: no
#: outcome reported yet, reported done, reported not done.
COMPACT_LINE = "/compact"
_COMPACTING = "compacting"
_COMPACTED = "compacted"
_NOT_COMPACTED = "not compacted"

#: The bounds of the cleanup after a cancelled turn in a main session: the
#: echo of a message already written, the interrupt, and the rest of the turn.
_ECHO_WAIT_S = 5.0
_INTERRUPT_WAIT_S = 2.0
_DRAIN_WAIT_S = 5.0


def _origin_kind(frame: Any) -> str | None:
    """What the SDK says started the turn a result ends, if it says."""
    origin = getattr(frame, "origin", None)
    return origin.get("kind") if isinstance(origin, dict) else None


def _process_stopping() -> bool:
    """Has the running process declared its stop? The agent module keeps that
    fact and imports this one, so it is read at the call."""
    from agent import process_stopping
    return process_stopping()


class _Submission:
    """One turn Casa starts in a main session, from the call that runs it to
    the turn's result. The reader of the session's stream moves it from stage
    to stage and puts the frames that are its own on ``frames``."""

    def __init__(self, origin: dict, cid: str, stop_key: str) -> None:
        #: the uuid its message is written with, and echoed with
        self.uuid = str(uuid_mod.uuid4())
        self.origin = origin
        self.cid = cid
        #: what a stop finds this turn by
        self.stop_key = stop_key
        #: when the turn was started, for the line that logs its end
        self.started_ms = time.monotonic() * 1000
        self.stage = _WAITING
        self.frames: asyncio.Queue = asyncio.Queue()
        #: set whenever the wait for a quiet session has something to look at
        self.wake = asyncio.Event()
        #: set once the message was taken up, or can no longer be
        self.settled = asyncio.Event()
        #: a stop was asked for and not yet acted on
        self.stop = False
        #: a turn that began after the write is running
        self.in_turn = False
        #: that turn's root frames, kept until it shows whose it is
        self.held: list = []
        #: that turn is somebody else's: a colleague's message or a helper's
        #: completion entered it, or it echoed another line Casa wrote
        self.foreign = False
        #: that turn carried an API fault on a frame of its main loop
        self.fault = False
        #: a frame of the stream has been handed to this turn
        self.handed = False
        #: the turn's cost, known when its result is handed over
        self.cost: float | None = None
        #: its result has been handed over
        self.ended = False
        #: a compaction written ahead of its message, until the compaction's
        #: turn has ended: ``_COMPACTING`` until the CLI reports how it went
        #: (``_COMPACTED`` or ``_NOT_COMPACTED``); ``None`` without one
        self.compaction: str | None = None
        #: the write of its own message has begun
        self.sent = False

    def hand(self, frame: Any) -> None:
        """Hand one frame of the stream to the turn."""
        self.handed = True
        self.frames.put_nowait(frame)


class ManagedSdkClient:
    """One warm conversation: a live ClaudeSDKClient + the contextvar
    bindings its read task snapshotted at connect (F7).

    Locking contract: callers hold ``self.lock`` around
    ``run_turn_locked`` (the pool does; the bypass path does too).
    ``open()``/``aclose()`` manage their own consistency.
    """

    def __init__(self, options, *, origin_ctxvar, cid_ctxvar,
                 make_client=None,
                 monotonic=time.monotonic, binding_digest: str = "",
                 env_generation: int = 0,
                 tree: "TreeBinding | None" = None,
                 between_turns: Callable[[], dict] | None = None,
                 on_fact: Callable[[Any, float | None, bool], Awaitable[None]] | None = None,
                 on_lost: Callable[[], None] | None = None,
                 on_closed: Callable[[], None] | None = None) -> None:
        self.options = options
        self._origin_ctxvar = origin_ctxvar
        self._cid_ctxvar = cid_ctxvar
        self._make_client = make_client or _default_make_client
        self._monotonic = monotonic
        # Task 9: the identity this warm conversation was built for. A warm
        # client is only reusable when the incoming turn's binding_digest
        # matches (defense-in-depth on top of the registry-level resume gate).
        # Never mutated to a new identity in place — an identity change forces
        # a fresh ManagedSdkClient.
        self.binding_digest = binding_digest
        # How often the plugin environment had changed when this client was
        # built (``plugin_env_conf.applied_generation``): its process keeps
        # the environment it connected with.
        self.env_generation = env_generation
        self.origin_holder: dict = {}
        self.cid_box = _CidBox()
        # What a stop finds the turn in flight by, kept from the turn's start
        # (a main session keeps it on the turn's submission instead).
        self._stop_key = "-"
        self.lock = asyncio.Lock()
        self.state = "new"
        self.sid: str | None = None
        # True from the moment interrupt_turn() asks the CLI to stop the turn
        # in flight: the error result an interrupted turn ends with is then
        # the expected ending, not a fault. Cleared when the next turn starts.
        self.stopped = False
        # True once the turn in flight has received its result: from then on
        # a stop is too late, and the result means what it says. Cleared when
        # the next turn starts.
        self.result_received = False
        # True once the turn in flight has ended with a result this client
        # took as a success (``_end_turn``: no API fault on any frame of its
        # main loop or in the result, no error result). Cleared when the next
        # turn starts.
        self.result_ok = False
        # The CLI's running ``total_cost_usd`` at this client's last result:
        # a turn's own cost is the difference from it (#1655).
        self.cost_total: float | None = None
        self.created_at = monotonic()
        self.last_used = monotonic()
        self._client: Any = None
        # #853: completion of the one transport disconnect this entry ever
        # runs; a later closer joins it (see _disconnect).
        self._close_done: asyncio.Future[None] | None = None
        # #866: the in-flight connect, for the duration of open(). A closer
        # that arrives while it runs has no transport to cut yet, so it
        # cancels and JOINS this task instead (see aclose).
        self._connect_task: "asyncio.Task | None" = None
        # #881: the one transport cut, as a task NOTHING cancels, plus the
        # client it is cutting (retained until it has actually completed) and
        # whether it did. A cut the loop's final sweep cancelled is restarted
        # by the next closer rather than reported as done.
        self._cut_task: "asyncio.Task | None" = None
        self._cut_client: Any = None
        self._cut_completed = False
        self._cut_abandoned = False
        # With ``tree`` this is the client of a role's main session. Such a
        # session also has turns the SDK starts by itself (another session's
        # message arrives, a helper finishes), so one reader follows its
        # stream for the client's whole life (see _read): it keeps the
        # tree's stream facts, tells ``on_fact`` about turns and helpers, and
        # hands a turn Casa starts the frames that are its own. Between such
        # turns the origin holder is a record from ``between_turns``.
        # ``on_lost`` is called when the client is disconnected with work
        # in flight, ``on_closed`` once when it is disconnected for any
        # reason. Without ``tree`` none of this exists.
        self._tree = tree
        self._between_turns = between_turns
        self._on_fact = on_fact
        self._on_lost = on_lost
        self._on_closed = on_closed
        self._reader: "asyncio.Task | None" = None
        # The turn Casa is running in the main session, until its result.
        self._pending: _Submission | None = None
        # Every uuid Casa wrote a line with that the stream has not echoed.
        self._written: set[str] = set()
        # Interrupts the reader sends without waiting for them.
        self._asides: "set[asyncio.Task]" = set()
        # No further frame will be read: the stream ended, or the reader was
        # stopped for a disconnect. ``_stream_error`` is what the stream
        # raised, if it raised.
        self._stream_over = False
        self._stream_error: BaseException | None = None
        # This client's process has delivered a frame: it was serving the
        # conversation, so its death is a connection lost, not a conversation
        # that would not start.
        self._delivered = False
        # Whether this client's disconnect cut work off has been decided.
        self._loss_settled = False
        #: After a turn of Casa's in a main session: a colleague's message or
        #: a helper's completion shared that turn, so its reply may speak of
        #: what was not written in the chat the turn answers.
        self.turn_private = False
        # The helpers alive when a stop of the running turn was acted on.
        self._alive_at_stop: dict = {}
        #: After a stopped turn of Casa's in a main session: the description
        #: of each helper that was alive when the stop was acted on and had
        #: ended by the turn's end.
        self.stop_ended: tuple[str, ...] = ()

    @property
    def is_main(self) -> bool:
        """Is this the client of a role's main session?"""
        return self._tree is not None

    @property
    def work_in_flight(self) -> bool:
        """Is this a main's client with a turn running or a helper alive?
        Such a client is neither closed for being idle or old nor closed to
        make room, and is not counted against the pool's caps. A client that
        is not a main's never is."""
        return self._tree is not None and self._tree.state.in_flight

    def helpers_alive(self) -> list[str]:
        """The description of each helper alive now, as the session gave it
        when it started the helper; none for a client that is not a main's."""
        if self._tree is None:
            return []
        return [w.description for w in self._tree.state.workers.values()]

    @property
    def turn_stop_key(self) -> str | None:
        """The key a stop finds the turn in flight by: the one the turn was
        started with, or its correlation id when it was given none. In a
        main session that is the key of the turn Casa is running there,
        whatever the session is doing meanwhile, and nothing when Casa runs
        none."""
        if self._tree is None:
            return self._stop_key
        return self._pending.stop_key if self._pending is not None else None

    def mark_reset(self) -> None:
        """The conversation is being reset: what ends with this client is
        meant to end, so its disconnect reports no loss."""
        self._loss_settled = True

    @property
    def cut_settled(self) -> bool:
        """Is this entry closed and does it owe no further transport cut?

        A stub that never held a client answers True. An entry whose cut was
        cancelled answers False — that is what keeps it reclaimable, and what
        keeps it in the pool's opened registry. An entry whose cut was
        abandoned after the restart cap answers True: the warning is the
        record, and re-attempting it on every later close would be a loop, not
        a repair."""
        if self.state != "closed":
            return False
        if self._cut_abandoned:
            return True
        if self._cut_client is not None:
            return False
        return self._cut_task is None or self._cut_completed

    @property
    def has_transport(self) -> bool:
        """Is there a live SDK client attached right now? A stub entry and a
        closed one both answer False — which is what a force-close log line
        must say rather than claiming a cut it did not make."""
        return self._client is not None

    async def open(self) -> None:
        """Connect under a context that binds origin/cid holders.

        The SDK's read task is created inside connect() and snapshots the
        ambient context (F7) — so the holders MUST be bound before the
        connect call."""
        from role_tree import tree_var

        assert self.state == "new", f"open() on state={self.state}"
        self._client = self._make_client(self.options)

        ctx = contextvars.copy_context()

        def _bind() -> None:
            self._origin_ctxvar.set(self.origin_holder)
            self._cid_ctxvar.set(self.cid_box)
            # The SDK runs a hook in the context its connect captured: bound
            # here, a hook of a main session finds its tree, and a hook of any
            # other session finds none.
            tree_var.set(self._tree)

        ctx.run(_bind)
        # Run connect inside the prepared context so the read task
        # inherits the holder bindings.
        task = asyncio.get_running_loop().create_task(
            self._connect(), context=ctx,
        )
        # #866: published for aclose() to cancel and join. Until this returns
        # there is no transport, so a closer that only disconnected would
        # return before the transport it meant to cut came into existence.
        self._connect_task = task
        try:
            await task
        except BaseException:
            # Finding 3 (final-review): don't leave self._client set with no
            # disconnect on a failed connect — best-effort disconnect + null
            # it via the same path a mid-turn failure uses.
            await self._invalidate()
            raise
        finally:
            self._connect_task = None
        if self._client is None:
            # #866: a closer detached (and disconnected) this client while the
            # connect was in flight — it joined the task above, so what it cut
            # is what this connect established. There is nothing to be warm
            # about, and the turn must not query it. No red-case arm kills the
            # removal of this branch (the caller's ownership re-check refuses
            # the turn anyway); it is here so the lifecycle state stays
            # coherent, not as a claimed guard.
            raise asyncio.CancelledError()
        if self._tree is not None:
            self._rest()
            self._reader = asyncio.get_running_loop().create_task(
                self._read(self._client), context=ctx,
            )
        self.state = "warm"

    async def _connect(self) -> None:
        connect = getattr(self._client, "connect", None)
        if connect is not None:
            await connect()
        else:  # pragma: no cover — ClaudeSDKClient always has connect()
            await self._client.__aenter__()

    async def run_turn_locked(
        self, prompt: str, *, origin: dict, cid: str,
        on_message: Callable[[Any], Awaitable[None]],
        compact: bool = False, stop_key: str | None = None,
    ) -> str | None:
        """Run one turn on the warm client. Caller holds ``self.lock``.

        Rewrites the origin holder + cid box IN PLACE (read-task
        visibility — spec Q7), queries, iterates receive_response()
        forwarding every message to ``on_message``, captures the sid,
        and enforces the AR-5 error-result and AR-1 cancellation
        contracts. A turn ended by ``interrupt_turn()`` returns its sid and
        leaves the client warm.

        *stop_key* is what a stop finds this turn by while it is in flight
        (``turn_stop_key``); without one the turn is found by *cid*.

        In a main session the stream has its one reader, and the turn is run
        through it instead (see _run_main_turn); *compact* has the
        conversation compacted in place ahead of the message. Only the pool
        asks for that, and only of a main."""
        stop_key = stop_key or cid or "-"
        if self._tree is not None:
            return await self._run_main_turn(
                prompt, origin=origin, cid=cid, on_message=on_message,
                compact=compact, stop_key=stop_key,
            )
        from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage

        import sdk_logging
        from error_kinds import ErrorKind, api_error_kind

        assert self.state == "warm", f"run_turn on state={self.state}"
        self.state = "in_turn"
        self.stopped = False
        self.result_received = False
        self.result_ok = False
        self.origin_holder.clear()
        self.origin_holder.update(origin)
        self.cid_box.value = cid or "-"
        self._stop_key = stop_key
        self.last_used = self._monotonic()
        result_msg = None
        api_error: ErrorKind | None = None
        try:
            await self._client.query(prompt)
            async for sdk_msg in self._client.receive_response():
                if isinstance(sdk_msg, SystemMessage):
                    if getattr(sdk_msg, "subtype", None) == "init":
                        data = getattr(sdk_msg, "data", {}) or {}
                        if "session_id" in data:
                            self.sid = data["session_id"]
                elif isinstance(sdk_msg, AssistantMessage):
                    # #568: the CLI reports an API-level fault (a refusal
                    # included) as an ordinary assistant message carrying its
                    # own error prose. Only a MAIN-LOOP message is the turn's
                    # verdict — one scoped to a sub-agent
                    # (``parent_tool_use_id`` set) is that sub-agent's
                    # problem, and the turn can still answer. First one wins:
                    # the fault that ended the turn is the earliest, not the
                    # last thing on the wire. (_run_main_turn reads the same
                    # carrier the same way: change the two together.)
                    if (
                        api_error is None
                        and getattr(sdk_msg, "parent_tool_use_id", None) is None
                    ):
                        api_error = api_error_kind(sdk_msg)
                elif isinstance(sdk_msg, ResultMessage):
                    result_msg = sdk_msg
                    self.result_received = True
                    s = getattr(sdk_msg, "session_id", None)
                    if s:
                        self.sid = s
                    total = sdk_logging.result_total_cost(sdk_msg)
                    token = sdk_logging.forwarded_turn_cost.set(
                        sdk_logging.turn_cost(total, self.cost_total))
                    self.cost_total = total
                    try:
                        await on_message(sdk_msg)
                    finally:
                        sdk_logging.forwarded_turn_cost.reset(token)
                    continue
                await on_message(sdk_msg)
        except asyncio.CancelledError:
            await self._cleanup_after_cancel()
            raise
        except BaseException:
            await self._invalidate()
            raise
        return await self._end_turn(result_msg, api_error)

    async def _end_turn(self, result_msg: Any,
                        api_error: "ErrorKind | None") -> str | None:
        """The ending of a turn whose stream has been read to its result (or
        to its end), given the first API fault a frame of its main loop
        carried: the fault is raised, an error result invalidates the entry
        unless the turn was stopped, and any other turn leaves the client
        warm and returns its session id. One ending for both kinds of
        session."""
        from error_kinds import ApiErrorTurn, result_api_error_kind

        self.last_used = self._monotonic()
        # #568: the result's own stop_reason is the second carrier — read so a
        # refusal reported ONLY there (no synthesized assistant message) still
        # ends the turn honestly rather than as an empty success.
        if api_error is None:
            api_error = result_api_error_kind(result_msg)
        # #568: raise BEFORE the AR-5 text classification below — this carrier
        # NAMES the fault, where AR-5 can only pattern-match the result prose.
        # Raising here (rather than after ``turn()`` returns) is what keeps the
        # refused session from being published and the entry from going back to
        # warm: the CLI's own refusal advice is to start a new session.
        if api_error is not None:
            logger.info("turn ended by api error kind=%s", api_error.value)
            await self._invalidate()
            raise ApiErrorTurn(api_error)
        # AR-5: never leave an error-result entry warm; raise retryables.
        if result_msg is not None and getattr(result_msg, "is_error", False):
            if self.stopped:
                # The CLI ends an interrupted turn with an error result, and
                # the same client answers the next query: nothing to discard.
                self.state = "warm"
                return self.sid
            await self._invalidate()
            text = str(getattr(result_msg, "result", "") or "")
            from error_kinds import _classify_error
            from retry import RETRY_KINDS
            if _classify_error(SdkTurnError(text)) in RETRY_KINDS:
                raise SdkTurnError(text)
            self.state = "invalid"  # non-retryable: surfaced text, dead entry
            return self.sid
        self.result_ok = result_msg is not None
        self.state = "warm"
        return self.sid

    async def interrupt_turn(self) -> bool:
        """Ask the CLI to stop the turn in flight; True when it was asked.

        The turn is not cancelled: its stream ends on its own with the text
        so far and an error result, which ``run_turn_locked`` then treats as
        a stop rather than a fault. Called from outside the turn, so without
        ``self.lock`` (the turn holds it). An entry with no turn in flight
        refuses, and so does one whose turn has already received its result:
        that result is the turn's own ending, whatever it says. If the
        interrupt cannot be delivered the mark is withdrawn and the turn goes
        on as if nothing had been asked.

        In a main session only the turn Casa is running there is ever
        stopped (see _stop_main_turn)."""
        if self._tree is not None:
            return await self._stop_main_turn()
        if self.state != "in_turn" or self.result_received:
            return False
        self.stopped = True
        try:
            await asyncio.wait_for(self._client.interrupt(), timeout=2.0)
        except Exception as exc:  # noqa: BLE001 — the turn simply continues
            self.stopped = False
            logger.warning("pool client interrupt failed: %r", exc)
            return False
        return True

    async def _cleanup_after_cancel(self) -> None:
        """AR-1/AR-10: interrupt (≤2 s) then drain the aborted turn's
        buffered messages through its ResultMessage (≤5 s), shielded from
        further cancellation; ANY failure (incl. a second CancelledError)
        invalidates instead of returning the entry to warm."""
        try:
            await asyncio.shield(
                asyncio.wait_for(self._interrupt_and_drain(), timeout=7.0)
            )
            self.state = "warm"
        except BaseException:  # noqa: BLE001 — second cancel included (AR-10)
            await self._invalidate()

    async def _interrupt_and_drain(self) -> None:
        from claude_agent_sdk import ResultMessage
        await asyncio.wait_for(self._client.interrupt(), timeout=2.0)
        async for sdk_msg in self._client.receive_response():
            if isinstance(sdk_msg, ResultMessage):
                s = getattr(sdk_msg, "session_id", None)
                if s:
                    self.sid = s
                return

    async def _disconnect(self, client, what: str) -> None:
        """The ONE transport-disconnect path (#853). Records completion in
        ``_close_done`` so a second closer — ``aclose`` force-closing at the
        pool's drain timeout while this owner's disconnect is still in
        flight — JOINS it instead of returning with the transport open.

        #881: the cut runs in a task of its own, and completion is recorded
        only when ``disconnect()`` actually returned. The old shape published
        ``_close_done`` from a ``finally`` that also ran while a cancellation
        unwound through it, so a caller cancelled mid-disconnect left the
        transport open AND made every later closer join a cut nobody was
        running — measured: one disconnect start, zero completions, one live
        client, forever. A cut that was cancelled is now restarted by the
        next closer against the retained client."""
        self._cut_client = client
        await self._ensure_cut(what)

    async def _ensure_cut(self, what: str = "close") -> None:
        """Run, join, or restart the one transport cut until it completed.

        ``asyncio.wait`` never cancels its awaitable, so a joiner that is
        itself cancelled leaves the cut running for whoever comes next; and a
        cut the event loop's own final sweep cancelled is started again here,
        which is what makes a background close survive that sweep."""
        for _attempt in range(3):
            if self._cut_completed:
                return
            task = self._cut_task
            if task is None or task.done():
                task = self._cut_task = asyncio.get_running_loop().create_task(
                    self._cut(what),
                )
            await asyncio.wait({task})
            if not task.cancelled():
                return
        self._cut_abandoned = True
        logger.warning("pool client %s: transport cut cancelled repeatedly", what)

    async def _cut(self, what: str) -> None:
        client, self._cut_client = self._cut_client, None
        done = self._close_done
        if done is None or done.done():
            done = self._close_done = (
                asyncio.get_running_loop().create_future()
            )
        try:
            if client is not None:
                if self._tree is not None:
                    await self._reader_gone()
                await client.disconnect()
        except asyncio.CancelledError:
            self._cut_client = client      # not cut: leave it restartable
            raise
        except Exception as exc:  # noqa: BLE001 — best-effort
            logger.warning("pool client %s failed: %s", what, exc)
        self._cut_completed = True
        if not done.done():
            done.set_result(None)

    async def _invalidate(self) -> None:
        self.state = "invalid"
        client, self._client = self._client, None
        if self._tree is not None:
            self._retire()
        if client is not None:
            await self._disconnect(client, "disconnect")

    async def aclose(self) -> None:
        """Idempotent close. Disconnects the transport if this call owns it;
        otherwise joins a disconnect another owner (``_invalidate`` inside the
        turn, an invalidation closer, a concurrent ``aclose``) already
        started, whatever the lifecycle state.

        #866: a connect still in flight is cancelled and JOINED first. Without
        the join a connect that suppresses the cancellation completes after
        this call returned and establishes a live transport nobody owns —
        measured: one live transport, zero queries, and a close that reported
        success."""
        task = self._connect_task
        if task is not None and not task.done():
            task.cancel()
            # wait() never cancels its awaitables and never raises the task's
            # exception; it only tells us the connect has stopped being able
            # to establish a transport.
            await asyncio.wait({task})
        if self._tree is not None:
            self._retire()
        if self.state != "closed":
            client, self._client = self._client, None
            self.state = "closed"
            if client is not None:
                await self._disconnect(client, "close")
                return
        if self._cut_task is not None or self._cut_client is not None:
            # #881: join the one cut — and restart it if the loop's final
            # sweep cancelled it — rather than trusting a marker that a
            # cancelled disconnect also sets.
            await self._ensure_cut()

    # -- a role's main session: one reader for the client's whole life --------

    def _rest(self) -> None:
        """Fill the origin holder with a fresh between-turns record: what a
        call runs under while no turn of Casa's is running. Emptied first, so
        a record that cannot be built leaves nothing of the last turn's."""
        self.origin_holder.clear()
        self.cid_box.value = "-"
        if self._between_turns is None:
            return
        try:
            record = self._between_turns()
        except Exception:  # noqa: BLE001 — an empty record carries no marks
            logger.warning("main session: no between-turns record",
                           exc_info=True)
            return
        self.origin_holder.update(record)
        self.cid_box.value = str(record.get("cid") or "-")

    async def _read(self, client) -> None:
        """Read the session's stream until it ends or the reader is stopped.

        The reader never takes ``self.lock`` and never waits for a turn: a
        frame is noted, told, then handed to the turn it belongs to or
        dropped. A frame that cannot be taken in ends the reading like a
        stream that raised: after it, neither the stream facts nor whose
        turn is running could be trusted, and a turn left waiting on them
        would wait for ever."""
        error: BaseException | None = None
        try:
            async for frame in client.receive_messages():
                await self._on_frame(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — the reading has ended
            error = exc
        await self._stream_ended(error)

    async def _on_frame(self, frame: Any) -> None:
        """One frame of the stream. Before it is handed to anyone: the
        session id is taken from an ``init``, the tree's stream facts take
        the frame in, a result is costed once against the running total, and
        ``on_fact`` is told of an ``init``, a helper's start, a helper's end
        and a result, with whether the frame is in a turn of Casa's; each of
        those four marks the client as just used."""
        from claude_agent_sdk import (
            AssistantMessage, ResultMessage, SystemMessage, UserMessage,
        )

        import sdk_logging
        from error_kinds import api_error_kind, result_api_error_kind
        from role_tree import Seen

        self._delivered = True
        state = self._tree.state
        sub = self._pending
        is_result = isinstance(frame, ResultMessage)
        is_init = (isinstance(frame, SystemMessage)
                   and getattr(frame, "subtype", None) == "init")
        if is_init:
            data = getattr(frame, "data", {}) or {}
            if "session_id" in data:
                self.sid = data["session_id"]
        turn_was, private_was = state.turn, state.private
        task_id = getattr(frame, "task_id", None)
        alive_was = task_id in state.workers
        seen = state.observe(frame)
        cost: float | None = None
        if is_result:
            total = sdk_logging.result_total_cost(frame)
            cost = sdk_logging.turn_cost(total, self.cost_total)
            self.cost_total = total
        # A turn that began after Casa's write and ends without echoing it,
        # in an error or carrying an API fault (on a frame of its main loop
        # or as its result's stop reason, whatever the result's error flag
        # says), is the answer to that write, unless something shows the turn
        # to be somebody else's.
        fault_of_his = (
            is_result and sub is not None and self._candidate_of_his(sub)
            and sub.compaction is None
            and _origin_kind(frame) not in _PRIVATE_KINDS
            and (bool(getattr(frame, "is_error", False)) or sub.fault
                 or result_api_error_kind(frame) is not None)
        )
        if is_result:
            casa = turn_was == "casa" or fault_of_his
        else:
            casa = state.turn == "casa"
        if is_init or is_result or alive_was != (task_id in state.workers):
            # the session's last use, for the idle sweep and the caps: a turn
            # the SDK started, or a helper's end, is a use as much as a turn
            # of Casa's
            self.last_used = self._monotonic()
            await self._tell(frame, cost, casa)

        root = getattr(frame, "parent_tool_use_id", None) is None
        echoed = None
        if root and isinstance(frame, UserMessage):
            echoed = getattr(frame, "uuid", None)
            if echoed in self._written:
                self._written.discard(echoed)
            else:
                echoed = None
        if is_init and turn_was != "casa":
            # A turn begins. Until it echoes a message Casa wrote it is a
            # turn the SDK started, with a record of its own.
            self._rest()
        if self._pending is not sub:
            sub = None              # that turn of Casa's ended meanwhile
        if (sub is not None and sub.compaction == _COMPACTING
                and isinstance(frame, SystemMessage)
                and getattr(frame, "subtype", None) == "status"):
            # The CLI ends every compaction it runs with a status frame
            # that says how it went.
            outcome = (getattr(frame, "data", {}) or {}).get("compact_result")
            if outcome == "success":
                sub.compaction = _COMPACTED
            elif outcome == "failed":
                sub.compaction = _NOT_COMPACTED
                self._not_compacted("the CLI reported it failed")
        if (sub is not None and sub.compaction is not None
                and (is_result or echoed == sub.uuid)):
            # The compaction's turn is over: a result before his echo is
            # its own, whatever it says, and his echo comes after it.
            if sub.compaction == _COMPACTING:
                self._not_compacted("no outcome was reported")
            sub.compaction = None
            if is_result:
                sub.in_turn = False
                sub.held.clear()     # and nothing below takes it for his
        if sub is None or sub.stage == _WAITING:
            pass                    # nobody is waiting for this frame
        elif sub.stage == _TAKEN_UP:
            if is_result:
                self._end_his_turn(sub, frame, cost, private_was)
            elif root:
                sub.hand(frame)
        elif echoed == sub.uuid:
            self._take_up(sub, frame)
        elif is_init:
            # Every turn that begins while the message waits for its echo may
            # be the one that takes it up: its init is handed over at once,
            # its other frames are held.
            sub.in_turn = True
            sub.foreign = False
            sub.fault = False
            sub.held.clear()
            sub.hand(frame)
        elif sub.in_turn:
            if is_result:
                if fault_of_his:
                    for held in sub.held:
                        sub.hand(held)
                    self._end_his_turn(sub, frame, cost, False)
                sub.in_turn = False
                sub.held.clear()
            elif root:
                if echoed is not None or Seen.PRIVATE in seen:
                    # Somebody else's turn: nothing of it is kept.
                    sub.foreign = True
                    sub.held.clear()
                if not sub.foreign:
                    if (isinstance(frame, AssistantMessage)
                            and api_error_kind(frame) is not None):
                        sub.fault = True
                    sub.held.append(frame)
        if is_result:
            waiting = self._pending
            if waiting is not None and waiting.stage == _WAITING:
                waiting.wake.set()

    @staticmethod
    def _candidate_of_his(sub: _Submission) -> bool:
        """Is the running turn one that began after the write of *sub*, has
        not echoed it, and has shown nothing that makes it somebody else's?
        Such a turn is taken to be the answer to that write."""
        return sub.stage == _WRITTEN and sub.in_turn and not sub.foreign

    async def _tell(self, frame: Any, cost: float | None, casa: bool) -> None:
        if self._on_fact is None:
            return
        try:
            await self._on_fact(frame, cost, casa)
        except Exception:  # noqa: BLE001 — bookkeeping never ends the reader
            logger.warning("main session: a stream fact was not recorded",
                           exc_info=True)

    def _take_up(self, sub: _Submission, frame: Any) -> None:
        """The stream echoes the message Casa wrote: from this frame to the
        next result the running turn is Casa's, under the turn's own record.
        What that turn held before the echo is not."""
        sub.stage = _TAKEN_UP
        sub.held.clear()
        self.origin_holder.clear()
        self.origin_holder.update(sub.origin)
        self.cid_box.value = sub.cid
        self._tree.state.begin_casa_turn()
        sub.hand(frame)
        sub.settled.set()
        if sub.stop and self._client is not None:
            sub.stop = False
            self._aside(self._interrupt_taken_up(self._client))

    def _end_his_turn(self, sub: _Submission, frame: Any,
                      cost: float | None, private_was: bool) -> None:
        """Hand over the result that ends the turn of Casa's, with the cost
        it was given; the session is between turns again."""
        sub.cost = cost
        sub.ended = True
        sub.hand(frame)
        sub.settled.set()
        self.turn_private = (
            private_was or _origin_kind(frame) in _PRIVATE_KINDS
        )
        if self._pending is sub:
            self._pending = None
        self._rest()

    @staticmethod
    def _not_compacted(why: str) -> None:
        """The compaction written ahead of a message did not succeed. The
        message is answered on the conversation as it is: the session and
        its helpers go on, and the CLI's own compaction bounds its size."""
        logger.warning("main session: the conversation was not compacted "
                       "(%s); the message is answered on it as it is", why)

    def _aside(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._asides.add(task)
        task.add_done_callback(self._asides.discard)

    async def _interrupt_taken_up(self, client) -> None:
        """The interrupt of a stop that was asked for before the message was
        taken up, sent now that the running turn is Casa's. Not awaited by
        the reader: the answer to it comes over the stream being read."""
        try:
            await asyncio.wait_for(client.interrupt(), timeout=_INTERRUPT_WAIT_S)
        except Exception as exc:  # noqa: BLE001 — the turn simply continues
            self.stopped = False
            self._alive_at_stop = {}
            logger.warning("pool client interrupt failed: %r", exc)

    async def _stream_ended(self, error: BaseException | None) -> None:
        """The stream ended by itself. A turn of Casa's that waits on it
        fails, and invalidates the client as it does; an idle client is
        closed here, so the next turn connects afresh and the pool owes this
        client no further cut. The reader is the caller: it has already
        taken itself off the list of what a close stops and waits for."""
        self._stream_over = True
        self._stream_error = error
        self._reader = None         # ending: nothing to cancel or join
        if error is not None:
            logger.warning("main session stream raised: %s", error)
        else:
            logger.info("main session stream ended")
        self._note_disconnect()
        sub = self._pending
        if sub is not None:
            self._fail(sub)
        elif self.state == "warm":
            await self.aclose()

    def _fail(self, sub: _Submission) -> None:
        sub.frames.put_nowait(_STREAM_OVER)
        sub.wake.set()
        sub.settled.set()

    def _stream_failure(self, sub: _Submission | None = None) -> BaseException:
        """What a turn fails with when the stream it waits on is gone: what
        the stream raised, else the SDK's own connection error.

        One case is told apart. The process exited, it had delivered frames
        (it was serving the conversation), and nothing of the stream was
        handed to this turn: that is a connection lost under a message that
        only waited, and it is raised as one. A caller that reads an exited
        process with nothing received as a conversation that would not
        resume would otherwise discard a conversation that was running. A
        process that exits before its first frame still raises what the
        stream raised."""
        from claude_agent_sdk import CLIConnectionError, ProcessError

        error = self._stream_error
        if error is None:
            return CLIConnectionError("the session's message stream has ended")
        if (isinstance(error, ProcessError) and self._delivered
                and (sub is None or not sub.handed)):
            lost = CLIConnectionError(
                "the session's process ended while a message waited")
            lost.__cause__ = error
            return lost
        return error

    def _note_disconnect(self) -> None:
        """Decide, once and when the disconnect is asked for, whether it cuts
        work off: a helper alive, or a turn the SDK started still running.
        A turn that is taken to answer a message Casa wrote and has not
        echoed it yet is Casa's own in the making, not such a turn: it fails
        as a turn of Casa's does. It is taken so only while nothing of a
        colleague's or a helper's has arrived since the last result: a
        completion that came in before the turn's ``init`` makes the turn
        the completion's. A reset and the process's own stop report
        nothing."""
        if self._loss_settled:
            return
        self._loss_settled = True
        state = self._tree.state
        sub = self._pending
        owed = state.turn == "sdk" and not (
            sub is not None and self._candidate_of_his(sub)
            and not state.private
        )
        if not state.workers and not owed:
            return
        if self._on_lost is None or _process_stopping():
            return
        try:
            self._on_lost()
        except Exception:  # noqa: BLE001 — never holds the close up
            logger.warning("main session: its loss was not reported",
                           exc_info=True)

    def _retire(self) -> None:
        """The client is being disconnected. Synchronous, so nothing can come
        between it and the cut that follows: the loss is decided, a turn of
        Casa's that waits on the stream fails, and the reader is told to
        stop. The cut itself waits for the reader (see _reader_gone). The
        first time, ``on_closed`` is told."""
        self._note_disconnect()
        on_closed, self._on_closed = self._on_closed, None
        if on_closed is not None:
            try:
                on_closed()
            except Exception:  # noqa: BLE001 — never holds the close up
                logger.warning("main session: its close was not recorded",
                               exc_info=True)
        self._stream_over = True
        sub = self._pending
        if sub is not None:
            self._fail(sub)
        current = asyncio.current_task()
        if self._reader is current:
            # Asked from inside the reader (a fact's handler closed the
            # client): it cannot be waited for by the cut it is waiting on.
            self._reader = None
        for task in (self._reader, *self._asides):
            if task is not None and task is not current and not task.done():
                task.cancel()

    async def _reader_gone(self) -> None:
        """Wait until the reader has stopped: the transport is cut only when
        nothing reads it any more."""
        tasks = {
            task for task in (self._reader, *self._asides)
            if task is not None and not task.done()
        }
        if tasks:
            await asyncio.wait(tasks)

    async def _write(self, text: str, *, uuid: str | None = None) -> str:
        """Write one line into the session and return the uuid its echo is
        known by."""
        import task_input

        mark = uuid or str(uuid_mod.uuid4())
        self._written.add(mark)
        await task_input.write(self._client, text, uuid=mark)
        return mark

    async def _run_main_turn(
        self, prompt: str, *, origin: dict, cid: str,
        on_message: Callable[[Any], Awaitable[None]],
        compact: bool = False, stop_key: str = "-",
    ) -> str | None:
        """Run one turn Casa starts in a main session. Caller holds
        ``self.lock``.

        The message waits, unwritten and for as long as it takes, until no
        turn is running; it is then written with a uuid. The origin holder is
        not touched: until the stream echoes that uuid, any call that runs
        belongs to someone else. From the echo to the next result the reader
        hands every frame that is not a helper's to this loop, which treats
        it as ``run_turn_locked`` treats a frame, and so to ``on_message``.
        The ``init`` of each turn that begins after the write is handed over
        at once, before it is known whose turn it is.

        With *compact*, :data:`COMPACT_LINE` is written right before the
        message, with no wait between. The CLI runs the compaction as a turn
        of its own, ahead of the message, and that turn echoes another line
        of Casa's, so nothing of it is the message's, and any result before
        the message's echo is the compaction's own. A compaction that does
        not succeed is logged, and the message is answered on the
        conversation as it is.

        A stop that reached the turn notes which helpers were alive then;
        when the turn ran (its message was written), the ones that have
        ended by its end are in ``stop_ended``."""
        from claude_agent_sdk import AssistantMessage, ResultMessage

        import sdk_logging
        from error_kinds import ErrorKind, api_error_kind

        if self._stream_over:
            # The stream ended as this turn was on its way in.
            await self._invalidate()
            raise self._stream_failure()
        assert self.state == "warm", f"run_turn on state={self.state}"
        self.state = "in_turn"
        self.stopped = False
        self.result_received = False
        self.result_ok = False
        self.turn_private = False
        self._alive_at_stop = {}
        self.stop_ended = ()
        self.last_used = self._monotonic()
        sub = self._pending = _Submission(origin, cid or "-", stop_key)
        result_msg = None
        api_error: ErrorKind | None = None
        try:
            if not await self._write_when_quiet(sub, prompt, compact=compact):
                # Stopped where it waited: nothing was written, and the turn
                # ends as a stopped turn with no text.
                self.last_used = self._monotonic()
                await self._warm_again()
                return self.sid
            while result_msg is None:
                sdk_msg = await sub.frames.get()
                if sdk_msg is _STREAM_OVER:
                    raise self._stream_failure(sub)
                if isinstance(sdk_msg, AssistantMessage):
                    # First main-loop fault wins. (run_turn_locked reads the
                    # same carrier the same way: change the two together.)
                    if (
                        api_error is None
                        and getattr(sdk_msg, "parent_tool_use_id", None) is None
                    ):
                        api_error = api_error_kind(sdk_msg)
                elif isinstance(sdk_msg, ResultMessage):
                    result_msg = sdk_msg
                    self.result_received = True
                    s = getattr(sdk_msg, "session_id", None)
                    if s:
                        self.sid = s
                    # The reader costed this result when it read it.
                    token = sdk_logging.forwarded_turn_cost.set(sub.cost)
                    try:
                        await on_message(sdk_msg)
                    finally:
                        sdk_logging.forwarded_turn_cost.reset(token)
                    continue
                await on_message(sdk_msg)
        except asyncio.CancelledError:
            await self._cleanup_main_cancel(sub)
            raise
        except BaseException:
            await self._invalidate()
            raise
        finally:
            if self._pending is sub:
                self._pending = None
        alive = self._tree.state.workers
        self.stop_ended = tuple(
            helper.description for task_id, helper in self._alive_at_stop.items()
            if task_id not in alive)
        sid = await self._end_turn(result_msg, api_error)
        if self.state == "warm":
            # The stream may have ended while the turn was finishing.
            await self._warm_again()
        return sid

    async def _write_when_quiet(self, sub: _Submission, prompt: str, *,
                                compact: bool = False) -> bool:
        """Wait until no turn is running, then write the message, with
        *compact* the compaction line right before it. False when a stop
        cancelled it where it waited. Finding the session quiet and marking
        the message written are one step with no await between, so every
        turn that begins afterwards is seen as beginning after it."""
        state = self._tree.state
        while True:
            if sub.stop:
                return False
            if self._stream_over:
                raise self._stream_failure(sub)
            if state.quiet:
                break
            sub.wake.clear()
            await sub.wake.wait()
        sub.stage = _WRITTEN
        if compact:
            sub.compaction = _COMPACTING
            await self._write(COMPACT_LINE)
        sub.sent = True
        await self._write(prompt, uuid=sub.uuid)
        return True

    async def _warm_again(self) -> None:
        """Back to warm after a turn, unless the stream ended meanwhile."""
        if self._stream_over:
            await self._invalidate()
        else:
            self.state = "warm"

    async def _stop_main_turn(self) -> bool:
        """Stop the turn Casa is running in a main session, and no other.

        Not written yet: it is cancelled where it waits and nothing is
        written. Written and not taken up: the interrupt is sent when its
        echo arrives, since the turn running until then is someone else's.
        Taken up: the interrupt is sent now. The helpers alive at the stop
        are noted (see ``stop_ended``)."""
        sub = self._pending
        if self.state != "in_turn" or sub is None:
            return False            # none running, or its result has come
        if sub.stage == _TAKEN_UP and self._tree.state.turn != "casa":
            # Its result has been read and is being told: whatever runs now
            # is not this turn.
            return False
        self.stopped = True
        self._alive_at_stop = dict(self._tree.state.workers)
        if sub.stage != _TAKEN_UP:
            sub.stop = True
            sub.wake.set()
            return True
        try:
            await asyncio.wait_for(self._client.interrupt(),
                                   timeout=_INTERRUPT_WAIT_S)
        except Exception as exc:  # noqa: BLE001 — the turn simply continues
            self.stopped = False
            self._alive_at_stop = {}
            logger.warning("pool client interrupt failed: %r", exc)
            return False
        return True

    async def _cleanup_main_cancel(self, sub: _Submission) -> None:
        """A cancelled turn in a main session. Its message not written:
        nothing to undo (a compaction written ahead of it runs on as a turn
        of the session's own). Otherwise the turn is interrupted and read out
        to its result through the reader, shielded from further
        cancellation; any failure, a timeout and a second cancellation
        included, invalidates the client instead of returning it to warm."""
        if sub.stage == _WAITING or not sub.sent:
            await self._warm_again()
            return
        sub.stop = False            # this cleanup sends the one interrupt
        work = asyncio.ensure_future(self._undo(sub))
        try:
            await asyncio.shield(work)
            await self._warm_again()
        except BaseException:  # noqa: BLE001 — second cancel included
            work.cancel()
            await self._invalidate()

    async def _undo(self, sub: _Submission) -> None:
        if self.result_received:
            # The turn took its result, and logged its end, before it was
            # cancelled: nothing to interrupt or read out.
            return
        if sub.stage == _WRITTEN:
            await asyncio.wait_for(sub.settled.wait(), timeout=_ECHO_WAIT_S)
        if not sub.ended:
            await asyncio.wait_for(self._client.interrupt(),
                                   timeout=_INTERRUPT_WAIT_S)
        await asyncio.wait_for(self._read_out(sub), timeout=_DRAIN_WAIT_S)

    async def _read_out(self, sub: _Submission) -> None:
        """Read the cancelled turn *sub* to its result. The turn itself
        never sees that result, so its end is logged here, once, with the
        cost the reader gave it."""
        from claude_agent_sdk import ResultMessage

        import sdk_logging
        while True:
            sdk_msg = await sub.frames.get()
            if sdk_msg is _STREAM_OVER:
                raise self._stream_failure(sub)
            if isinstance(sdk_msg, ResultMessage):
                s = getattr(sdk_msg, "session_id", None)
                if s:
                    self.sid = s
                sdk_logging.log_turn_done(
                    sdk_msg, started_ms=sub.started_ms, cost_usd=sub.cost)
                return


def _env_int(name: str, default: int, *, min_value: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Invalid %s=%r; using default %d", name, raw, default)
        return default
    return max(value, min_value)


class PoolTurnResult(NamedTuple):
    sid: str | None
    resume_sid: str | None
    is_fresh: bool
    #: a stop was requested before the turn's result arrived
    #: (``interrupt_turns``); the text may still be complete, as the model can
    #: finish while the request is on its way
    stopped: bool = False
    #: in a role's main session, a colleague's message or a helper's
    #: completion shared the turn (``ManagedSdkClient.turn_private``), read
    #: while the turn still held the entry
    private: bool = False
    #: in a role's main session, a stopped turn: the description of each
    #: helper alive at the stop that had ended by the turn's end
    #: (``ManagedSdkClient.stop_ended``)
    stop_ended: tuple[str, ...] = ()


class DrainOwner(NamedTuple):
    """#853: who is draining an entry that has left ``_entries``. ``closer``
    is the ``invalidate_all`` close task that owns it, or ``None`` when an
    ``aclose`` drain loop does. The class matters: a concurrent second
    ``aclose`` must never treat another drain loop's live entry as a closer
    that timed out (that would force-close it before ITS window)."""
    key: str
    closer: "asyncio.Task | None"


def _no_force_close_hook(key: str, entry: "ManagedSdkClient") -> None:
    """Default ``SdkClientPool.on_force_close``: nothing to record."""


class SdkClientPool:
    """Per-Agent cache of warm conversation clients, keyed by channel_key.

    The SessionRegistry stays authoritative: the resume decision is derived
    INSIDE turn(), under the entry's serialization (AR-3), from a fresh
    registry read — so /new, freshness expiry, sid drift, and interleaved
    turns can never fork a conversation or reuse a stale client."""

    _instances: "list[SdkClientPool]" = []   # fleet accounting (Task 6)

    def __init__(self, session_registry, *, decide, origin_ctxvar, cid_ctxvar,
                 freshness=None, make_client=None,
                 monotonic=time.monotonic, wall_now=None,
                 on_force_close=None) -> None:
        if freshness is None:
            from session_registry import freshness_window as freshness
        self._registry = session_registry
        self._decide = decide
        self._origin_ctxvar = origin_ctxvar
        self._cid_ctxvar = cid_ctxvar
        self._freshness = freshness
        self._make_client = make_client
        self._monotonic = monotonic
        self._wall_now = wall_now or (lambda: datetime.now(timezone.utc))
        self._entries: dict[str, ManagedSdkClient] = {}
        self._invalidation_barriers: dict[
            str, asyncio.Future[None]
        ] = {}
        self._invalidation_groups: set[asyncio.Future[Any]] = set()
        # #319: per-key in-flight invalidation close workers. close_key (the
        # /new reset hook) awaits these so a reset joins the old generation's
        # FULL close — the disconnect is what flushes the transcript (AR-4) —
        # not just its turn-lock handoff barrier. A set per key tolerates
        # overlapping invalidate_all() generations.
        self._invalidation_closes: dict[str, set[asyncio.Task]] = {}
        # #881: every client this pool has OPENED, until its transport cut has
        # settled. Recording per removal site was tried and cut: four separate
        # routes were found that such a record does not reach (a reset or an
        # eviction cancelled between its map removal and its close; an
        # invalidation worker the loop's final sweep cancels, whose done
        # callback discards its drain record; the warm-replacement flush inside
        # turn()). One registry, written where the pool opens a client and
        # emptied only by a settled cut, covers every route by construction —
        # including routes nobody has enumerated yet. Every close enumerates
        # it; _draining and the #853 orphan arm are untouched by it.
        self._opened: dict[ManagedSdkClient, str] = {}
        # #853: every entry that has left _entries but is not yet closed —
        # owned by an invalidation closer or by an aclose drain loop — so that
        # aclose can SEE (and force-close at the drain timeout) what a closer
        # owns, and a later caller can enumerate what is still draining.
        self._draining: dict[ManagedSdkClient, DrainOwner] = {}
        # #853: fired by _force_close, synchronously, BEFORE the transport is
        # cut — a seam for a consumer to record why an in-flight turn is about
        # to be interrupted. Exceptions it raises are contained. Injected, so
        # the pool imports nothing of its consumers.
        self.on_force_close = on_force_close or _no_force_close_hook
        self._pool_lock = asyncio.Lock()
        self._closing = False
        self._sweeper: asyncio.Task | None = None
        self.max_per_agent = _env_int("SDK_POOL_MAX_PER_AGENT", 4)
        self.idle_seconds = float(_env_int("SDK_POOL_IDLE_SECONDS", 1800))
        self.max_age_seconds = float(_env_int("SDK_POOL_MAX_AGE_SECONDS", 43200))
        SdkClientPool._instances.append(self)

    def stats(self) -> dict:
        return {"entries": len(self._entries), "closing": self._closing}

    async def turn(self, *, channel_key: str, channel: str, prompt: str,
                   origin: dict, cid: str, build_options,
                   on_message,
                   on_ran: Callable[[], None] | None = None,
                   on_success: Callable[[str], Awaitable[None]] | None = None,
                   on_decision: Callable[[str | None, bool, int | None], None] | None = None,
                   binding_digest: str = "",
                   env_generation: int = 0,
                   tree_factory: Callable[[], dict] | None = None,
                   stop_key: str | None = None,
                   ) -> PoolTurnResult:
        """Run one serialized turn and publish its returned session id.

        ``stop_key`` is what :func:`interrupt_turns` finds the turn by while
        it is in flight; without one it is found by ``cid``.

        ``tree_factory``, given for a turn in a role's main session, returns
        the keyword arguments that make a client the client of one (``tree``,
        ``between_turns``, ``on_fact``, ``on_lost``, ``on_closed``); it is
        called when a client is built, after its options. A warm client
        built the other way is not reused.

        ``env_generation`` is how often the plugin environment has changed
        (``plugin_env_conf.applied_generation``). A warm client built at
        another count is replaced, resuming its conversation, unless it has
        work in flight: then it is kept, on the settings it started with.

        When provided, ``on_ran`` is called once, before ``on_success``,
        when the turn ended with a result the client took as a success
        (``ManagedSdkClient.result_ok``): the verdict on the turn itself, which
        nothing after it (publishing the session, bookkeeping) changes.

        When provided, ``on_success`` is awaited exactly once when the SDK
        turn returns a non-None session id. It runs while the
        per-key entry lock is still held so publication completes before
        turn/invalidation handoff. The callback must therefore be fast and
        non-reentrant into this pool (a same-key turn would deadlock).
        Callback exceptions and cancellation propagate and drop the
        unpublished client generation.
        """
        self._ensure_sweeper()
        for _attempt in (1, 2):                      # AR-7: one silent retry
            if self._closing:
                raise PoolClosing("pool closing")
            entry = await self._entry_stub(channel_key)
            result: PoolTurnResult | None = None
            async with entry.lock:
                if self._entries.get(channel_key) is not entry:
                    continue                          # replaced/evicted; retry
                if entry.state not in ("new", "warm"):
                    async with self._pool_lock:
                        if self._entries.get(channel_key) is entry:
                            del self._entries[channel_key]
                    continue
                # --- decision UNDER the entry lock (AR-3) ---
                reg_entry = self._registry.get(channel_key)
                # #526: the registration generation belonging to exactly this
                # entry snapshot — same no-await block, so a caller's guarded
                # clear can tell a later (even same-sid) re-registration apart.
                reg_generation = self._registry.generation(channel_key)
                decision = self._decide(
                    channel, reg_entry, self._wall_now(),
                )
                # #290: while a reset holds a retirement claim on this key,
                # steer the turn to a FRESH session instead of the dying sid.
                # Checked in the pool, not the decide callback, so no pool
                # user can exist without the steer; duck-typed so registry
                # fakes without claims are unaffected.
                _retiring = getattr(self._registry, "retirement_pending", None)
                if _retiring is not None and _retiring(channel_key):
                    decision = dataclasses.replace(
                        decision, action="new", resume_sid=None,
                        old=None, reason="retiring",
                    )
                resume_sid = (
                    decision.resume_sid if decision.action == "resume" else None
                )
                compact = self._compacts(entry, decision, binding_digest,
                                         tree_factory)
                if compact:
                    # A main quiet past its window keeps its conversation
                    # while it has work in flight: starting afresh would end
                    # its helpers. The turn compacts it in place, ahead of
                    # its message, once the session is quiet.
                    logger.info("pool: %s quiet past its window with work in "
                                "flight; its conversation is kept and compacted "
                                "ahead of the message", channel_key)
                    resume_sid = entry.sid
                is_fresh = resume_sid is None
                # Finding 2 (final-review): record the decision even when the
                # turn is a warm reuse (which skips build_options / _build
                # below) — otherwise a caller-side "last resume sid" tracker
                # fed only from build_options misses warm-reuse turns, and a
                # non-retryable failure on one can't tell the stale-resume
                # fallback which sid was in play.
                if on_decision is not None:
                    on_decision(resume_sid, is_fresh, reg_generation)
                # Task 9: a warm client is reusable only when the incoming
                # turn's binding_digest matches the identity it was built for —
                # defense-in-depth on top of the registry-level resume gate.
                reusable = (
                    entry.state == "warm"
                    and not is_fresh
                    and entry.sid == resume_sid
                    and entry.binding_digest == binding_digest
                    # A main session's options and its reader are fixed at
                    # connect: a client built for the other kind of session
                    # is closed below like any stale one.
                    and entry.is_main == (tree_factory is not None)
                    # A client's process keeps the plugin environment it
                    # connected with. One built before the last change is
                    # replaced, resuming its conversation, unless that would
                    # cut work in flight.
                    and (entry.env_generation == env_generation
                         or entry.work_in_flight)
                )
                if reusable and entry.env_generation != env_generation:
                    logger.info("pool: %s keeps the plugin settings it started "
                                "with while it has work in flight", channel_key)
                if not reusable:
                    if entry.state == "warm":
                        await entry.aclose()
                    options = await build_options(is_fresh, resume_sid)
                    fresh_client = ManagedSdkClient(
                        options,
                        origin_ctxvar=self._origin_ctxvar,
                        cid_ctxvar=self._cid_ctxvar,
                        make_client=self._make_client or _default_make_client,
                        monotonic=self._monotonic,
                        binding_digest=binding_digest,
                        env_generation=env_generation,
                        **(tree_factory() if tree_factory is not None else {}),
                    )
                    fresh_client.lock = entry.lock    # keep the held lock
                    fresh_client.sid = resume_sid
                    # #866: RESERVE this generation in the map BEFORE
                    # connecting, and never re-create that membership
                    # afterwards. Every close path removes its target from
                    # _entries under _pool_lock and only then awaits the entry
                    # lock, so a client opened while the key was unreserved
                    # was invisible to a close that had already enumerated —
                    # it closed the transportless stub, returned, and left a
                    # live client and its CLI subprocess with no reclaim path.
                    # Reserving first puts every client the pool opens inside
                    # the enumeration of any close that follows (INV-TURN-011).
                    # This is a REPLACEMENT, not an addition: one map entry and
                    # one lock per key, so a drain pass never meets the same
                    # lock twice.
                    reserved = False
                    async with self._pool_lock:
                        if (not self._closing
                                and self._entries.get(channel_key) is entry):
                            self._entries[channel_key] = fresh_client
                            # #881: the same non-awaiting critical section, so
                            # a close sees the reservation and the registry
                            # wholly or not at all.
                            self._opened[fresh_client] = channel_key
                            self._forget_settled()
                            reserved = True
                    if not reserved:
                        continue      # a close took the key; nothing is open
                    entry = fresh_client
                    connect_started_ms = self._monotonic() * 1000
                    try:
                        await fresh_client.open()
                    except BaseException:
                        # The reservation must not outlive a failed connect.
                        await self._drop(channel_key, fresh_client)
                        raise
                    # Finding 4 (final-review): one INFO per successful cold
                    # connect; warm reuse stays silent (hot path).
                    logger.info(
                        "pool cold connect key=%s resume=%s ms=%d",
                        channel_key,
                        bool(resume_sid),
                        int(self._monotonic() * 1000 - connect_started_ms),
                    )
                    # #866: a close may have taken the reservation while the
                    # connect was in flight. It owns this client and is
                    # blocked on the lock we still hold, so hand it over
                    # closed rather than querying a generation something
                    # already retired. _drop is the with-the-lock-held close
                    # helper and is generation-checked, so it removes the key
                    # only in the one case where the key is still ours (the
                    # window between aclose's unlocked _closing write and its
                    # snapshot).
                    still_ours = False
                    async with self._pool_lock:
                        if (not self._closing
                                and self._entries.get(channel_key)
                                is fresh_client):
                            still_ours = True
                    if not still_ours:
                        await self._drop(channel_key, fresh_client)
                        continue
                if decision.action == "resume":
                    await self._registry.touch(channel_key)
                publishing = False
                try:
                    sid = await entry.run_turn_locked(
                        prompt, origin=origin, cid=cid, on_message=on_message,
                        compact=compact, stop_key=stop_key,
                    )
                    if entry.result_ok and on_ran is not None:
                        on_ran()
                    if sid is not None and on_success is not None:
                        # Publish the result before the entry lock can hand off
                        # to another turn or an invalidation generation.
                        publishing = True
                        publish_started_ms = self._monotonic() * 1000
                        publish_ok = False
                        try:
                            await on_success(sid)
                            publish_ok = True
                        finally:
                            logger.info(
                                "pool session publish ok=%s ms=%d",
                                publish_ok,
                                int(
                                    self._monotonic() * 1000
                                    - publish_started_ms
                                ),
                            )
                        publishing = False
                except asyncio.CancelledError:
                    if publishing or entry.state != "warm":
                        # A warm client whose sid was not successfully
                        # published is unsafe to reuse. Cancellation inside
                        # run_turn_locked retains its existing warm-reuse
                        # behavior when the SDK interrupt/drain succeeds.
                        await self._drop(channel_key, entry)
                    raise
                except BaseException:
                    await self._drop(channel_key, entry)
                    raise
                if entry.state != "warm":             # AR-5 non-retryable path
                    await self._drop(channel_key, entry)
                result = PoolTurnResult(sid=sid, resume_sid=resume_sid,
                                        is_fresh=is_fresh,
                                        stopped=entry.stopped,
                                        private=entry.turn_private,
                                        stop_ended=entry.stop_ended)
            if result is not None:
                await self._enforce_caps(channel_key)  # outside entry.lock
                return result
        # #882 (diff review): both attempts can be spent WITHOUT meeting the
        # loop-head closing check — a reset takes attempt 1's entry, a close
        # takes attempt 2's reservation, and the second `continue` falls
        # straight out of the loop. The refusal is then a teardown wearing the
        # transient refusal's name, and the agent's fallback serves the turn on
        # the bypass after the stop. Reported as: 1 client constructed, 1
        # query, 1 answer, after shutdown completed.
        if self._closing:
            raise PoolClosing("pool closing")
        raise PoolUnavailable("entry unstable after retry")

    @staticmethod
    def _compacts(entry: ManagedSdkClient, decision: Any, binding_digest: str,
                  tree_factory: Any) -> bool:
        """Is this turn the one that compacts a main's conversation in place?
        Only when the conversation has expired and nothing else stands
        against resuming it, the turn is a main's, and the warm client of
        that same conversation, built for this identity, has work in flight.
        In every other case the decision stands."""
        old = getattr(decision, "old", None)
        return (decision.action == "new" and decision.reason == "expired"
                and tree_factory is not None and entry.is_main
                and entry.state == "warm" and entry.work_in_flight
                and old is not None and entry.sid == old.sdk_session_id
                and entry.binding_digest == binding_digest)

    async def _entry_stub(self, channel_key: str) -> ManagedSdkClient:
        while True:
            async with self._pool_lock:
                if self._closing:
                    raise PoolClosing("pool closing")
                barrier = self._invalidation_barriers.get(channel_key)
                if barrier is None:
                    entry = self._entries.get(channel_key)
                    if entry is None:
                        entry = ManagedSdkClient(
                            None,
                            origin_ctxvar=self._origin_ctxvar,
                            cid_ctxvar=self._cid_ctxvar,
                            make_client=(
                                self._make_client or _default_make_client
                            ),
                            monotonic=self._monotonic,
                        )
                        self._entries[channel_key] = entry
                    return entry
            # Never hold the global pool lock while an old same-key turn
            # drains. Other keys remain free to construct/reuse entries. The
            # Future is shared, so one cancelled waiter must not cancel the
            # handoff signal for every other waiter.
            await asyncio.shield(barrier)

    async def _release_invalidation_barrier(
        self,
        channel_key: str,
        barrier: asyncio.Future[None],
    ) -> None:
        """Resolve only the invalidation generation that owns ``barrier``."""
        release = False
        async with self._pool_lock:
            if self._invalidation_barriers.get(channel_key) is barrier:
                del self._invalidation_barriers[channel_key]
                release = True
        if release and not barrier.done():
            barrier.set_result(None)

    async def _drop(self, channel_key: str, entry: ManagedSdkClient) -> None:
        """Generation-checked invalidate: only removes THIS entry object.

        Locking contract: caller already holds ``entry.lock`` (the only
        callers are the in-turn failure/non-retryable paths inside
        ``turn()``) — this must NOT try to acquire it again, that would
        deadlock against itself."""
        async with self._pool_lock:
            if self._entries.get(channel_key) is entry:
                del self._entries[channel_key]
        await entry.aclose()

    async def _evict(self, channel_key: str, entry: ManagedSdkClient) -> None:
        """Generation-checked pop + lock-guarded close (AR-7).

        Locking contract: caller must NOT hold ``entry.lock`` — this is
        the eviction path for callers outside the entry's own turn (LRU
        cap enforcement, idle/max-age sweep). It removes the entry from
        the dict under the pool lock first (so no new turn can pick it
        up), then acquires the entry's own lock before closing — this
        blocks until any in-flight turn holding the lock (e.g. the
        warm-window between resume-touch and run_turn_locked flipping
        the state to "in_turn") has released it, so a close can never
        race a turn already using this entry."""
        async with self._pool_lock:
            if self._entries.get(channel_key) is not entry:
                return
            del self._entries[channel_key]
        async with entry.lock:
            await entry.aclose()

    def _discard_invalidation_close(
        self, key: str, entry: "ManagedSdkClient", task: asyncio.Task,
    ) -> None:
        tasks = self._invalidation_closes.get(key)
        if tasks is not None:
            tasks.discard(task)
            if not tasks:
                del self._invalidation_closes[key]
        if self._draining.get(entry) is not None and self._draining[entry].closer is task:
            del self._draining[entry]

    async def _force_close(self, key: str, entry: "ManagedSdkClient") -> None:
        """The ONE force-close site (#853): an entry whose lock is still held
        when the drain timeout expires is disconnected from OUTSIDE its lock.
        Fires ``on_force_close`` first so a cause can be recorded before the
        transport cut ends the turn; a raising hook is logged and never
        unwinds ``aclose`` (it would leave every remaining entry open — the
        defect this helper exists to close). ``entry.aclose()`` is idempotent
        and joins a disconnect already in flight."""
        logger.warning(
            "pool aclose: drain timeout on %s; force close (transport=%s)",
            key, entry.has_transport,
        )
        try:
            self.on_force_close(key, entry)
        except Exception:  # noqa: BLE001 — a hook must not hold the pool open
            logger.warning(
                "pool aclose: on_force_close hook raised on %s", key, exc_info=True,
            )
        await entry.aclose()

    async def close_key(self, channel_key: str, *, reset: bool = False,
                        only: "ManagedSdkClient | None" = None) -> list[str]:
        """AR-4 reset-hook target: close (flush) the key's warm client.

        ``reset`` says the conversation itself is being reset: a main session
        closed for that reports no loss of the work that ends with it, whether
        this call closes it or joins a close already under way.

        ``only`` names the one client this call may close: when the key holds
        another client, or none, it is left as it is and nothing is returned.

        Returns the description of each helper of a main that was alive when
        this call closed its client, under the entry's lock, so a helper that
        a turn still running started is among them; none otherwise.

        #319: joins any in-flight ``invalidate_all()`` generation for this key
        before returning. The old contract popped the entry and returned
        instantly when invalidation had already removed it — so a /new reset
        could save/remove the session BEFORE the old client's turn ended and
        its transport closed (the disconnect is what flushes the transcript,
        AR-4), letting the finishing turn resurrect the just-reset session.
        Unlike a replacement turn (which only waits for the lock-handoff
        barrier), a reset waits for the old generation's close to COMPLETE."""
        while True:
            closing = tuple(self._invalidation_closes.get(channel_key) or ())
            if reset:
                for draining, owner in self._draining.items():
                    if owner.key == channel_key:
                        draining.mark_reset()
            if closing:
                # wait() never cancels the shared close workers, and the
                # shield keeps a cancelled caller's CancelledError from
                # propagating into them. It does NOT make a cancelled caller
                # wait out the flush — cancellation aborts close_key
                # immediately, which aborts the whole reset (reset_channel
                # reads the transcript only after this returns), so an
                # unflushed transcript is never read on that path.
                await asyncio.shield(asyncio.wait(closing))
                continue
            async with self._pool_lock:
                if self._invalidation_barriers.get(channel_key) is None:
                    if (only is not None
                            and self._entries.get(channel_key) is not only):
                        return []
                    entry = self._entries.pop(channel_key, None)
                    break
            # A barrier without a close worker is only the synchronous window
            # inside invalidate_all(); loop back and pick up its close task.
            await asyncio.sleep(0)
        ended: list[str] = []
        if entry is not None:
            if reset:
                entry.mark_reset()
            async with entry.lock:
                ended = entry.helpers_alive()
                await entry.aclose()
        return ended

    async def invalidate_all(self) -> None:
        """Drop the current entry generation without shutting down the pool.

        A per-key handoff barrier prevents a replacement client from starting
        while the removed generation still owns its turn lock. The barrier is
        released as soon as that lock transfers to this invalidation, before
        transport close, so a slow disconnect stays off the new turn's path.
        """
        async with self._pool_lock:
            entries = dict(self._entries)
            self._entries.clear()
            loop = asyncio.get_running_loop()
            barriers = {}
            for key in entries:
                barrier = loop.create_future()
                self._invalidation_barriers[key] = barrier
                barriers[key] = barrier

        async def _close(
            key: str,
            entry: ManagedSdkClient,
            barrier: asyncio.Future[None],
        ) -> None:
            try:
                async with entry.lock:
                    # The prior turn has ended. Allow the replacement to
                    # connect now; it need not wait for a slow disconnect.
                    await self._release_invalidation_barrier(key, barrier)
                    await entry.aclose()
            finally:
                # Cancellation/close races must never strand future turns.
                await asyncio.shield(
                    self._release_invalidation_barrier(key, barrier)
                )

        # #319: register each close worker per key so close_key can join the
        # full flush. Created synchronously after the barrier install above
        # (no suspension between), so a reset that saw the barrier always
        # finds the close task on its next loop iteration.
        close_tasks = []
        for key, entry in entries.items():
            task = asyncio.create_task(_close(key, entry, barriers[key]))
            self._invalidation_closes.setdefault(key, set()).add(task)
            # #853: same synchronous run as the pop above — an aclose snapshot
            # (under _pool_lock) sees a generation wholly or not at all.
            self._draining[entry] = DrainOwner(key, task)
            task.add_done_callback(
                lambda t, _key=key, _entry=entry:
                    self._discard_invalidation_close(_key, _entry, t)
            )
            close_tasks.append(task)
        close_group = asyncio.gather(*close_tasks, return_exceptions=True)
        # Caller cancellation must not cancel the lock-handoff workers: doing
        # so would either strand the barrier or release it while the old turn
        # still owns the lock. Keep the shielded group strongly referenced
        # until every old generation has transferred ownership and closed.
        self._invalidation_groups.add(close_group)
        close_group.add_done_callback(self._invalidation_groups.discard)
        await asyncio.shield(close_group)

    async def aclose(self, *, drain_timeout: float = 120.0,
                     salvage_timeout: float = SALVAGE_TIMEOUT) -> None:
        """Close the pool. #881: this call OWNS its cleanup to the end.

        Normally it drains: each recorded entry's lock awaited up to
        ``drain_timeout``, force-closed when that expires, then one further
        window for the invalidation closers. One thing now holds whatever
        happens to the caller:

        * a cancellation — the container's 15 s bound around ``Agent.aclose``,
          or the event loop's own final sweep over a reload's background close
          — stops the graceful waiting and runs ONE bounded, concurrent forced
          cut over everything this pool has opened and not yet cut, and only
          then propagates. Before this, a cancelled close left what it had
          already removed from the entry map connected, with its transcript
          unflushed and no later call on that path to reclaim it.
        """
        self._closing = True
        if self._sweeper is not None:
            self._sweeper.cancel()
            self._sweeper = None
        async with self._pool_lock:
            entries = list(self._entries.items())
            self._entries.clear()
            barriers = list(self._invalidation_barriers.values())
            self._invalidation_barriers.clear()
            invalidation_groups = tuple(self._invalidation_groups)
            # #853: everything still draining — what the invalidation closers
            # own (force-closed below at the drain timeout) and what an
            # EARLIER aclose left mid-drain when an outer bound cancelled it
            # (closer None: re-drained by the loop below with a full window
            # each, and popped there, so the invalidated arm never reaches
            # it as a timed-out closer).
            draining = dict(self._draining)
            orphans = [
                (owner.key, entry) for entry, owner in draining.items()
                if owner.closer is None
            ]
            for key, entry in entries:
                self._draining[entry] = DrainOwner(key, None)
        # Wake same-key waiters only after closing is visible. Their next
        # _entry_stub loop raises PoolUnavailable instead of constructing a
        # post-shutdown generation.
        for barrier in barriers:
            if not barrier.done():
                barrier.set_result(None)
        pending = entries + orphans
        cancelled: BaseException | None = None
        drain = asyncio.ensure_future(
            self._drain_recorded(pending, draining, invalidation_groups,
                                 drain_timeout),
        )
        try:
            # wait() never cancels its awaitable, so a cancellation
            # delivered here leaves the drain to be stopped deliberately
            # below rather than mid-disconnect.
            await asyncio.wait({drain})
        except asyncio.CancelledError as exc:
            cancelled = exc
            drain.cancel()
            await self._forced_cut(drain, pending, draining,
                                   salvage_timeout)
        if self in SdkClientPool._instances:
            SdkClientPool._instances.remove(self)
        if cancelled is not None:
            raise cancelled
        drain.result()

    async def _drain_recorded(self, pending, draining, invalidation_groups,
                              drain_timeout: float) -> None:
        """The drain pass: each recorded entry's lock awaited up to the drain
        timeout, force-closed when it expires, then one further window for
        the invalidation closers. Unchanged from the shape #853 shipped; it
        lives in its own coroutine so ``aclose`` can own it as a task."""
        for key, entry in pending:
            try:
                await asyncio.wait_for(entry.lock.acquire(), timeout=drain_timeout)
                try:
                    await entry.aclose()
                finally:
                    entry.lock.release()
            except (asyncio.TimeoutError, TimeoutError):
                await self._force_close(key, entry)
            # Reached only when THIS call closed it: a cancellation above
            # leaves the record for a later call to re-drain.
            self._draining.pop(entry, None)
        if invalidation_groups:
            # #853: the closers own entries already removed from _entries, so
            # shutdown must drain them too — but bounded. asyncio.wait never
            # cancels its awaitables, on timeout or on our own cancellation,
            # so the closers keep their lock-handoff bookkeeping and finish
            # when the turn releases; they are not awaited past this window.
            await asyncio.wait(invalidation_groups, timeout=drain_timeout)
        for entry, owner in draining.items():
            if entry not in self._draining:
                continue          # its closer finished, or the loop closed it
            await self._finish_drain(owner.key, entry)
        # #881: and finally anything this pool opened that is still uncut —
        # what a cancelled reset, eviction, invalidation worker or
        # warm-replacement flush left behind. None of those records a drain
        # owner, so this sweep is the only thing that sees them.
        for entry, key in list(self._opened.items()):
            if entry.cut_settled:
                continue
            await self._finish_drain(key, entry)
        self._forget_settled()

    async def _finish_drain(self, key: str, entry: "ManagedSdkClient") -> None:
        if entry.state == "closed":
            await entry.aclose()               # join the disconnect in flight
        else:
            await self._force_close(key, entry)

    def _forget_settled(self) -> None:
        """Drop from the opened registry every client whose cut has settled.

        Called where clients are added and after every forced cut, so the
        registry holds only what still owes a transport cut."""
        for entry in [e for e in self._opened if e.cut_settled]:
            del self._opened[entry]

    async def _forced_cut(self, drain, pending, draining,
                          timeout: float) -> None:
        """The ONE forced cut: cut, concurrently and inside ONE bounded window,
        everything this pool has opened and not yet settled.

        The work runs in a task created HERE — after the event loop's final
        sweep has taken its snapshot, so nothing cancels it — and this frame
        awaits it before returning or propagating. No cleanup outlives the
        call, so no lifecycle owner above the pool is involved. Bounded because
        a close that hangs the stop is not a repair: at the deadline the pass
        is abandoned with a warning and whatever is still uncut stays in the
        opened registry for a later close."""
        work = asyncio.ensure_future(self._cut_everything(drain, pending,
                                                          draining))
        deadline = self._monotonic() + timeout
        while not work.done():
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                break
            try:
                await asyncio.wait({work}, timeout=remaining)
            except asyncio.CancelledError:
                continue           # a second cancellation does not shorten it
        if not work.done():
            work.cancel()
            logger.warning(
                "pool aclose: forced cut window (%.1fs) expired with clients "
                "still uncut", timeout,
            )

    async def _cut_everything(self, drain, pending, draining) -> None:
        if drain is not None:
            try:
                await asyncio.wait({drain})   # its unwind, before we touch the
            except asyncio.CancelledError:    # same records
                pass
        cuts: dict[Any, str] = {}
        for key, entry in pending:
            if entry in self._draining:
                cuts.setdefault(entry, key)
        for entry, owner in draining.items():
            if entry in self._draining:
                cuts.setdefault(entry, owner.key)
        for entry, key in self._opened.items():
            if not entry.cut_settled:
                cuts.setdefault(entry, key)
        if not cuts:
            return
        # Concurrent, not serial: one window for the whole pool rather than one
        # per entry, so the stop's close portion does not grow with the number
        # of warm conversations.
        await asyncio.gather(
            *(self._finish_drain(key, entry) for entry, key in cuts.items()),
            return_exceptions=True,
        )
        # A record is dropped only once its cut has settled, so a pass that
        # could not finish still leaves a reclaimable entry rather than a
        # forgotten live client.
        for entry in cuts:
            if entry.cut_settled:
                self._draining.pop(entry, None)
        self._forget_settled()

    def behind(self, env_generation: int) -> list[str]:
        """The keys of the connected clients built at another count of
        plugin-environment changes than *env_generation*. Such a client runs
        on the settings it started with until a turn replaces it or it is
        closed."""
        return [key for key, entry in list(self._entries.items())
                if entry.state in ("warm", "in_turn")
                and entry.env_generation != env_generation]

    def _channel_of(self, channel_key: str) -> str:
        return channel_key.partition("-")[0]

    def _counted(self) -> int:
        """The entries counted against the caps: all but a main's client
        with work in flight."""
        return sum(1 for e in self._entries.values() if not e.work_in_flight)

    async def _enforce_caps(self, protect: str) -> None:
        """Caller holds no locks. LRU-close overage; never the protected key,
        and never a main's client with work in flight, which is not counted
        either."""
        fleet_cap = _env_int("SDK_POOL_FLEET_CAP", 8)

        def _lru(pools):
            candidates = [
                (e.last_used, p, k, e)
                for p in pools
                for k, e in p._entries.items()
                if e.state == "warm" and not e.work_in_flight
                and not (p is self and k == protect)
            ]
            return min(candidates, key=lambda c: c[0], default=None)

        while self._counted() > self.max_per_agent:
            victim = _lru([self])
            if victim is None:
                break
            _, p, k, e = victim
            logger.info("pool cap: LRU-closing %s", k)
            await p._evict(k, e)
        while sum(p._counted() for p in SdkClientPool._instances) > fleet_cap:
            victim = _lru(SdkClientPool._instances)
            if victim is None:
                break
            _, p, k, e = victim
            logger.info("fleet cap: LRU-closing %s", k)
            await p._evict(k, e)

    def _sweep_due(self, key: str, entry: ManagedSdkClient) -> bool:
        """The sweep's rule for the client *entry* under *key*, as it is
        now: warm, nothing in flight, and idle past its bound or older than
        the age limit."""
        if entry.state != "warm" or entry.work_in_flight:
            return False
        now = self._monotonic()
        bound = min(
            self._freshness(self._channel_of(key)).total_seconds(),
            self.idle_seconds,
        )
        return ((now - entry.last_used) > bound
                or (now - entry.created_at) > self.max_age_seconds)

    async def _sweep_once(self) -> None:
        # Once per pass, whatever this pool holds: a main that always has work
        # in flight is never picked below, and its helpers' pads still age.
        _expire_idle_pads()
        doomed: list[tuple[str, ManagedSdkClient]] = []
        async with self._pool_lock:
            for key, e in list(self._entries.items()):
                if self._sweep_due(key, e):
                    doomed.append((key, e))
        for key, e in doomed:
            # Each close is waited for, and a client picked above may have
            # been used meanwhile: it is judged again right before its own
            # close, and one the rule no longer names is left for a later
            # sweep.
            if self._entries.get(key) is not e or not self._sweep_due(key, e):
                continue
            logger.info("pool sweep: closing %s (idle/max-age)", key)
            await self._evict(key, e)
        if doomed:
            # Finding 4 (final-review): post-sweep depth, so an operator can
            # see the pool actually shrank without instrumenting further.
            logger.info("pool depth=%d", len(self._entries))

    async def _run_sweeper(self, interval: float = 60.0) -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                try:
                    await self._sweep_once()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    logger.exception("pool sweep failed; retrying next tick")
        except asyncio.CancelledError:
            return

    def _ensure_sweeper(self) -> None:
        if self._closing:
            return
        if self._sweeper is None or self._sweeper.done():
            self._sweeper = asyncio.create_task(
                self._run_sweeper(), name="sdk-pool-sweeper",
            )


def _expire_idle_pads() -> None:
    """Let go of every scratchpad unused for a day that no binding holds
    (``scratchpad.PadStore.expire``). A failure is logged and the sweep goes
    on."""
    try:
        import scratchpad
        from plugin_bindings import BINDINGS
        scratchpad.PADS.expire(BINDINGS.holds_session)
    except Exception:  # noqa: BLE001 — the sweep of clients must still run
        logger.exception("pool sweep: scratchpad expiry failed")


async def interrupt_turns(stop_key: str) -> int:
    """Interrupt every pooled turn in flight under ``stop_key``, in any
    agent's pool; return how many were asked to stop.

    A turn is matched by the stop key it was started with, which is its
    correlation id when it was given none. An empty key, or the ``"-"``
    placeholder a turn with neither runs under, matches nothing. Only pooled
    clients are looked at: a run that builds its own SDK client is not
    reachable from here. In a role's main session the turn matched is the
    one Casa is running there, also while its message still waits to be
    written; a turn the SDK started there is never matched.

    A pool's clients are the ones in its map and the ones it is draining: an
    invalidation, like the pool's own close, takes an entry out of the map at
    once and then waits for the turn it is running, and that turn is stopped
    like any other.

    Nothing is kept: a turn that is in no pool yet (a message still waiting
    for its session) is not found here, and whoever asks marks the stop on
    that turn itself (``TurnScope.stop_pressed``)."""
    if not stop_key or stop_key == "-":
        return 0
    # Keyed by entry, so one that is found in both places is asked once.
    running: dict[ManagedSdkClient, None] = {}
    for pool in SdkClientPool._instances:
        for entry in (*pool._entries.values(), *pool._draining):
            if entry.state == "in_turn" and entry.turn_stop_key == stop_key:
                running[entry] = None
    asked = 0
    for entry in running:
        if await entry.interrupt_turn():
            asked += 1
    return asked
