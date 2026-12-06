"""#1781: a turn that ends sending nothing takes its draft off the screen.

Ending a draft stream only stops its calls; Telegram keeps showing the draft
until the bot sends a message or about 30 s pass, and has no call that removes
one. ``TelegramChannel.turn_finished`` — the hook a turn that sends nothing
calls — therefore sends one invisible, silent message and deletes it, when the
turn's stream made a draft call and no other draft is being written in that
chat (INV-TG-027).
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from channels.telegram_draft import DraftStream
from telegram_channel_double import _mk_channel_with_fake_bot

pytestmark = [pytest.mark.unit]

CHAT = 100


def _channel():
    ch, bot = _mk_channel_with_fake_bot()
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=777))
    bot.delete_message = AsyncMock(return_value=True)
    return ch, bot


async def _turn(ch, *, wait_for_draft: bool) -> dict:
    """Open a turn's draft in CHAT; let it make its first call or not; end it."""
    context = {"chat_id": CHAT, "cid": "c1"}
    on_token = ch.create_on_token(context)
    stream = context["_draft_stream"]
    if wait_for_draft:
        for _ in range(100):
            if stream.shown:
                break
            await asyncio.sleep(0.01)
        assert stream.shown
    on_token.end()
    return context


def _clear_calls(bot):
    return [c for c in bot.send_message.await_args_list
            if c.kwargs.get("text") == "⁠"]


async def test_a_silent_turn_with_a_shown_draft_sends_and_deletes_one_hidden_message():
    ch, bot = _channel()
    context = await _turn(ch, wait_for_draft=True)
    await ch.turn_finished(context)
    clears = _clear_calls(bot)
    assert len(clears) == 1
    assert clears[0].kwargs == {"chat_id": CHAT, "text": "⁠",
                                "disable_notification": True}
    bot.delete_message.assert_awaited_once_with(chat_id=CHAT, message_id=777)


async def test_no_message_when_the_draft_was_never_sent():
    ch, bot = _channel()
    context = await _turn(ch, wait_for_draft=False)
    await ch.turn_finished(context)
    assert _clear_calls(bot) == []
    bot.delete_message.assert_not_awaited()


async def test_no_message_while_another_draft_is_written_in_the_same_chat():
    ch, bot = _channel()
    context = await _turn(ch, wait_for_draft=True)
    newer = ch.create_on_token({"chat_id": CHAT, "cid": "c2"})
    try:
        await ch.turn_finished(context)
        assert _clear_calls(bot) == []
        bot.delete_message.assert_not_awaited()
    finally:
        newer.end()


async def test_a_turn_without_a_draft_sends_nothing():
    ch, bot = _channel()
    await ch.turn_finished({"chat_id": CHAT, "cid": "c3"})
    assert _clear_calls(bot) == []


async def test_a_failed_clear_is_logged_and_the_turn_goes_on(caplog):
    ch, bot = _channel()
    bot.delete_message = AsyncMock(side_effect=RuntimeError("boom"))
    context = await _turn(ch, wait_for_draft=True)
    await ch.turn_finished(context)          # does not raise
    assert "draft not cleared" in caplog.text


async def test_shown_is_set_before_the_call_so_a_call_cut_short_counts():
    started = asyncio.Event()

    async def send(text):
        started.set()
        await asyncio.sleep(10)

    stream = DraftStream(send=send, cid="c", interval=0.0)
    stream.start()
    await asyncio.wait_for(started.wait(), 1)
    stream.end()
    assert stream.shown
