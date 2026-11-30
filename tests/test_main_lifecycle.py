"""A main session with work in flight is not closed for being idle or to make room.

A role's main session has turns the SDK starts by itself (a colleague's message
arrives, a helper finishes) and helpers that run in the background of the
session. Meanwhile its pooled client sits warm between turns of Casa's, and
Casa's last turn there may be long past. The pool's idle and age sweep and its
two caps leave such a client alone and do not count it; once nothing is in
flight it is closed as any client is, counted from its last activity.

Every session's message stream is fed by hand (``tests/sdk_stream``); every time
is on a clock the test moves.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from datetime import timedelta

import pytest

from agent import ResumeDecision
from role_tree import MainIdentity, TreeBinding, TreeState
from sdk_client_pool import SdkClientPool
from sdk_stream import (
    COMPLETION, PEER, SID, StreamClient, echo, init, notified, result, started, text,
    updated, user,
)

test_origin: ContextVar = ContextVar("test_origin", default=None)
test_cid: ContextVar = ContextVar("test_cid", default="-")
test_engagement: ContextVar = ContextVar("test_engagement", default=None)

WAIT = 5.0
MINUTE = 60.0
HOUR = 3600.0
W1 = "a3f09c2d18e47b560"

ALEX = "telegram-v2-a1e0000000000000000000000000000"
ELLEN = "telegram-v2-e11e000000000000000000000000000"
VOICE = ("voice-v2-01", "voice-v2-02", "voice-v2-03")


def _decide(channel, entry, now):
    return ResumeDecision("resume", entry["sdk_session_id"], None, "fresh")


class _Registry:
    """Every session is on the one conversation it was last on."""

    def get(self, key):
        return {"sdk_session_id": SID}

    def generation(self, key):
        return None

    async def touch(self, key) -> None:
        pass


class _OneTurn:
    """The SDK client of a session that is not a main: each message is
    answered with a result."""

    def __init__(self, options) -> None:
        self.options = options
        self.disconnects = 0
        self._asked = 0

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        self.disconnects += 1

    async def query(self, prompt, session_id="default") -> None:
        self._asked += 1

    async def receive_response(self):
        while self._asked:
            self._asked -= 1
            yield result()


async def _ignore(frame) -> None:
    pass


class Household:
    """The agents' pools on one clock, and the SDK client each session got."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.pools: list[SdkClientPool] = []
        self.clients: dict[str, object] = {}
        self._writes: asyncio.Queue = asyncio.Queue()

    def pool(self) -> SdkClientPool:
        """One agent's pool, bounded as by default."""
        pool = SdkClientPool(
            _Registry(), decide=_decide, origin_ctxvar=test_origin, cid_ctxvar=test_cid,
            engagement_ctxvar=test_engagement, make_client=self._make,
            monotonic=lambda: self.now, freshness=lambda channel: timedelta(days=1))
        pool.idle_seconds = 30 * MINUTE
        pool.max_age_seconds = 12 * HOUR
        self.pools.append(pool)
        return pool

    def _make(self, options):
        key, main = options
        self.clients[key] = (StreamClient(options, writes=self._writes) if main
                             else _OneTurn(options))
        return self.clients[key]

    @staticmethod
    def _tree(key: str) -> dict:
        identity = MainIdentity(
            role=key, role_id=f"specialist:{key}", person=42, chat_id=42,
            bot_id=9000000001, clearance="private", channel_key=key, name=f"{key}-42")
        return {"tree": TreeBinding(identity=identity, state=TreeState(clock=lambda: 0.0),
                                    worker_origin=lambda agent_id: {"cid": "w-" + agent_id})}

    async def his_turn(self, pool: SdkClientPool, key: str, *frames) -> None:
        """A turn of his in *key*'s main; *frames* come between its echo and its
        answer."""
        async def options(is_fresh, resume_sid):
            return (key, True)
        task = asyncio.create_task(pool.turn(
            channel_key=key, channel="telegram", prompt="hello", origin={"cid": "c1"},
            cid="c1", build_options=options, on_message=_ignore,
            tree_factory=lambda: self._tree(key)))
        u = await asyncio.wait_for(self._writes.get(), WAIT)
        self.clients[key].feed(init(), echo(u), *frames, text(), result())
        await asyncio.wait_for(task, WAIT)

    async def other_turn(self, pool: SdkClientPool, key: str) -> None:
        """A turn in a session that is not a main."""
        async def options(is_fresh, resume_sid):
            return (key, False)
        await asyncio.wait_for(pool.turn(
            channel_key=key, channel="voice", prompt="hello", origin={}, cid="c2",
            build_options=options, on_message=_ignore), WAIT)

    async def feed(self, key: str, *frames) -> None:
        """Frames of a turn the SDK started in *key*'s main, read."""
        self.clients[key].feed(*frames)
        await self.clients[key].read()

    def open(self) -> set[str]:
        return {key for pool in self.pools for key in pool._entries}

    def closed(self, key: str) -> bool:
        return self.clients[key].disconnects > 0


@pytest.fixture
async def household(monkeypatch):
    monkeypatch.setattr(SdkClientPool, "_instances", [])
    home = Household()
    yield home
    for pool in home.pools:
        await asyncio.wait_for(pool.aclose(drain_timeout=1.0), WAIT)


async def test_the_sweeper_leaves_a_main_with_a_live_worker(household):
    alex, ellen = household.pool(), household.pool()
    # his turn in Alex's main starts a helper and ends
    await household.his_turn(alex, ALEX, started(W1))
    # in Ellen's main a colleague's message has started a turn that runs on
    await household.his_turn(ellen, ELLEN)
    await household.feed(ELLEN, init(), user(origin=PEER))

    household.now += 31 * MINUTE                  # idle past the bound
    for pool in (alex, ellen):
        await pool._sweep_once()
    assert household.open() == {ALEX, ELLEN}
    household.now += 13 * HOUR                    # and past the age limit
    for pool in (alex, ellen):
        await pool._sweep_once()
    assert household.open() == {ALEX, ELLEN}
    assert not household.closed(ALEX) and not household.closed(ELLEN)


async def test_it_is_closed_once_idle_after_its_worker_ended(household):
    alex = household.pool()
    await household.his_turn(alex, ALEX, started(W1))
    household.now += 2 * HOUR
    await alex._sweep_once()
    assert household.open() == {ALEX}

    # the helper ends; its completion starts a turn the SDK runs to its end
    await household.feed(ALEX, updated(W1, "completed"), notified(W1), init(),
                         user(origin=COMPLETION), text("It is done."),
                         result(origin=COMPLETION))
    await alex._sweep_once()
    assert household.open() == {ALEX}             # it was in use a moment ago
    household.now += 29 * MINUTE
    await alex._sweep_once()
    assert household.open() == {ALEX}
    household.now += 2 * MINUTE                   # idle 31 minutes since then
    await alex._sweep_once()
    assert household.open() == set()
    assert household.closed(ALEX)


@pytest.mark.parametrize("cap", ["per agent", "fleet"])
async def test_the_caps_do_not_evict_or_count_it(household, monkeypatch, cap):
    """A cap of two: the main with its helper and two other sessions stay
    open; a third session closes the oldest one that is counted."""
    if cap == "fleet":
        monkeypatch.setenv("SDK_POOL_FLEET_CAP", "2")
        pools = [household.pool() for _ in range(4)]
    else:
        pools = [household.pool()] * 4
        pools[0].max_per_agent = 2
    await household.his_turn(pools[0], ALEX, started(W1))   # used first
    for pool, key in zip(pools[1:3], VOICE):
        household.now += MINUTE
        await household.other_turn(pool, key)
    assert household.open() == {ALEX, *VOICE[:2]}

    household.now += MINUTE
    await household.other_turn(pools[3], VOICE[2])
    assert household.open() == {ALEX, *VOICE[1:]}
    assert household.closed(VOICE[0]) and not household.closed(ALEX)


async def test_a_main_with_nothing_in_flight_is_swept_as_today(household):
    alex, ellen = household.pool(), household.pool()
    # idle: closed once past the bound
    await household.his_turn(alex, ALEX)
    household.now += 29 * MINUTE
    await alex._sweep_once()
    assert household.open() == {ALEX}
    household.now += 2 * MINUTE
    await alex._sweep_once()
    assert ALEX not in household.open() and household.closed(ALEX)

    # old: used a moment ago, but its process is 13 hours old
    await household.his_turn(ellen, ELLEN)
    household.now += 13 * HOUR
    await household.his_turn(ellen, ELLEN)
    assert len(household.clients[ELLEN].written) == 2     # the same client, warm
    await ellen._sweep_once()
    assert household.open() == set() and household.closed(ELLEN)


async def test_the_sweep_looks_again_before_it_closes_each_client(household):
    """Three sessions are idle past the bound when a sweep begins. Closing
    the first takes a while; meanwhile his message is answered in the main,
    which starts a helper, and another session is used. The sweep closes
    neither: each is judged again, as it is then, right before its close."""
    pool = household.pool()
    await household.other_turn(pool, VOICE[0])
    await household.his_turn(pool, ALEX)
    await household.other_turn(pool, VOICE[1])
    household.now += 31 * MINUTE

    closing, go_on = asyncio.Event(), asyncio.Event()
    first = household.clients[VOICE[0]]
    disconnect = first.disconnect

    async def slow() -> None:
        closing.set()
        await go_on.wait()
        await disconnect()
    first.disconnect = slow

    sweep = asyncio.create_task(pool._sweep_once())
    await asyncio.wait_for(closing.wait(), WAIT)
    await household.his_turn(pool, ALEX, started(W1))
    await household.other_turn(pool, VOICE[1])
    go_on.set()
    await asyncio.wait_for(sweep, WAIT)

    assert household.open() == {ALEX, VOICE[1]}
    assert household.closed(VOICE[0])
    assert not household.closed(ALEX) and not household.closed(VOICE[1])
    assert pool._entries[ALEX].state == "warm"
    assert pool._entries[ALEX].helpers_alive() == ["a job"]

    # with nothing more happening, the other session is closed by a later sweep
    household.now += 31 * MINUTE
    await pool._sweep_once()
    assert household.open() == {ALEX} and household.closed(VOICE[1])
