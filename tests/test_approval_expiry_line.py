"""An approval card nobody answered in time (#1802).

The card's own text changes to Expired, and the agent the decision would have
gone to reads one line of Casa's own in its conversation, its main: nobody
tapped, so the line is nobody's message. What the agent writes in that turn is
not posted; it tells the person on purpose, with ``send_message``.

The household is the one ``test_main_turns`` drives; the challenge is a real
coordinator's on a real broker, over the fake channel ``test_authz_grants``
posts cards through.
"""
from __future__ import annotations

import tools as tools_mod
from sdk_stream import echo, init, result, text
from test_authz_grants import _create, _fresh_env, _settle
from test_main_turns import (  # noqa: F401 — fixtures
    OPERATOR, Side, _OneShot, everything, home, household, notes_of, said,
)

CANONICAL = '{"guests":["anna@example.com"],"title":"Q1 planning"}'


async def _expire(home, monkeypatch, *, target_role: str, enforcement_role: str):
    """Raise a card whose decision goes to *target_role* and let its time run
    out, as the broker's own deadline does."""
    broker, coord, channel = _fresh_env(monkeypatch)
    key, handle = _create(coord, channel, chat_id=OPERATOR, operator_id=OPERATOR,
                          target_role=target_role, enforcement_role=enforcement_role,
                          tool_name="send_invitation", canonical_json=CANONICAL)
    assert await handle.settled_post() == "posted"
    ch = coord._entries[key]
    broker._on_timeout(("resident_ask", ch.scope, ch.rid))
    await _settle()
    return channel


async def test_an_expired_card_is_one_line_of_casas_in_the_agents_main(home, monkeypatch):
    ellen = home.ellen
    channel = await _expire(home, monkeypatch, target_role="assistant",
                            enforcement_role="assistant")

    assert "expired" in channel.edits[-1][2].lower() and channel.dispatches == []
    [line] = [m for m in home.bus._log if m.target == "assistant"]
    assert line.source == "casa" and line.context["synthetic"] == "tree_note"
    assert line.context["chat_id"] == str(OPERATOR)
    assert "_operator_turn" not in line.context and line.trusted_user_origin is None
    assert line.content.startswith("[authorization expired]")
    assert CANONICAL in line.content

    u = await ellen.sdk.wrote()
    ellen.sdk.feed(init(), echo(u), text("Noted."))
    await ellen.sdk.read()
    sent = await ellen.in_session(lambda: tools_mod.send_message.handler(
        {"message": "The invitation was not approved in time, so it was not sent."}))
    assert "Error" not in sent["content"][0]["text"]
    ellen.sdk.feed(text("Done."), result())
    await ellen.finished()

    assert notes_of(ellen) == [line.content]
    assert said(ellen.bot) == ["The invitation was not approved in time, so it was not sent."]
    assert ellen.bot.drafts == [] and ellen.bot.edits == []


async def test_a_delegated_calls_expiry_goes_to_the_agent_that_delegated(home, monkeypatch):
    await _expire(home, monkeypatch, target_role="assistant", enforcement_role="finance")

    [line] = list(home.bus._log)
    assert line.target == "assistant"
    assert "finance calling send_invitation" in line.content
    u = await home.ellen.sdk.wrote()
    home.ellen.sdk.feed(init(), echo(u), result())
    await home.ellen.finished()
    assert everything(home.alex.bot) == ([], [], [], [], [])


async def test_an_expiry_for_an_agent_with_no_chat_writes_nothing(home, monkeypatch):
    channel = await _expire(home, monkeypatch, target_role="configurator",
                            enforcement_role="configurator")

    assert "expired" in channel.edits[-1][2].lower()
    assert list(home.bus._log) == []
