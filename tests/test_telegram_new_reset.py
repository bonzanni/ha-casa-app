# tests/test_telegram_new_reset.py
"""Telegram /new command interception (spec §4.2 #2, C2).

Drives TelegramChannel._handle with a fake Update carrying "/new" and
asserts that (a) the session is reset via reset_channel, (b) the /new
text is NOT forwarded to the bus/agent, and (c) an ack is sent to the
user. Uses the same _FakeBot / _FakeApp pattern as test_telegram_rate_limit.
"""
from __future__ import annotations

import types
from unittest.mock import patch

import pytest

from bus import BusMessage, MessageBus
from channels.telegram import TelegramChannel
from session_registry import build_scoped_session_key
from session_reg_helpers import STUB_BINDING_DIGEST, STUB_SPEAKER_PROV, STUB_USER_PROV

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

# /new keys off self.default_agent ("assistant" for _make_channel below).
_KEY_42 = build_scoped_session_key("telegram", "assistant", "42")


class _FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_message(self, **kwargs) -> object:
        self.sent.append(kwargs)
        return types.SimpleNamespace(message_id=1)


class _FakeApp:
    def __init__(self) -> None:
        self.bot = _FakeBot()


def _fake_update(chat_id: str, text: str) -> object:
    user = types.SimpleNamespace(first_name="Nicola", id=1)
    message = types.SimpleNamespace(text=text, message_id=7)
    chat = types.SimpleNamespace(id=chat_id)
    return types.SimpleNamespace(
        message=message,
        effective_chat=chat,
        effective_user=user,
    )


async def _drain_bus(bus: MessageBus, target: str = "assistant") -> list[BusMessage]:
    q = bus.queues.get(target)
    if q is None:
        return []
    out: list[BusMessage] = []
    while not q.empty():
        _prio, _seq, msg = q.get_nowait()
        out.append(msg)
        q.task_done()
    return out


async def _noop(_msg: BusMessage) -> None:
    return None


def _make_channel(
    *,
    session_registry=None,
) -> tuple[TelegramChannel, MessageBus, _FakeApp]:
    bus = MessageBus()
    bus.register("assistant", _noop)
    ch = TelegramChannel(
        known_bot_id=111,
        bot_token="T",
        chat_id="0",
        default_agent="assistant",
        bus=bus,
    )
    ch._start_typing = lambda *a, **k: None  # type: ignore[assignment]
    app = _FakeApp()
    ch._app = app  # type: ignore[assignment]
    ch._session_registry = session_registry
    return ch, bus, app


class TestTelegramNewReset:
    async def test_new_does_not_reach_bus(self, tmp_path):
        """The /new text must never be forwarded to the agent bus."""
        from session_registry import SessionRegistry

        reg = SessionRegistry(str(tmp_path / "s.json"))
        await reg.register(_KEY_42, "assistant", "sid-1", binding_digest=STUB_BINDING_DIGEST, speaker_provenance=STUB_SPEAKER_PROV, user_provenance=STUB_USER_PROV)
        ch, bus, app = _make_channel(session_registry=reg)

        await ch._handle(_fake_update("42", "/new"), None)

        queued = await _drain_bus(bus)
        assert queued == [], "/new must not be forwarded to the agent bus"

    async def test_new_ack_is_sent(self, tmp_path):
        """An acknowledgement message must be sent to the chat after /new."""
        from session_registry import SessionRegistry

        reg = SessionRegistry(str(tmp_path / "s.json"))
        await reg.register(_KEY_42, "assistant", "sid-1", binding_digest=STUB_BINDING_DIGEST, speaker_provenance=STUB_SPEAKER_PROV, user_provenance=STUB_USER_PROV)
        ch, bus, app = _make_channel(session_registry=reg)

        await ch._handle(_fake_update("42", "/new"), None)

        assert len(app.bot.sent) == 1, "exactly one ack must be sent"
        ack = app.bot.sent[0]
        assert ack["chat_id"] == "42"
        assert "fresh" in ack["text"].lower()

    async def test_new_clears_registry_entry(self, tmp_path):
        """After /new the registry entry must be gone (next turn starts fresh)."""
        from session_registry import SessionRegistry

        reg = SessionRegistry(str(tmp_path / "s.json"))
        await reg.register(_KEY_42, "assistant", "sid-1", binding_digest=STUB_BINDING_DIGEST, speaker_provenance=STUB_SPEAKER_PROV, user_provenance=STUB_USER_PROV)
        ch, bus, app = _make_channel(session_registry=reg)

        await ch._handle(_fake_update("42", "/new"), None)

        assert reg.get(_KEY_42) is None, "registry pointer must be cleared"

    async def test_new_no_registry_wired_still_acks(self):
        """When _session_registry is None (pre-Task-9), /new still acks the user."""
        ch, bus, app = _make_channel(session_registry=None)

        await ch._handle(_fake_update("99", "/new"), None)

        queued = await _drain_bus(bus)
        assert queued == [], "/new must not reach the bus even without registry"
        assert len(app.bot.sent) == 1
        assert "fresh" in app.bot.sent[0]["text"].lower()

    async def test_new_with_suffix_is_intercepted(self, tmp_path):
        """/new followed by trailing text is still treated as a reset command."""
        from session_registry import SessionRegistry

        reg = SessionRegistry(str(tmp_path / "s.json"))
        ch, bus, app = _make_channel(session_registry=reg)

        await ch._handle(_fake_update("55", "/new please"), None)

        queued = await _drain_bus(bus)
        assert queued == [], "/new <suffix> must not reach the bus"
        assert len(app.bot.sent) == 1

    async def test_regular_message_still_reaches_bus(self):
        """Non-/new messages must continue to flow to the bus unaffected."""
        ch, bus, app = _make_channel()

        await ch._handle(_fake_update("42", "hello"), None)

        queued = await _drain_bus(bus)
        assert len(queued) == 1
        assert queued[0].content == "hello"
        assert app.bot.sent == []


class TestNewSerializesWithFollowUps:
    async def test_follow_up_waits_for_reset_same_chat_other_chats_flow(self, tmp_path):
        """#317: handlers run with block=False, so a message sent right after
        /new used to race the reset (resuming the dying session, or having its
        fresh session erased). The channel must serialize /new with same-chat
        follow-ups while other chats keep flowing."""
        import asyncio

        from session_registry import SessionRegistry

        reg = SessionRegistry(str(tmp_path / "s.json"))
        ch, bus, app = _make_channel(session_registry=reg)

        reset_started = asyncio.Event()
        release_reset = asyncio.Event()

        async def gated_reset(channel_key, registry):
            reset_started.set()
            await release_reset.wait()

        with patch("session_registry.reset_channel", gated_reset):
            new_task = asyncio.ensure_future(
                ch._handle(_fake_update("42", "/new"), None)
            )
            await asyncio.wait_for(reset_started.wait(), timeout=1)

            follow_up = asyncio.ensure_future(
                ch._handle(_fake_update("42", "hello"), None)
            )
            for _ in range(10):
                await asyncio.sleep(0)
            assert await _drain_bus(bus) == [], (
                "a same-chat follow-up must not reach the bus mid-reset"
            )

            # An unrelated chat is not blocked by 42's reset.
            await asyncio.wait_for(
                ch._handle(_fake_update("43", "other chat"), None), timeout=1,
            )
            other = await _drain_bus(bus)
            assert [m.content for m in other] == ["other chat"]

            release_reset.set()
            await asyncio.wait_for(new_task, timeout=1)
            await asyncio.wait_for(follow_up, timeout=1)

        queued = await _drain_bus(bus)
        assert [m.content for m in queued] == ["hello"], (
            "the follow-up must flow to the bus once the reset completes"
        )


# --- /new in an agent's main, with helpers running -------------------------------------------
#
# Driven over a real agent, its endpoint, the real ``reset_channel`` and the
# reset listener the agent registers: the household of the main-session tests,
# whose session streams are fed by hand.

from test_main_turns import (  # noqa: E402,F401 — the household fixtures
    WAIT as _WAIT, his, his_turn, home, household, notes_of,
)
from sdk_stream import echo, init, result, settle, started, text  # noqa: E402

_W1, _W2 = "a3f09c2d18e47b560", "a7b1e44c0d92f6a35"
_FRESH = "Starting fresh — I still remember what matters."


def _new_from_him(side):
    from own_voice_world import OPERATOR
    side.ep._session_registry = side.agent._session_registry
    return side.ep._handle(_fake_update(str(OPERATOR), "/new"), None)


async def test_new_says_what_it_stopped_and_asks_nobody_to_carry_on(home):
    import asyncio

    alex = home.alex
    await his_turn(home, alex, "check my statements",
                   started(_W1, description="Check the bank statements"))
    client = alex.sdk.last
    # a turn of his is still running when /new arrives, and starts a helper
    await home.bus.send(his("and the invoice", alex))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), started(_W2, description="Find last year's invoice"))
    await alex.sdk.read()

    reset = asyncio.create_task(_new_from_him(alex))
    await settle()
    assert [m["text"] for m in alex.bot.sent] == [_FRESH]       # at once, as today
    assert not reset.done()                                    # the turn holds the session
    alex.sdk.feed(text("On it."), result())
    await alex.finished()
    await asyncio.wait_for(reset, _WAIT)

    assert [m["text"] for m in alex.bot.sent] == [
        _FRESH, "I've stopped: Check the bank statements; Find last year's invoice."]
    assert client.disconnects == 1 and home.registry.get(alex.key) is None
    await settle()
    assert notes_of(alex) == []                    # nobody is asked to carry on
    assert len(alex.turns) == 2


async def test_new_with_nothing_running_says_only_todays_line(home):
    import asyncio

    alex = home.alex
    await his_turn(home, alex, "hello")
    client = alex.sdk.last
    await asyncio.wait_for(_new_from_him(alex), _WAIT)
    assert [m["text"] for m in alex.bot.sent] == [_FRESH]
    assert client.disconnects == 1 and home.registry.get(alex.key) is None
    await settle()
    assert notes_of(alex) == []


async def test_the_stopped_line_is_folded_and_bounded(home):
    """Each helper's description is shown on one line, without a doubled
    full stop, and the line stays within one Telegram message however many
    helpers there were."""
    import asyncio

    from role_tree import STOPPED_LINE_MAX

    alex = home.alex
    many = [started(f"a{n:016x}", description=f"Helper number {n}, with a long task " + "y" * 200)
            for n in range(40)]
    await his_turn(home, alex, "lots",
                   started(_W1, description="Check the\nbank   statements."), *many)
    await asyncio.wait_for(_new_from_him(alex), _WAIT)

    _ack, line = [m["text"] for m in alex.bot.sent]
    assert line.startswith("I've stopped: Check the bank statements; Helper number 0")
    assert "\n" not in line and ".." not in line and line.endswith(".")
    assert len(line) <= STOPPED_LINE_MAX
