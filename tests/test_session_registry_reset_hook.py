"""AR-4: /new closes the warm client before it drops the session pointer."""
from __future__ import annotations

import pytest

from session_registry import SessionRegistry
from session_reg_helpers import STUB_BINDING_DIGEST, STUB_SPEAKER_PROV, STUB_USER_PROV

pytestmark = pytest.mark.asyncio


async def test_notify_reset_calls_listener_and_unsubscribes(tmp_path):
    reg = SessionRegistry(str(tmp_path / "sessions.json"))
    calls = []

    async def listener(key):
        calls.append(key)

    unsub = reg.add_reset_listener(listener)
    await reg.notify_reset("telegram-1")
    assert calls == ["telegram-1"]
    unsub()
    await reg.notify_reset("telegram-1")
    assert calls == ["telegram-1"]


async def test_notify_reset_survives_listener_error(tmp_path):
    reg = SessionRegistry(str(tmp_path / "sessions.json"))
    async def bad(key): raise RuntimeError("boom")
    seen = []
    async def good(key): seen.append(key)
    reg.add_reset_listener(bad)
    reg.add_reset_listener(good)
    await reg.notify_reset("k")            # must not raise
    assert seen == ["k"]


async def test_reset_channel_notifies_before_the_pointer_drops(tmp_path):
    """The pool close runs while the pointer still names the session, and the
    pointer is gone once the reset returns."""
    from session_registry import reset_channel

    reg = SessionRegistry(str(tmp_path / "sessions.json"))
    await reg.register("telegram-1", "assistant", "sid-1", binding_digest=STUB_BINDING_DIGEST, speaker_provenance=STUB_SPEAKER_PROV, user_provenance=STUB_USER_PROV)
    seen = []

    async def listener(key):
        seen.append((key, (reg.get(key) or {}).get("sdk_session_id")))
    reg.add_reset_listener(listener)

    await reset_channel("telegram-1", reg)
    assert seen == [("telegram-1", "sid-1")]
    assert reg.get("telegram-1") is None


# --- the conversation's pad and its helpers' go with a reset -----------------------------------

CHAT = "telegram-finance-42"
HELPER = "helper-w1"


@pytest.fixture
def pads(monkeypatch, tmp_path):
    import plugin_bindings
    import scratchpad
    store = scratchpad.PadStore()
    monkeypatch.setattr(scratchpad, "PADS", store)
    monkeypatch.setattr(plugin_bindings, "BINDINGS",
                        plugin_bindings.BindingStore(str(tmp_path / "bindings.json")))
    return store


async def _registered(tmp_path, key=CHAT):
    reg = SessionRegistry(str(tmp_path / "sessions.json"))
    await reg.register(key, "specialist:finance", "sid-1", binding_digest=STUB_BINDING_DIGEST,
                       speaker_provenance=STUB_SPEAKER_PROV, user_provenance=STUB_USER_PROV)
    return reg


@pytest.mark.parametrize("entry", [True, False], ids=["a session", "no session entry"])
async def test_a_reset_clears_the_pad_and_its_helpers_whoever_attached_them(
        tmp_path, pads, entry):
    """No agent has to remember the key: after a reload the agent that attached the pad is
    gone and its replacement has built nothing yet. Another conversation's pads stay."""
    import scratchpad
    from session_registry import reset_channel

    reg = (await _registered(tmp_path)) if entry else SessionRegistry(
        str(tmp_path / "sessions.json"))
    other = CHAT + "0"
    for base in (CHAT, other):
        pads.register("c-" + base, base, helpers=True)
        pads.put(scratchpad.helper_key(base, HELPER), ["a helper's"])
    pads.put(other, ["the main's"])                 # under CHAT only a helper ever wrote

    await reset_channel(CHAT, reg)

    assert sorted(pads.keys()) == sorted([other, scratchpad.helper_key(other, HELPER)])
    assert pads._clients == {"c-" + other: other}


@pytest.mark.parametrize("passes", [1, 2])
async def test_a_helper_write_during_a_reset_leaves_no_pad(tmp_path, pads, monkeypatch, passes):
    """A helper still running while the reset waits for the old client to close writes once
    more, and a write opens a pad that is gone: the pads are let go once, after the close."""
    from claude_agent_sdk import ClaudeAgentOptions

    import hooks as hooks_mod
    import scratchpad
    import specialist_session
    from session_registry import reset_channel
    from test_main_session_options import _reading_finance_main, _Wake
    from test_scratchpad import _rpc

    reg = (await _registered(tmp_path)) if passes == 1 else SessionRegistry(
        str(tmp_path / "sessions.json"))
    table = scratchpad.PadCallers()
    options = scratchpad.attach(ClaudeAgentOptions(), CHAT, callers=table)
    (hook,) = hooks_mod.tree_matcher(lambda: {}, _Wake(), pad_callers=table).hooks
    pads.put(CHAT, ["the main's"])
    closes: list = []
    # what each write replied and left in the two pads, asserted once the reset has returned:
    # an assertion inside the listener would be swallowed by notify_reset
    after: list = []

    async def _closing(channel_key):
        """Stands where the pool closes the old client and joins what it runs."""
        tid = f"toolu_{len(closes)}"
        closes.append(channel_key)
        with _reading_finance_main():
            await hook({"hook_event_name": "PreToolUse", "tool_name": scratchpad.GRANT,
                        "tool_input": {}, "tool_use_id": tid, "agent_id": HELPER}, tid, {})
        reply = await _rpc(options, "tools/call", {
            "name": "scratchpad", "arguments": {"op": "write", "text": "one more line"},
            "_meta": {"claudecode/toolUseId": tid}})
        helper_lines = pads.lines(scratchpad.helper_key(CHAT, HELPER))
        main_lines = pads.lines(CHAT)
        after.append((bool(reply["result"].get("isError")),
                      None if helper_lines is None else list(helper_lines),
                      None if main_lines is None else list(main_lines)))
        if passes == 2 and len(closes) == 1:
            # a turn that began before the reset publishes its session meanwhile
            await reg.register(CHAT, "specialist:finance", "sid-late",
                               binding_digest=STUB_BINDING_DIGEST,
                               speaker_provenance=STUB_SPEAKER_PROV,
                               user_provenance=STUB_USER_PROV)
    reg.add_reset_listener(_closing)
    released: list = []
    real = specialist_session.release_pad

    def _release(session_id):
        released.append((session_id, len(closes)))
        real(session_id)
    monkeypatch.setattr(specialist_session, "release_pad", _release)

    await reset_channel(CHAT, reg)

    assert closes == [CHAT] * passes
    # each write went to the helper's own pad, never the main's
    assert after == [(False, ["one more line"], ["the main's"])] * passes
    assert pads.keys() == []
    assert released == [(CHAT, passes)]              # once, after the last close
    assert reg.get(CHAT) is None
