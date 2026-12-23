"""A protected call's approval card leads with what the plugin says the call
acts on.

Every case registers real plugins through ``tool_descriptions.schedule_fill``
(each a stdio server started from its own folder), raises the card through the
real ``ChallengeCoordinator.get_or_create`` over a fresh real ``VerdictBroker``,
and reads what reached the chat from the channel double. Only the card writer's
model call is replaced. "Today's card" is always the card the same call gets
from the same plugin without a describe tool, so nothing here restates how a
card is worded. Calls to the plugin are counted, never assumed.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import approval_card
import card_lookup
import plugin_grants
import tool_descriptions as td
from authz_grants import GrantStore, canonical_args_hash, canonical_args_json
from text_util import utf16_len

import test_authz_grants as grants_h
import test_card_lookup as lk

pytestmark = pytest.mark.asyncio

ARGS = {"account_id": "3f9c2a71"}
SAVINGS = '{"lines": [{"label": "Account", "value": "Savings, ING"}]}'
CURRENT = '{"lines": [{"label": "Account", "value": "Current, Rabo"}]}'
MODEL_REPLY = json.dumps({
    "action": "forget an account",
    "summary": "Removes the account and its transactions.",
    "lines": [{"label": "Account id", "value": "3f9c2a71", "sensitive": False}],
})


@pytest.fixture(autouse=True)
async def _fresh():
    td._reset_for_tests()
    approval_card.clear_cache()
    yield
    await card_lookup.drain()
    while td._tasks:
        await asyncio.sleep(0.005)
    td._reset_for_tests()
    approval_card.clear_cache()


@pytest.fixture(params=["model", "fallback"])
def writer(request, monkeypatch):
    """The card writer answers with a card, or fails so Casa's own card is used."""
    async def _ask(system, user):
        if request.param == "fallback":
            raise RuntimeError("model unavailable")
        return MODEL_REPLY
    monkeypatch.setattr(approval_card, "_ask", _ask)
    return request.param


async def _install(*plugins):
    """What a session build does for its plugins: bind the loop, list them."""
    td.bind_loop(asyncio.get_running_loop())
    td.schedule_fill(SimpleNamespace(plugins=list(plugins)))
    await asyncio.sleep(0)
    while td._tasks:
        await asyncio.sleep(0.005)


async def _lookups_done():
    """Every lookup that was started has asked, answered and shut its server
    down by itself. Nothing is cancelled here, so a lookup that should not have
    been started still reaches the plugin and is counted."""
    for _ in range(5):
        await asyncio.sleep(0)
    async with asyncio.timeout(10):
        while card_lookup._TASKS:
            await asyncio.sleep(0.01)


def _raise(coord, channel, rp, *, tool="forget", args=ARGS, server=None, grants=None):
    """Raise the card of one call of *rp*'s protected *tool*, with the fields
    the authorization hook takes from the protected-tool map: the runtime id,
    the declared name, the server (named only for a plugin with several) and
    whether the declared name is the one that runs."""
    protected = plugin_grants.protected_map(SimpleNamespace(plugins=[rp]))
    (runtime, entry), = [(name, e) for name, e in protected.items()
                         if e["tool"] == tool and e.get("server") == server]
    key = grants_h._key(artifact_id=rp.artifact_id, tool_name=runtime,
                        args_hash=canonical_args_hash(args))
    handle = coord.get_or_create(
        key, chat_id=key.chat_id, operator_id=key.operator_id, target_role="finance",
        tool_name=runtime, canonical_json=canonical_args_json(args),
        enforcement_role="finance", channel=channel,
        grants=GrantStore() if grants is None else grants, display_name="Alex",
        plugin=entry["plugin"], declared_tool=entry["tool"],
        server=entry.get("server", ""), exact=entry.get("exact", True))
    return key, handle


async def _card(monkeypatch, rp, **call):
    """Raise one card for a call of *rp*'s tool; its text and entity spans."""
    _broker, coord, channel = grants_h._fresh_env(monkeypatch)
    _key_, handle = _raise(coord, channel, rp, **call)
    assert await handle.settled_post() == "posted"
    assert len(channel.posts) == 1
    spans = [(e.type, e.offset, e.length) for e in channel.post_entities[0] or []]
    return channel.posts[0][2], spans


async def _todays_card(monkeypatch, tmp_path, **call):
    """The card the same call gets from the same plugin with no describe tool."""
    plain = lk._plugin(tmp_path / "plain", declare=None, artifact="art-plain")
    await _install(plain)
    card = await _card(monkeypatch, plain, **call)
    approval_card.clear_cache()
    assert lk._calls(plain) == []
    return card


def _led_by(card_text: str, lead: str, writer: str) -> str:
    """*card_text* with *lead* as its first line: under the summary of a card
    the model wrote, under the title of Casa's own."""
    title, _, rest = card_text.partition("\n\n")
    if writer == "model":
        summary, _, lines = rest.partition("\n\n")
        return f"{title}\n\n{summary}\n\n{lead}\n{lines}"
    return f"{title}\n\n{lead}\n{rest}"


async def test_a_protected_calls_card_leads_with_the_plugins_line(
        monkeypatch, tmp_path, writer):
    today, _spans = await _todays_card(monkeypatch, tmp_path)
    # Two installed plugins of the same name: the one whose tool is called is asked.
    # Two installed versions of one plugin: each call's card asks the version
    # whose tool is called, whichever was registered first or last.
    older = lk._plugin(tmp_path / "one", answer=SAVINGS, artifact="art-1")
    newer = lk._plugin(tmp_path / "two", answer=CURRENT, artifact="art-2")
    await _install(older, newer)
    asked = {"tool": "describe_call", "args": {"tool": "forget", "arguments": ARGS}}

    text, spans = await _card(monkeypatch, newer)
    approval_card.clear_cache()
    older_text, _spans = await _card(monkeypatch, older)
    await _lookups_done()

    assert text == _led_by(today, "Account: Current, Rabo", writer)
    assert older_text == _led_by(today, "Account: Savings, ING", writer)
    assert lk._calls(newer) == [asked] and lk._calls(older) == [asked]
    # Telegram counts in UTF-16 units, and the title's emoji is two of them.
    assert ("bold", utf16_len(text[:text.index("Account:")]), len("Account:")) in spans


async def test_the_declared_names_reach_the_plugin_as_declared(monkeypatch, tmp_path, writer):
    manifest_tools = {"record.describe": lk.S, "account__forget": lk.S}
    rp = lk._plugin(tmp_path / "p", answer=SAVINGS, declare="record.describe",
                    protected=("account__forget",),
                    tools=("record.describe", "account__forget"))
    rp.manifest["casa"]["resultContract"]["tools"] = manifest_tools
    await _install(rp)

    text, _spans = await _card(monkeypatch, rp, tool="account__forget")

    assert "\nAccount: Savings, ING\n" in text
    assert lk._calls(rp) == [
        {"tool": "record.describe", "args": {"tool": "account__forget", "arguments": ARGS}}]


async def test_a_call_without_arguments_is_looked_up_too(monkeypatch, tmp_path, writer):
    rp = lk._plugin(tmp_path / "p", answer=SAVINGS)
    await _install(rp)

    text, _spans = await _card(monkeypatch, rp, args={})

    assert "\n\nAccount: Savings, ING" in text
    assert lk._calls(rp) == [
        {"tool": "describe_call", "args": {"tool": "forget", "arguments": {}}}]


async def test_a_repeated_call_makes_no_second_lookup(monkeypatch, tmp_path, writer):
    rp = lk._plugin(tmp_path / "p", answer=SAVINGS)
    await _install(rp)
    _broker, coord, channel = grants_h._fresh_env(monkeypatch)

    _key_, first = _raise(coord, channel, rp)
    assert await first.settled_post() == "posted"
    _key_, again = _raise(coord, channel, rp)
    assert await again.settled_post() == "posted"
    await _lookups_done()

    assert first.created and not again.created
    assert len(channel.posts) == 1
    assert len(lk._calls(rp)) == 1


async def test_a_new_card_for_the_same_call_asks_again(monkeypatch, tmp_path, writer):
    rp = lk._plugin(tmp_path / "p", answer=SAVINGS)
    await _install(rp)
    broker, coord, channel = grants_h._fresh_env(monkeypatch)

    key, first = _raise(coord, channel, rp)
    assert await first.settled_post() == "posted"
    grants_h._tap(broker, coord._entries[key], 1, actor=key.operator_id)   # denied: the card is over
    await grants_h._settle()
    assert key not in coord._entries
    lk._set_answer(rp, CURRENT)                              # the record was renamed since
    _key_, second = _raise(coord, channel, rp)
    assert await second.settled_post() == "posted"

    assert second.created
    assert [("Savings, ING" in p[2], "Current, Rabo" in p[2]) for p in channel.posts] == [
        (True, False), (False, True)]
    assert len(lk._calls(rp)) == 2


async def test_no_lookup_when_the_tool_name_is_not_exact(monkeypatch, tmp_path, writer):
    """A protected tool declared with a dot runs under another spelling, so the
    card names the call by its runtime id and the plugin is not asked."""
    def dotted(root, **over):
        rp = lk._plugin(root, protected=("account.forget",),
                        tools=("describe_call", "account.forget"), **over)
        rp.manifest["casa"]["resultContract"]["tools"] = {
            "describe_call": lk.S, "account.forget": lk.S}
        return rp

    plain = dotted(tmp_path / "plain", declare=None, artifact="art-plain")
    rp = dotted(tmp_path / "p", answer=SAVINGS)
    await _install(plain, rp)
    today = await _card(monkeypatch, plain, tool="account.forget")
    approval_card.clear_cache()

    card = await _card(monkeypatch, rp, tool="account.forget")
    await _lookups_done()

    assert card == today and "Savings" not in card[0]
    assert lk._calls(rp) == []


async def test_no_lookup_for_a_plugin_with_more_than_one_server(monkeypatch, tmp_path, writer):
    """The describe tool is not told which server a call is for: a plugin that
    declares a second server, here one reached by URL, gets no lookup for a
    call on either."""
    def two_servers(root, **over):
        rp = lk._plugin(root, **over)
        path = Path(rp.path) / ".mcp.json"
        config = json.loads(path.read_text())
        config["mcpServers"]["remote"] = {"type": "http", "url": "http://127.0.0.1:9/mcp"}
        path.write_text(json.dumps(config))
        return rp

    plain = two_servers(tmp_path / "plain", declare=None, artifact="art-plain")
    rp = two_servers(tmp_path / "p", answer=SAVINGS)
    await _install(plain, rp)

    for server in ("remote", rp.name):
        today = await _card(monkeypatch, plain, server=server)
        approval_card.clear_cache()
        card = await _card(monkeypatch, rp, server=server)
        approval_card.clear_cache()
        await _lookups_done()
        assert card == today and "Savings" not in card[0]
    assert lk._calls(rp) == []


async def test_no_lookup_for_a_plugin_that_declares_none(monkeypatch, tmp_path, writer):
    rp = lk._plugin(tmp_path / "p", answer=SAVINGS, declare=None)
    await _install(rp)

    text, _spans = await _card(monkeypatch, rp)

    assert "Savings" not in text
    assert lk._calls(rp) == [] and not card_lookup._TASKS


async def test_a_declaration_without_a_contract_costs_no_card(monkeypatch, tmp_path, writer):
    today = await _todays_card(monkeypatch, tmp_path)
    rp = lk._plugin(tmp_path / "p", answer=SAVINGS)
    del rp.manifest["casa"]["resultContract"]                # the declaration is now invalid
    await _install(rp)

    card = await _card(monkeypatch, rp)

    assert card == today
    assert lk._calls(rp) == []


@pytest.mark.parametrize("failure", ["slow", "malformed", "error", "empty"])
async def test_a_failed_lookup_posts_exactly_todays_card(
        monkeypatch, tmp_path, writer, failure):
    today = await _todays_card(monkeypatch, tmp_path)
    monkeypatch.setattr(card_lookup, "LOOKUP_BUDGET_S", 0.4)
    rp = lk._plugin(tmp_path / "p", **{
        "slow": dict(answer=SAVINGS, delay=1.5),
        "malformed": dict(answer="Account: Savings, ING"),
        "error": dict(answer=SAVINGS, is_error=True),
        "empty": dict(answer='{"lines": []}'),
    }[failure])
    await _install(rp)

    started = time.monotonic()
    card = await _card(monkeypatch, rp)
    took = time.monotonic() - started

    assert card == today
    assert took < 1.2                                        # the budget, not the server's 1.5 s
    assert len(lk._calls(rp)) == 1                           # asked once, not again


@pytest.mark.parametrize("tap", [0, 1], ids=["approved", "denied"])
async def test_after_the_tap_the_card_reads_as_today_and_nothing_is_asked_again(
        monkeypatch, tmp_path, writer, tap):
    async def _tapped(rp):
        broker, coord, channel = grants_h._fresh_env(monkeypatch)
        grants = GrantStore()
        key, handle = _raise(coord, channel, rp, grants=grants)
        assert await handle.settled_post() == "posted"
        grants_h._tap(broker, coord._entries[key], tap, actor=key.operator_id)
        await grants_h._settle()
        # The approved call runs on its grant; no card, so nothing to look up.
        return [e[2] for e in channel.edits], grants.consume(key)

    plain = lk._plugin(tmp_path / "plain", declare=None, artifact="art-plain")
    rp = lk._plugin(tmp_path / "p", answer=SAVINGS)
    await _install(plain, rp)
    today = await _tapped(plain)
    approval_card.clear_cache()

    after = await _tapped(rp)
    await _lookups_done()

    assert after == today and after[1] is (tap == 0)
    assert len(after[0]) == 1 and "Savings" not in after[0][0]
    assert len(lk._calls(rp)) == 1
