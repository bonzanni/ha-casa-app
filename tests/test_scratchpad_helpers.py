"""One pad per helper, in a main's client.

A main's helpers call the pad tool of the main's own client. Casa's tree hook sees who makes
each call and the id the call carries, and writes the two into a table that belongs to that
one client; the pad's handler reads the id of the request it is serving from the request's
metadata, takes the entry out, and works on the main's pad or on that helper's. A call whose
caller cannot be established that way is refused and changes nothing.

The hook is the real ``hooks.tree_matcher``, called with inputs in the shape the pinned CLI
sends; the handler is reached through the SDK's real tool server and bridge, as in
``tests/test_scratchpad.py``, with the metadata the CLI puts on a tool call. Every id is made
up.
"""
from __future__ import annotations

import asyncio

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk._internal.sdk_mcp_bridge import SdkMcpBridge

import hooks as hooks_mod
import role_tree
import scratchpad
from scratchpad import GRANT, SERVER, attach, helper_key
from test_main_session_options import _reading_finance_main, _reason, _Wake
from test_scratchpad import _body, _rpc, pads  # noqa: F401 — fixture

W1 = "a3f09c2d18e47b560"
W2 = "a7b21e0c9d4f38a16"
META = "claudecode/toolUseId"
UNCHECKED = "This call could not be checked, so it was not made. Try it again."
ASK = "mcp__casa-framework__ask_user"
_ABSENT = object()


class Clock:
    def __init__(self) -> None:
        self.t = 5_000.0

    def __call__(self) -> float:
        return self.t


# --- a main's client: the pad, the table and the hook built around one object ------------------


def _main_client(key: str = "S1", *, callers=None):
    """(options, table, hook) of a client built as a specialist's main is: the pad attached
    with the table the tree hook is given."""
    callers = scratchpad.PadCallers() if callers is None else callers
    options = attach(ClaudeAgentOptions(), key, callers=callers)
    matcher = hooks_mod.tree_matcher(lambda: {}, _Wake(), pad_callers=callers)
    (hook,) = matcher.hooks
    return options, callers, hook


def _input(tool: str, tid: str, by: str | None = None, tool_input=None) -> dict:
    """A PreToolUse input: the session's own call, or (*by*) one of its helpers'."""
    data = {"session_id": "5d1c8a0e-3b7f-4c26-9e41-7a2f0c9d6b13",
            "prompt_id": "c2a4e6f8-1b3d-4f5a-8c7e-9d0b1a2c3e4f",
            "permission_mode": "acceptEdits", "hook_event_name": "PreToolUse",
            "tool_name": tool, "tool_input": {"op": "read"} if tool_input is None else tool_input,
            "tool_use_id": tid}
    if by is not None:
        data.update(agent_id=by, agent_type="finance-worker")
    return data


async def _hooked(hook, tid: str, by: str | None = None, *, tool: str = GRANT,
                  tool_input=None) -> dict:
    """The hook's answer to one call, in the task that reads finance's main."""
    with _reading_finance_main():
        return await hook(_input(tool, tid, by, tool_input), tid, {})


def _params(args: dict, tid=_ABSENT, meta=_ABSENT) -> dict:
    params: dict = {"name": "scratchpad", "arguments": args}
    if meta is not _ABSENT:
        params["_meta"] = meta
    elif tid is not _ABSENT:
        params["_meta"] = {META: tid}
    return params


async def _served(options, tid=_ABSENT, *, meta=_ABSENT, **args) -> tuple[str, bool]:
    """One tool call as the CLI delivers it, the call's id in its metadata: (text, error)."""
    reply = await _rpc(options, "tools/call", _params(args, tid, meta))
    result = reply["result"]
    return result["content"][0]["text"], result.get("isError", False)


async def _call_as(options, hook, tid: str, by: str | None = None, **args) -> tuple[str, bool]:
    """A whole call: the hook sees it, then the handler serves it."""
    assert await _hooked(hook, tid, by, tool_input=args) == {}
    return await _served(options, tid, **args)


# --- the table ---------------------------------------------------------------------------------


def test_the_key_of_a_helpers_pad_is_its_mains_key_and_its_id():
    assert helper_key("S1", W1) == "S1\x1f" + W1
    assert helper_key("S1", W1) != helper_key("S1", W2) != helper_key("S10", W1)
    # no key of one conversation starts another's family
    assert not helper_key("S10", W1).startswith("S1\x1f")


def test_a_recorded_call_is_taken_out_once():
    table = scratchpad.PadCallers()
    table.record("toolu_01", "")
    table.record("toolu_02", W1)
    assert table.pop("toolu_02") == W1
    assert table.pop("toolu_01") == ""
    assert table.pop("toolu_01") is None and table.pop("toolu_02") is None
    assert table.pop("toolu_never") is None
    for no_id in (None, "", 7, ["toolu_01"]):
        table.record(no_id, W1)
        assert table.pop(no_id) is None


def test_an_id_seen_twice_is_dead_for_the_life_of_its_table():
    clock = Clock()
    table = scratchpad.PadCallers(now=clock)
    table.record("fresh", W1)
    assert table.pop("fresh") == W1                 # the table works at all
    # still outstanding: neither call is served
    table.record("twice", W1)
    table.record("twice", W2)
    assert table.pop("twice") is None
    # already taken out: a later record gives the old delivery no new owner
    table.record("served", W1)
    assert table.pop("served") == W1
    table.record("served", W2)
    assert table.pop("served") is None
    # aged out: the same
    table.record("old", W1)
    clock.t += scratchpad.CALLER_AGE_S
    table.record("other", "")
    table.record("old", W2)
    assert table.pop("old") is None
    # and it stays dead
    for tid in ("twice", "served", "old"):
        table.record(tid, "")
        assert table.pop(tid) is None
    # another client's table knows none of it
    other = scratchpad.PadCallers(now=clock)
    other.record("twice", W2)
    assert other.pop("twice") == W2


def test_a_call_that_never_ran_is_dropped_at_a_later_record():
    clock = Clock()
    table = scratchpad.PadCallers(now=clock)
    table.record("kept", W1)
    clock.t += scratchpad.CALLER_AGE_S - 1
    table.record("young", W2)
    assert table.pop("kept") == W1                  # within the age: still there
    table.record("never-ran", W1)
    clock.t += scratchpad.CALLER_AGE_S
    table.record("later", "")
    assert table.pop("never-ran") is None
    assert table.pop("later") == ""
    assert table._open == {}                        # "young" went at that record too


# --- the hook ----------------------------------------------------------------------------------


async def test_the_tree_hook_records_who_calls_the_pad_and_rewrites_nothing(pads):  # noqa: F811
    _options, table, hook = _main_client()
    # the main's own call, a helper's, and a helper's whose input is not even an object: let
    # through with nothing added to the answer (no rewritten input, no decision)
    assert await _hooked(hook, "toolu_main") == {}
    assert await _hooked(hook, "toolu_w1", W1) == {}
    assert await _hooked(hook, "toolu_w2", W2, tool_input="not an object") == {}
    assert table.pop("toolu_w1") == W1
    assert table.pop("toolu_main") == ""
    assert table.pop("toolu_w2") == W2
    # what the model writes in the call's input names nobody: the caller is the hook's own
    assert await _hooked(hook, "toolu_x", W1,
                         tool_input={"op": "read", "casa_caller": W2, "agent_id": W2}) == {}
    assert table.pop("toolu_x") == W1
    # a call the hook refuses, a call to another tool, and a call in a task that reads no
    # main are not recorded
    assert _reason(await _hooked(hook, "toolu_ask", W1, tool=ASK)) == (
        role_tree.worker_call_refusal(ASK))
    assert await _hooked(hook, "toolu_read", W1, tool="Read") == {}
    assert await hook(_input(GRANT, "toolu_out", W1), "toolu_out", {}) == {}
    for tid in ("toolu_ask", "toolu_read", "toolu_out"):
        assert table.pop(tid) is None
    assert table._open == {}


async def test_a_helpers_pad_call_is_not_refused_and_every_other_refusal_stands(pads):  # noqa: F811
    _options, _table, hook = _main_client()
    assert _reason(await _hooked(hook, "t1", W1)) is None
    assert role_tree.worker_call_refusal(GRANT) is None
    refused = ("This tool of Casa's is available only to the main conversation. Say what you "
               "need in your result and end.")
    for tool in (ASK, "mcp__casa-framework__send_message", "mcp__casa-framework__correct_memory",
                 "mcp__casa-pad__other", "mcp__casa-framework__set_reminder"):
        assert _reason(await _hooked(hook, "t-" + tool, W1, tool=tool)) == refused


# --- whose pad ---------------------------------------------------------------------------------


async def test_a_main_and_each_of_its_helpers_reach_their_own_pad(pads):  # noqa: F811
    options, _table, hook = _main_client("S1")
    assert (await _call_as(options, hook, "t1", op="write", text="the main's"))[1] is False
    assert (await _call_as(options, hook, "t2", W1, op="write", text="one's"))[1] is False
    assert (await _call_as(options, hook, "t3", W2, op="write", text="two's"))[1] is False
    assert pads.lines("S1") == ["the main's"]
    assert pads.lines(helper_key("S1", W1)) == ["one's"]
    assert pads.lines(helper_key("S1", W2)) == ["two's"]
    assert sorted(pads.keys()) == sorted(["S1", helper_key("S1", W1), helper_key("S1", W2)])
    # each reads its own notes and nobody else's
    assert _body((await _call_as(options, hook, "t4", W1, op="read"))[0]) == "one's"
    assert _body((await _call_as(options, hook, "t5", W2, op="read"))[0]) == "two's"
    assert _body((await _call_as(options, hook, "t6", op="read"))[0]) == "the main's"
    found, _ = await _call_as(options, hook, "t7", W1, op="search", find="'s")
    assert "one's" in found and "two's" not in found and "the main's" not in found
    # a helper continued by its id is the same helper: the same pad
    assert (await _call_as(options, hook, "t8", W1, op="append", text="more"))[1] is False
    assert pads.lines(helper_key("S1", W1)) == ["one's", "more"]


async def test_no_argument_selects_a_pad_in_a_mains_client_either(pads):  # noqa: F811
    options, table, hook = _main_client("S1")
    await _call_as(options, hook, "t0", W2, op="write", text="theirs")
    (tool,) = (await _rpc(options, "tools/list", {}))["result"]["tools"]
    schema = tool["inputSchema"]
    assert schema == scratchpad.SCHEMA and schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"op", "text", "section", "find", "line", "limit",
                                         "chars", "char_offset", "skip"}
    for n, wrong in enumerate(("casa_caller", "agent_id", "helper", "key", "pad", "caller")):
        tid = f"t-{n}"
        assert await _hooked(hook, tid, W1, tool_input={"op": "read", wrong: W2}) == {}
        reply, error = await _served(options, tid, op="read", **{wrong: W2})
        assert error is True and "theirs" not in reply
    # naming the other helper's key where the tool takes text or a section reads nothing of it
    for n, field in enumerate(("section", "text")):
        reply, _ = await _call_as(options, hook, f"s-{n}", W1, op="search", find="heir",
                                  **{field: helper_key("S1", W2)})
        assert "theirs" not in reply
    assert pads.lines(helper_key("S1", W2)) == ["theirs"]
    assert pads.lines(helper_key("S1", W1)) is None


@pytest.mark.parametrize("case", [
    "no record", "no metadata", "metadata without the id", "an id that is not a string",
    "an empty id", "delivered twice", "recorded twice", "another call's id"])
async def test_a_call_whose_caller_casa_cannot_establish_is_refused_and_changes_nothing(
        pads, case):  # noqa: F811
    options, table, hook = _main_client("S1")
    await _call_as(options, hook, "t0", op="write", text="kept")
    await _call_as(options, hook, "t1", W1, op="write", text="kept too")
    before = {key: list(pads.lines(key)) for key in pads.keys()}
    write = {"op": "write", "text": "must not land"}

    if case == "no record":
        got = await _served(options, "toolu_unseen", **write)
    elif case == "no metadata":
        await _hooked(hook, "t2", W1)
        got = await _served(options, **write)
    elif case == "metadata without the id":
        await _hooked(hook, "t2", W1)
        got = await _served(options, meta={"progressToken": "t2"}, **write)
    elif case == "an id that is not a string":
        await _hooked(hook, "7", W1)
        got = await _served(options, meta={META: 7}, **write)
    elif case == "an empty id":
        await _hooked(hook, "", W1)
        got = await _served(options, "", **write)
    elif case == "delivered twice":
        await _hooked(hook, "t2", W1)
        assert (await _served(options, "t2", op="read"))[1] is False
        got = await _served(options, "t2", **write)
    elif case == "recorded twice":
        await _hooked(hook, "t2", W1)
        await _hooked(hook, "t2", W2)
        got = await _served(options, "t2", **write)
    else:
        # an id the table took out for the main's call is no way into anything again
        await _hooked(hook, "t2")
        assert (await _served(options, "t2", op="read"))[1] is False
        await _hooked(hook, "t3", W2)
        got = await _served(options, "t2", **write)

    assert got == (UNCHECKED, True)
    assert {key: pads.lines(key) for key in pads.keys()} == before
    assert set(before) == {"S1", helper_key("S1", W1)}


async def test_two_calls_in_flight_in_reverse_order_each_reach_their_own_pad(pads):  # noqa: F811
    options, _table, hook = _main_client("S1")
    await _hooked(hook, "first", None)              # the main's call is announced first
    await _hooked(hook, "second", W1)               # then the helper's
    bridge = SdkMcpBridge(SERVER, options.mcp_servers[SERVER]["instance"])
    try:
        await bridge.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"}}})
        await bridge.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})

        def _request(n: int, tid: str, text: str) -> dict:
            return {"jsonrpc": "2.0", "id": n, "method": "tools/call",
                    "params": _params({"op": "write", "text": text}, tid)}
        # served the other way round, both on the wire at once
        late, early = await asyncio.gather(
            bridge.handle(_request(1, "second", "the helper's")),
            bridge.handle(_request(2, "first", "the main's")))
    finally:
        await bridge.aclose()
    assert not late["result"].get("isError") and not early["result"].get("isError")
    assert pads.lines("S1") == ["the main's"]
    assert pads.lines(helper_key("S1", W1)) == ["the helper's"]


async def test_two_mains_helpers_do_not_meet(pads):  # noqa: F811
    """Two conversations whose helpers happen to carry one id, and whose calls one id."""
    a, _ta, hook_a = _main_client("S1")
    b, _tb, hook_b = _main_client("S10")
    await _call_as(a, hook_a, "t1", W1, op="write", text="of S1")
    await _call_as(b, hook_b, "t1", W1, op="write", text="of S10")
    assert pads.lines(helper_key("S1", W1)) == ["of S1"]
    assert pads.lines(helper_key("S10", W1)) == ["of S10"]
    # a record made in one client's table says nothing in the other's
    assert await _hooked(hook_a, "t2", W1) == {}
    assert await _served(b, "t2", op="read") == (UNCHECKED, True)


# --- a client that is not a main's -------------------------------------------------------------


async def test_a_client_built_without_a_table_works_as_it_always_did(pads):  # noqa: F811
    """A delegated run's client: no table, no lookup, no refusal, the key it was built with."""
    options = attach(ClaudeAgentOptions(), "S1")
    assert await _served(options, op="write", text="note") == await _served(
        attach(ClaudeAgentOptions(), "S2"), "toolu_any", op="write", text="note")
    assert (await _served(options, meta={META: 7}, op="append", text="more"))[1] is False
    assert (await _served(options, "toolu_any", op="append", text="again"))[1] is False
    assert (await _served(options, "toolu_any", op="read"))[1] is False       # the same id twice
    assert pads.lines("S1") == ["note", "more", "again"] and pads.lines("S2") == ["note"]
    assert sorted(pads.keys()) == ["S1", "S2"]
