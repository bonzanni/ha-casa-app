"""Steps the consent-lapse tests share (#1748): a card's own timeout, a tap,
and a Telegram double whose post can be held.

Every step goes through the real broker and coordinator. A timeout is the
broker's own timer, with the consent TTL shortened; a tap is the claim, the
commit and the synchronous commit step the Telegram handler runs.
"""
from __future__ import annotations

import asyncio

#: Long enough for a card to be written and posted, short enough to wait for.
TTL_S = 0.3


def short_ttl(monkeypatch) -> None:
    """Every plugin consent card expires after :data:`TTL_S`."""
    import callback_consent
    import event_consent
    import trigger_consent

    monkeypatch.setattr(callback_consent, "CALLBACK_CONSENT_TTL_S", TTL_S)
    monkeypatch.setattr(trigger_consent, "TRIGGER_CONSENT_TTL_S", TTL_S)
    monkeypatch.setattr(event_consent, "EVENT_CONSENT_TTL_S", TTL_S)


async def settle() -> None:
    """Let a card's post, or a finish hook, run."""
    for _ in range(8):
        await asyncio.sleep(0)


async def expire() -> None:
    """Wait until every live card has settled (its timeout, under
    :func:`short_ttl`) and its finish hook has run."""
    import verdict_broker

    await settle()
    broker = verdict_broker.BROKER
    loop = asyncio.get_running_loop()
    give_up = loop.time() + 10
    while broker._live and loop.time() < give_up:
        await asyncio.sleep(0.02)
    assert not broker._live, "a consent card never timed out"
    await broker.drain_hooks()
    await settle()


def open_cards() -> list:
    """The coordinator's live challenges."""
    import authz_grants

    return list(authz_grants.CHALLENGES._entries.values())


async def tap(option_index: int) -> None:
    """The operator taps the one open card (0 Approve, 1 Deny)."""
    import verdict_broker

    await settle()
    (ch,) = open_cards()
    broker = verdict_broker.BROKER
    claim = broker.claim(namespace="resident_ask", scope=ch.scope,
                         request_id=ch.rid, option_index=option_index,
                         actor_id=ch.req.meta["operator_id"])
    assert not isinstance(claim, str), f"claim rejected: {claim}"
    assert broker.commit(claim) is True
    ch.req.meta["on_commit_sync"](option_index)
    await broker.drain_hooks()
    await settle()


class Telegram:
    """Casa's endpoint, recording every keyboard Telegram accepted.

    ``deliver=False`` makes a post return no message id. ``hold()`` makes
    the next posts wait for ``release()`` before they return theirs."""

    chat_id = "100"
    default_agent = "assistant"
    bot_id = 111
    has_bot_id = True

    def __init__(self) -> None:
        self.posts: list = []
        self.edits: list = []
        self.deliver = True
        self.on_identity = None
        self._gate: "asyncio.Event | None" = None

    def hold(self) -> None:
        self._gate = asyncio.Event()

    def release(self) -> None:
        gate, self._gate = self._gate, None
        if gate is not None:
            gate.set()

    async def post_dm_keyboard(self, *, chat_id, request_id, text, options,
                               entities=None):
        if not self.deliver:
            return None
        if self._gate is not None:
            await self._gate.wait()
        self.posts.append((chat_id, request_id, text, tuple(options)))
        return 55

    async def edit_dm_message(self, chat_id, message_id, text, literal=False):
        self.edits.append(text)
        return True
