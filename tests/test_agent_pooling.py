"""Agent ↔ SdkClientPool integration (spec §4/§5, AR-1..AR-10).

Drives ``Agent.handle_message`` end-to-end with a scripted client factory
patched at ``sdk_client_pool._default_make_client`` (the seam BOTH the pooled
path and the per-turn bypass path construct their client through). Covers the
eligibility gate, warm reuse, the SCHEDULED / webhook-uuid / kill-switch
bypasses, the reset-listener flush, options fresh-vs-resumed, and ``aclose``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from types import SimpleNamespace

import pytest
from claude_agent_sdk import (
    ClaudeAgentOptions,
)

from agent import Agent
from bus import BusMessage, MessageType
from channels import ChannelManager
from config import AgentConfig, CharacterConfig, MemoryConfig, ToolsConfig
from mcp_registry import McpServerRegistry
from plugin_env_support import applied_at_start, reload_with, seen_at_connect
from plugin_fixtures import entry, mk_artifact, mk_registry
from plugin_registry import reload_snapshot
from session_registry import SessionRegistry, build_scoped_session_key
from session_reg_helpers import RESIDENT_DIGEST, resident_prov, resident_role_id

try:
    from tests.role_artifact_stub import STUB_ROLE_ARTIFACT
except ImportError:
    from role_artifact_stub import STUB_ROLE_ARTIFACT
from sdk_messages import _mk_assistant, _mk_result


# --------------------------------------------------------------------------
# SDK-message helpers (SDK-shape-tolerant, mirror test_sdk_client_pool_*)
# --------------------------------------------------------------------------


class ScriptedClient:
    """Warm-transport double: a stable session_id so a resumed turn reuses it.

    Auto-responds to every ``query`` with one AssistantMessage + a
    ResultMessage carrying the stable sid, so a turn always succeeds.
    """

    def __init__(self, options, sid: str = "sid-scripted") -> None:
        self.options = options
        self.connected = False
        self.disconnected = False
        self.queries: list[str] = []
        self._sid = sid

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.disconnected = True

    async def query(self, prompt, session_id="default"):
        self.queries.append(prompt)

    async def receive_response(self):
        text = self.queries[-1] if self.queries else ""
        yield _mk_assistant("ok: " + text)
        yield _mk_result(self._sid)


class ScriptedFactory:
    """``make_client(options)`` factory counting constructions."""

    def __init__(self) -> None:
        self.constructed = 0
        self.clients: list[ScriptedClient] = []

    def __call__(self, options) -> ScriptedClient:
        self.constructed += 1
        c = ScriptedClient(options)
        self.clients.append(c)
        return c


@pytest.fixture
def scripted_factory(monkeypatch):
    factory = ScriptedFactory()
    monkeypatch.setattr("sdk_client_pool._default_make_client", factory)
    return factory


@pytest.fixture
async def agent_fixture(tmp_path, scripted_factory):
    cfg = AgentConfig(role_artifact=STUB_ROLE_ARTIFACT,
        role="assistant",
        model="claude-sonnet-4-6",
        system_prompt="You are helpful.",
        character=CharacterConfig(name="Test"),
        tools=ToolsConfig(allowed=["Read"], permission_mode="acceptEdits"),
        memory=MemoryConfig(token_budget=1000),
        role_id=resident_role_id("assistant"),
        kind="resident",
        binding_digest=RESIDENT_DIGEST,
        speaker_provenance=resident_prov("assistant"),
    )
    agent = Agent(
        config=cfg,
        session_registry=SessionRegistry(str(tmp_path / "sessions.json")),
        mcp_registry=McpServerRegistry(),
        channel_manager=ChannelManager(),
    )

    async def send_turn(text, *, msg_type=MessageType.REQUEST,
                        channel="telegram", chat_id="42"):
        msg = BusMessage(
            type=msg_type, source="user", target="assistant",
            content=text, channel=channel, context={"chat_id": chat_id},
        )
        return await agent.handle_message(msg)

    yield agent, send_turn
    # Teardown: close the pool so the per-test sdk-pool-sweeper task and any
    # warm ScriptedClients die with the test (isolation — no sweeper leaks
    # into a later test). aclose is idempotent, so tests that already call it
    # (e.g. test_aclose_closes_pool_and_unsubscribes) are unaffected.
    await agent.aclose()


async def _exercise_blocked_session_publish(
    agent, send_turn, monkeypatch, *, invalidate: bool,
):
    """Hold the real SessionRegistry lock after the SDK result is complete."""
    sdk_turn_finished = asyncio.Event()

    class PublishAwareClient(ScriptedClient):
        def __init__(self, options, *, sid, signal_finish):
            super().__init__(options, sid=sid)
            self._signal_finish = signal_finish

        async def receive_response(self):
            async for message in super().receive_response():
                yield message
            if self._signal_finish:
                sdk_turn_finished.set()

    class PublishAwareFactory:
        def __init__(self):
            self.clients = []

        @property
        def constructed(self):
            return len(self.clients)

        def __call__(self, options):
            generation = len(self.clients) + 1
            client = PublishAwareClient(
                options,
                sid=f"sid-{generation}",
                signal_finish=generation == 1,
            )
            self.clients.append(client)
            return client

    factory = PublishAwareFactory()
    monkeypatch.setattr("sdk_client_pool._default_make_client", factory)
    registry = agent._session_registry
    key = build_scoped_session_key("telegram", "assistant", "42")
    await registry._lock.acquire()
    gate_held = True
    first = asyncio.create_task(send_turn("first"))
    invalidation = None
    replacement = None
    try:
        await asyncio.wait_for(sdk_turn_finished.wait(), timeout=1)
        await asyncio.sleep(0)
        assert not first.done()

        if invalidate:
            invalidation = asyncio.create_task(agent._pool.invalidate_all())
        replacement = asyncio.create_task(send_turn("second"))
        for _ in range(10):
            await asyncio.sleep(0)
            if factory.constructed > 1:
                break

        # The first SDK turn has a sid, but its durable registry publication
        # is still blocked. Neither ordinary same-key serialization nor an
        # invalidation handoff may let a second generation decide/build yet.
        assert factory.constructed == 1
        assert not replacement.done()
        if invalidation is not None:
            assert not invalidation.done()

        registry._lock.release()
        gate_held = False
        await asyncio.wait_for(first, timeout=1)
        pending = [replacement]
        if invalidation is not None:
            pending.append(invalidation)
        await asyncio.wait_for(asyncio.gather(*pending), timeout=1)

        if invalidate:
            assert factory.constructed == 2
            assert factory.clients[1].options.resume == "sid-1"
            assert registry.get(key)["sdk_session_id"] == "sid-2"
        else:
            assert factory.constructed == 1
            assert factory.clients[0].queries[-1].endswith("second")
            assert registry.get(key)["sdk_session_id"] == "sid-1"
    finally:
        if gate_held:
            registry._lock.release()
        tasks = [
            task for task in (first, invalidation, replacement)
            if task is not None
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------


async def test_a_chat_that_is_nobodys_main_is_built_and_run_as_before(
        agent_fixture, scripted_factory, monkeypatch):
    """No operator is configured here, so this chat is no role's main: the
    pool is asked for a plain client, which is written a plain string and read
    with the one-turn read (the scripted client has no other)."""
    agent, send_turn = agent_fixture
    asked = []
    turn = agent._pool.turn

    async def spy(**kw):
        asked.append(kw["tree_factory"])
        return await turn(**kw)
    monkeypatch.setattr(agent._pool, "turn", spy)

    reply = await send_turn("hello")

    assert asked == [None]
    assert reply.content.startswith("ok: ") and reply.content.endswith("hello")
    entry = agent._pool._entries[build_scoped_session_key("telegram", "assistant", "42")]
    assert entry.is_main is False and entry.state == "warm"
    [client] = scripted_factory.clients
    assert isinstance(client.queries[0], str)
    assert not client.options.agents
    assert "name" not in (client.options.extra_args or {})
    assert "SendMessage" in client.options.disallowed_tools


async def test_second_turn_reuses_warm_client(agent_fixture, scripted_factory):
    """Two REQUEST turns on one telegram chat → exactly ONE construction."""
    agent, send_turn = agent_fixture
    await send_turn("hello")
    await send_turn("again")
    assert scripted_factory.constructed == 1
    assert scripted_factory.clients[0].queries[-1].endswith("again")


async def test_invalidation_waits_for_pooled_session_publication(
    agent_fixture, monkeypatch,
):
    agent, send_turn = agent_fixture
    await _exercise_blocked_session_publish(
        agent, send_turn, monkeypatch, invalidate=True,
    )


async def test_concurrent_turn_waits_for_pooled_session_publication(
    agent_fixture, monkeypatch,
):
    agent, send_turn = agent_fixture
    await _exercise_blocked_session_publish(
        agent, send_turn, monkeypatch, invalidate=False,
    )


async def test_pooled_session_publish_failure_drops_unpublished_generation(
    agent_fixture, scripted_factory, monkeypatch,
):
    agent, send_turn = agent_fixture

    class PublishFailure(RuntimeError):
        pass

    async def fail_register(*args, **kwargs):
        raise PublishFailure("disk unavailable")

    monkeypatch.setattr(agent._session_registry, "register", fail_register)

    # handle_message converts processing failures into an error response; the
    # pool invariant is that the unpublished generation is no longer warm.
    await send_turn("hello")

    assert agent._pool.stats()["entries"] == 0
    assert scripted_factory.clients[0].disconnected


async def test_cancelled_pooled_session_publish_drops_unpublished_generation(
    agent_fixture, scripted_factory, monkeypatch,
):
    """#418: the old precondition polled ``state == "warm"`` on a 5s
    wall-clock budget and FELL THROUGH silently when a loaded xdist worker
    starved the loop — the test then failed downstream on asserts it never
    earned (``clients[0]`` on an empty list). Replace the poll with a
    deterministic barrier: ``register()`` signals on ENTRY, then blocks on
    the registry lock the test holds — cancellation is pinned INSIDE
    publication by construction, and a missed precondition fails loudly."""
    agent, send_turn = agent_fixture
    registry = agent._session_registry
    entered_publish = asyncio.Event()
    real_register = registry.register

    async def signaled_register(*args, **kwargs):
        entered_publish.set()
        return await real_register(*args, **kwargs)  # blocks on the held lock

    monkeypatch.setattr(registry, "register", signaled_register)
    await registry._lock.acquire()
    task = asyncio.create_task(send_turn("hello"))
    try:
        try:
            await asyncio.wait_for(entered_publish.wait(), timeout=30)
        except asyncio.TimeoutError:
            pytest.fail("turn never reached session publication within 30s")
        assert not task.done()

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert agent._pool.stats()["entries"] == 0
        assert scripted_factory.clients[0].disconnected
    finally:
        registry._lock.release()
        await asyncio.gather(task, return_exceptions=True)


async def test_successful_pooled_turn_registers_once_per_turn(
    agent_fixture, monkeypatch,
):
    agent, send_turn = agent_fixture
    real_register = agent._session_registry.register
    registrations = []

    async def counted_register(*args, **kwargs):
        registrations.append((args, kwargs))
        await real_register(*args, **kwargs)

    monkeypatch.setattr(
        agent._session_registry, "register", counted_register,
    )

    await send_turn("hello")
    await send_turn("again")

    assert len(registrations) == 2


async def test_scheduled_turn_bypasses_pool(agent_fixture, scripted_factory):
    agent, send_turn = agent_fixture
    await send_turn("cron tick", msg_type=MessageType.SCHEDULED)
    await send_turn("cron tick", msg_type=MessageType.SCHEDULED)
    assert scripted_factory.constructed == 2          # per-turn clients
    assert agent._pool.stats()["entries"] == 0


async def test_webhook_uuid_turn_bypasses_pool(agent_fixture, scripted_factory):
    agent, send_turn = agent_fixture
    await send_turn("one-shot", channel="webhook",
                    chat_id="0b6f5df2-30cc-4f7e-9b4e-1d1c8f0a1b2c")
    assert agent._pool.stats()["entries"] == 0


async def test_new_reset_listener_closes_warm_entry(agent_fixture,
                                                    scripted_factory):
    agent, send_turn = agent_fixture
    await send_turn("hello")
    assert agent._pool.stats()["entries"] == 1
    await agent._session_registry.notify_reset(
        build_scoped_session_key("telegram", "assistant", "42"),
    )
    assert agent._pool.stats()["entries"] == 0
    assert scripted_factory.clients[0].disconnected


async def test_invalidate_all_closes_entries_but_pool_remains_usable(
    agent_fixture, scripted_factory,
):
    agent, send_turn = agent_fixture
    await send_turn("hello")
    key = build_scoped_session_key("telegram", "assistant", "42")
    old = agent._pool._entries[key]
    sweeper = agent._pool._sweeper

    await agent._pool.invalidate_all()

    assert old.state == "closed"
    assert scripted_factory.clients[0].disconnected
    assert agent._pool.stats() == {"entries": 0, "closing": False}
    assert agent._pool._sweeper is sweeper
    assert sweeper is not None and not sweeper.done()

    await send_turn("again")
    assert agent._pool.stats() == {"entries": 1, "closing": False}
    assert agent._pool._entries[key] is not old
    assert scripted_factory.constructed == 2


async def test_invalidate_all_does_not_close_a_concurrent_new_generation(
    agent_fixture, scripted_factory,
):
    agent, send_turn = agent_fixture
    await send_turn("hello")
    key = build_scoped_session_key("telegram", "assistant", "42")
    old = agent._pool._entries[key]
    old_client = scripted_factory.clients[0]
    close_started = asyncio.Event()
    release_close = asyncio.Event()

    async def gated_disconnect():
        old_client.disconnected = True
        close_started.set()
        await release_close.wait()

    old_client.disconnect = gated_disconnect
    invalidation = asyncio.create_task(agent._pool.invalidate_all())
    await asyncio.wait_for(close_started.wait(), timeout=1)

    await send_turn("again")
    current = agent._pool._entries[key]
    assert current is not old
    assert current.state == "warm"
    assert not invalidation.done()

    release_close.set()
    await invalidation
    assert agent._pool._entries[key] is current
    assert current.state == "warm"


async def test_invalidate_all_waits_for_an_in_flight_entry_lock(
    agent_fixture, scripted_factory,
):
    agent, send_turn = agent_fixture
    await send_turn("hello")
    key = build_scoped_session_key("telegram", "assistant", "42")
    old = agent._pool._entries[key]
    await old.lock.acquire()

    invalidation = asyncio.create_task(agent._pool.invalidate_all())
    await asyncio.sleep(0)

    assert key not in agent._pool._entries
    assert old.state == "warm"
    assert not scripted_factory.clients[0].disconnected

    old.lock.release()
    await invalidation
    assert old.state == "closed"
    assert scripted_factory.clients[0].disconnected


async def test_agent_invalidate_tool_surface_closes_current_pool_generation(
    agent_fixture, scripted_factory,
):
    agent, send_turn = agent_fixture
    await send_turn("hello")
    old = next(iter(agent._pool._entries.values()))

    await agent.invalidate_tool_surface()

    assert old.state == "closed"
    assert scripted_factory.clients[0].disconnected
    assert agent._pool.stats() == {"entries": 0, "closing": False}


async def test_facade_schema_refresh_reconnects_only_butler_with_new_config(
    tmp_path, scripted_factory,
):
    from casa_core import wire_butler_ha_facade

    registry = McpServerRegistry()
    raw_config = {
        "type": "http",
        "url": "http://raw",
        "headers": None,
    }
    old_facade_config = {"type": "sdk", "instance": object()}
    new_facade_config = {"type": "sdk", "instance": object()}
    registry.register_http("homeassistant", "http://raw")
    registry.register_role_sdk(
        "homeassistant", "butler", old_facade_config,
    )
    sessions = SessionRegistry(str(tmp_path / "sessions.json"))

    def make_agent(role):
        return Agent(
            config=AgentConfig(role_artifact=STUB_ROLE_ARTIFACT,
                role=role,
                model="claude-sonnet-4-6",
                system_prompt="You are helpful.",
                character=CharacterConfig(name=role.title()),
                tools=ToolsConfig(
                    allowed=["Read", "mcp__homeassistant"],
                    permission_mode="acceptEdits",
                ),
                mcp_server_names=["homeassistant"],
                memory=MemoryConfig(
                    token_budget=1000,
                ),
                role_id=resident_role_id(role),
                kind="resident",
                binding_digest=RESIDENT_DIGEST,
                speaker_provenance=resident_prov(role),
            ),
            session_registry=sessions,
            mcp_registry=registry,
            channel_manager=ChannelManager(),
        )

    butler = make_agent("butler")
    assistant = make_agent("assistant")

    async def send(agent, role, text):
        return await agent.handle_message(BusMessage(
            type=MessageType.REQUEST,
            source="user",
            target=role,
            content=text,
            channel="telegram",
            context={"chat_id": "42"},
        ))

    try:
        await send(butler, "butler", "before")
        await send(assistant, "assistant", "before")
        old_butler_client, assistant_client = scripted_factory.clients
        assert (
            old_butler_client.options.mcp_servers["homeassistant"]
            is old_facade_config
        )
        assert assistant_client.options.mcp_servers["homeassistant"] == raw_config

        facade = type(
            "Facade", (), {"server_config": new_facade_config, "surface_digest": ""},
        )()
        await wire_butler_ha_facade(
            registry,
            facade,
            {"butler": butler, "assistant": assistant},
        )

        assert old_butler_client.disconnected
        assert butler._pool.stats()["entries"] == 0
        assert not assistant_client.disconnected
        assert assistant._pool.stats()["entries"] == 1

        await send(butler, "butler", "after")
        await send(assistant, "assistant", "after")
        assert scripted_factory.constructed == 3
        assert (
            scripted_factory.clients[2].options.mcp_servers["homeassistant"]
            is new_facade_config
        )
        assert not assistant_client.disconnected
    finally:
        await asyncio.gather(butler.aclose(), assistant.aclose())


async def test_options_fresh_vs_resumed_memory_blocks(
        agent_fixture, scripted_factory, tmp_path, monkeypatch):
    """A fresh connect carries the session's memory view; warm turns never
    rebuild options, so a later commit does not reach the warm client."""
    from memory_serving_support import add, fact, ledger_store, wire
    store = ledger_store(tmp_path, [fact("thermostat", "OV-20C")])
    wire(monkeypatch, store)
    agent, send_turn = agent_fixture
    await send_turn("hello")
    opts0 = scripted_factory.clients[0].options
    assert "<memory>" in opts0.system_prompt and "OV-20C" in opts0.system_prompt
    add(store, [fact("boiler", "OV-LATER")])
    await send_turn("again")
    assert scripted_factory.constructed == 1  # no second options build


async def test_warm_reuse_process_error_clears_sid_and_retries_fresh(
    agent_fixture, monkeypatch,
):
    """Finding 2 (final-review): a warm-reuse turn that dies with a
    non-retryable ProcessError must still hit the stale-resume fallback
    (clear sid + retry fresh) instead of surfacing raw to the user — even
    though the pool's ``_build`` callback (agent.py's only pre-fix source
    of ``last_resume["sid"]``) is skipped on warm reuse.

    ``FlakyClient`` raises on its SECOND ``query()`` call — i.e. turn 1 on a
    freshly-connected client succeeds and warms the entry; turn 2, a warm
    REUSE of that same client instance, is the one that blows up.
    """
    from claude_agent_sdk import ProcessError

    class FlakyClient(ScriptedClient):
        def __init__(self, options, sid: str) -> None:
            super().__init__(options, sid=sid)
            self.query_count = 0

        async def query(self, prompt, session_id="default"):
            self.query_count += 1
            if self.query_count == 2:
                # Non-retryable: exit code 1, message matches no retryable
                # pattern (not rate/timeout/overloaded; type name carries
                # none of CLI/SDK/Connection) -> classified UNKNOWN.
                raise ProcessError("boom", exit_code=1)
            await super().query(prompt, session_id=session_id)

    class FlakyFactory:
        def __init__(self) -> None:
            self.constructed = 0
            self.clients: list[FlakyClient] = []

        def __call__(self, options) -> FlakyClient:
            self.constructed += 1
            c = FlakyClient(options, sid=f"sid-attempt-{self.constructed}")
            self.clients.append(c)
            return c

    factory = FlakyFactory()
    monkeypatch.setattr("sdk_client_pool._default_make_client", factory)

    agent, send_turn = agent_fixture

    reply1 = await send_turn("hello")
    assert reply1 is not None and reply1.content.endswith("hello")
    channel_key = build_scoped_session_key("telegram", "assistant", "42")
    assert agent._session_registry.get(channel_key)["sdk_session_id"] == (
        "sid-attempt-1"
    )
    assert factory.constructed == 1

    # Turn 2: warm reuse of the SAME client -> its 2nd query() raises the
    # non-retryable ProcessError. Pre-fix, last_resume["sid"] was None here
    # (only _build, which warm reuse skips, ever set it) so the fallback's
    # `if last_resume["sid"] is None: raise` re-raised straight to the
    # caller. Post-fix, on_decision recorded "sid-attempt-1" under the entry
    # lock regardless of reuse, so the fallback clears it and retries fresh.
    reply2 = await send_turn("again")
    # did NOT surface the ProcessError to the caller:
    assert reply2 is not None and reply2.content.endswith("again")

    # The retry-fresh reconnect constructed a brand-new client and the
    # registry now holds ITS sid — proof the stale one was actually cleared
    # and replaced, not just silently kept.
    assert factory.constructed == 2
    assert agent._session_registry.get(channel_key)["sdk_session_id"] == (
        "sid-attempt-2"
    )


async def test_aclose_closes_pool_and_unsubscribes(agent_fixture,
                                                   scripted_factory):
    agent, send_turn = agent_fixture
    await send_turn("hello")
    await agent.aclose()
    assert scripted_factory.clients[0].disconnected
    await agent._session_registry.notify_reset("telegram-42")  # no boom


def test_claude_agent_options_fields_all_classified():
    """Fails when the SDK adds an options field nobody classified as
    static / connect-time / query-borne (spec §Q6)."""
    KNOWN = {
        # connect-time (pool-owned): every field agent._build_options sets
        "model", "system_prompt", "allowed_tools", "disallowed_tools",
        "permission_mode", "max_turns", "mcp_servers", "hooks", "cwd",
        "resume", "setting_sources", "plugins", "stderr",
        # voice partial-message streaming (2026-07-11 design §2 point 1):
        # connect-time, derived from `channel` — True only for voice.
        "include_partial_messages",
        # #1111: static — every builder passes the same SDK_MAX_BUFFER_SIZE.
        "max_buffer_size",
        # connect-time, set only for a role's main session and fixed for its
        # life: the session's name and the echo of what Casa writes
        # (`extra_args`), and its one helper definition (`agents`).
        "agents", "extra_args",
        # defaults Casa does not set — audited 2026-07-11 against SDK
        # 0.2.114 (spec §Q6); the 0.2.128 field set is identical, and the
        # `actual` assertion below re-checks it against the installed SDK
        # on every run: none is turn-variable in Casa's usage.
        "add_dirs", "betas", "can_use_tool", "cli_path",
        "continue_conversation", "debug_stderr", "effort",
        "enable_file_checkpointing", "env", "fallback_model",
        "fork_session", "include_hook_events",
        "load_timeout_ms", "max_budget_usd",
        "max_thinking_tokens", "output_format", "permission_prompt_tool_name",
        "sandbox", "session_id", "session_store", "session_store_flush",
        "settings", "skills", "strict_mcp_config", "task_budget", "thinking",
        "tools", "user",
        # audited 2026-09-16 against SDK 0.2.153 (v0.315.0, #1002): three
        # fields appeared since 0.2.128, none turn-variable in Casa's usage —
        # `resume_session_at` / `resume_drops_turn` (0.2.137) truncate a
        # resume, which Casa never does (it resumes whole sessions);
        # `forward_subagent_text` streams subagent text blocks, and Casa
        # does not set it: a main's helpers report through their results.
        "resume_session_at", "resume_drops_turn", "forward_subagent_text",
    }
    actual = {f.name for f in dataclasses.fields(ClaudeAgentOptions)}
    assert actual <= KNOWN, (
        f"unclassified ClaudeAgentOptions fields {actual - KNOWN}: a new SDK "
        "field appeared — classify it static/connect-time/query-borne in the "
        "pooling spec §Q6 before extending this set"
    )


async def test_process_error_clear_declines_after_same_sid_reregistration(
    agent_fixture, monkeypatch,
):
    """#526: a concurrent turn that re-registered the SAME sid between this
    turn's resume decision and its ProcessError recovery moved the entry's
    registration GENERATION — the recovery's conditional clear must decline,
    and the retry must then RESUME that live session (pre-fix the sid-only
    guard matched, the entry was cleared, and the retry started fresh:
    continuity lost, and the cleared session was never consolidated)."""
    from claude_agent_sdk import ProcessError

    agent, send_turn = agent_fixture
    registry = agent._session_registry
    recorded_register: dict = {}
    real_register = registry.register

    async def recording_register(*args, **kwargs):
        recorded_register["args"] = args
        recorded_register["kwargs"] = kwargs
        await real_register(*args, **kwargs)

    monkeypatch.setattr(registry, "register", recording_register)

    class FlakyClient(ScriptedClient):
        def __init__(self, options, sid: str) -> None:
            super().__init__(options, sid=sid)
            self.query_count = 0

        async def query(self, prompt, session_id="default"):
            self.query_count += 1
            if self.query_count == 2:
                # Simulate T2: a concurrent same-key turn re-registers the
                # SAME sid (a successful resume of it) before T1's recovery
                # arm runs, then T1's attempt dies non-retryably.
                await real_register(
                    *recorded_register["args"], **recorded_register["kwargs"],
                )
                raise ProcessError("boom", exit_code=1)
            await super().query(prompt, session_id=session_id)

    class FlakyFactory:
        def __init__(self) -> None:
            self.constructed = 0
            self.clients: list[FlakyClient] = []

        def __call__(self, options) -> FlakyClient:
            self.constructed += 1
            c = FlakyClient(options, sid="sid-stable")
            self.clients.append(c)
            return c

    factory = FlakyFactory()
    monkeypatch.setattr("sdk_client_pool._default_make_client", factory)

    reply1 = await send_turn("hello")
    assert reply1 is not None and reply1.content.endswith("hello")
    channel_key = build_scoped_session_key("telegram", "assistant", "42")
    assert registry.get(channel_key)["sdk_session_id"] == "sid-stable"

    # Turn 2: warm reuse fails with ProcessError AFTER the same-sid
    # re-registration landed. The recovery clear must DECLINE.
    reply2 = await send_turn("again")
    assert reply2 is not None and reply2.content.endswith("again")

    # The retry saw the registry entry intact and RESUMED sid-stable —
    # pre-fix the clear emptied the entry and this reconnect was fresh
    # (options.resume None).
    assert factory.constructed == 2
    assert factory.clients[1].options.resume == "sid-stable"
    assert registry.get(channel_key)["sdk_session_id"] == "sid-stable"


# --------------------------------------------------------------------------
# A plugin setting changed by a plugin_env reload
# --------------------------------------------------------------------------


@pytest.fixture
def recording_clients(monkeypatch):
    """Every client the pool builds, each holding the plugin setting it
    connected with."""
    clients: list = []
    client_class = seen_at_connect(ScriptedClient)

    def make(options):
        clients.append(client_class(options))
        return clients[-1]
    monkeypatch.setattr("sdk_client_pool._default_make_client", make)
    return clients


async def test_a_changed_plugin_setting_reaches_the_next_turn_of_the_same_conversation(
        agent_fixture, recording_clients, monkeypatch):
    """A session's process keeps the environment it was started with. After a
    plugin_env reload that changed a value, the next turn runs on a new client
    that resumes the conversation; a reload that changes nothing replaces
    nothing, and neither does any later turn."""
    agent, send_turn = agent_fixture
    clients = recording_clients
    applied_at_start(monkeypatch, "old")

    await send_turn("hello")
    await reload_with(monkeypatch, "new")
    reply = await send_turn("again")

    assert len(clients) == 2
    first, second = clients
    assert (first.setting, second.setting) == ("old", "new")
    assert first.disconnected and not second.disconnected
    # the same conversation: the new client resumes what the first one began
    assert (first.options.resume, second.options.resume) == (None, "sid-scripted")
    assert reply.content.endswith("again") and second.queries[-1].endswith("again")

    await send_turn("and again")
    await reload_with(monkeypatch, "new")
    await send_turn("once more")
    assert len(clients) == 2 and not second.disconnected


async def test_verify_marks_an_agent_whose_session_runs_on_the_previous_settings(
        agent_fixture, monkeypatch, tmp_path, request):
    """Between the reload and the session's next turn, verify_plugin_state
    says the agent still runs on the previous settings, also while a turn
    that began before the reload is still running; the row is graded as
    before."""
    import agent as agent_mod
    import plugin_env_conf
    import system_requirements.manifest as sysreq
    from tools import _tool_verify_plugin_state
    agent, send_turn = agent_fixture
    monkeypatch.setattr(sysreq, "MANIFEST_PATH", tmp_path / "sysreq.yaml")
    monkeypatch.setattr(plugin_env_conf, "PLUGIN_ENV_CONF_PATH", tmp_path / "plugin-env.conf")
    plugin = entry("probe", ["resident:assistant"])
    mk_artifact(tmp_path / "store", "probe", plugin["artifact_id"])
    empty = tmp_path / "no-plugins"
    empty.mkdir()
    reload_snapshot(registry_path=mk_registry(tmp_path, [plugin]),
                    store_root=tmp_path / "store")
    request.addfinalizer(lambda: reload_snapshot(
        registry_path=mk_registry(empty, []), store_root=tmp_path / "store"))
    monkeypatch.setattr(agent_mod, "active_runtime",
                        SimpleNamespace(agents={"assistant": agent}), raising=False)
    applied_at_start(monkeypatch, "old")

    def row() -> dict:
        [target] = _tool_verify_plugin_state(
            plugin_name="probe", _registry_path=tmp_path / "registry.json",
            _store_root=tmp_path / "store")["targets"]
        assert (target["state"], target["ready"]) == ("active", True)
        return target

    in_turn, release = asyncio.Event(), asyncio.Event()

    class HeldClient(ScriptedClient):
        async def receive_response(self):
            if "hold" in (self.queries[-1] if self.queries else ""):
                in_turn.set()
                await release.wait()
            async for message in super().receive_response():
                yield message
    clients: list = []
    client_class = seen_at_connect(HeldClient)

    def make(options):
        clients.append(client_class(options))
        return clients[-1]
    monkeypatch.setattr("sdk_client_pool._default_make_client", make)

    await send_turn("hello")
    assert "previous_settings_in_use" not in row()
    held = asyncio.create_task(send_turn("hold this turn"))
    try:
        await asyncio.wait_for(in_turn.wait(), 5)
        await reload_with(monkeypatch, "new")
        assert row().get("previous_settings_in_use") is True
    finally:
        release.set()
        await held
    assert len(clients) == 1
    assert row().get("previous_settings_in_use") is True
    await send_turn("again")
    assert len(clients) == 2
    assert "previous_settings_in_use" not in row()
