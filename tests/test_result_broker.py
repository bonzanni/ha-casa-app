"""#792: the result broker — the store, the three hooks, the two routes, the
builders that carry them, and the plugin lifecycle that purges references.

Every guard here has a mutation that flips exactly one assertion. Counts and
values, never names. Async tests are marked individually (no module-level
asyncio mark — CC's hygiene guard)."""
from __future__ import annotations

import asyncio
import json
import re
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import make_mocked_request

import agent as agent_mod
import tools as tools_mod
import result_broker as rb
from authz_grants import GrantIdentity
from plugin_grants import PluginContract, ResultContractMap, ToolContract
from _fixture_a import install_casa_bot
from operator_delivery_support import _Clock

ARTIFACT = "1" * 64
OTHER_ARTIFACT = "2" * 64
SENTINEL = "LIVE-CAPABILITY-VALUE-3f9a"
PLUGIN = "probe"
FETCH = "mcp__plugin_probe_api__fetch"
DONE = "mcp__plugin_probe_api__done"
SWAP = "mcp__plugin_probe_api__swap"      # consumes AND provides
LIST = "mcp__plugin_probe_api__list"
SETUP = "mcp__plugin_probe_api__setup_probe"
LEGACY = "mcp__plugin_legacy_srv__anything"
UNKNOWN = "mcp__plugin_nobody_x__y"


@pytest.fixture(autouse=True)
def _casa_bot(monkeypatch):
    """Bot 111 serves the turns' route: a capability call's identity names it."""
    install_casa_bot(monkeypatch)


def _identity(**over) -> GrantIdentity:
    base = dict(operator_id=100, bot_id=111, chat_id=42, enforcement_role="finance",
                artifact_id=ARTIFACT, engagement_id="")
    base.update(over)
    return GrantIdentity(**base)


def _map() -> ResultContractMap:
    tools = {
        FETCH: ToolContract(ARTIFACT, PLUGIN, "capability", ("link",), {}),
        DONE: ToolContract(ARTIFACT, PLUGIN, "safe", (), {"l": "link"}),
        SWAP: ToolContract(ARTIFACT, PLUGIN, "capability", ("token",), {"l": "link"}),
        LIST: ToolContract(ARTIFACT, PLUGIN, "safe", (), {}),
    }
    plugins = {
        PLUGIN: PluginContract(ARTIFACT, True, frozenset({SETUP})),
        "legacy": PluginContract(OTHER_ARTIFACT, False, frozenset()),
    }
    return ResultContractMap(tools=tools, plugins=plugins)


def _store():
    clock = _Clock()
    return rb.ReferenceStore(now=clock), clock


def _open(store, *, client="c1", call="call-1", identity=None, provides=("link",),
          artifact=ARTIFACT, tool=FETCH):
    store.open_call(client_id=client, artifact_id=artifact, tool_name=tool,
                    tool_use_id=call, identity=identity or _identity(),
                    provides=provides)


# ---------------------------------------------------------------------------
# the store
# ---------------------------------------------------------------------------

def test_reference_shape_and_redaction():
    ref = rb.new_reference()
    assert re.fullmatch(r"casa-cap-[0-9a-f]{32}", ref)
    assert rb.is_reference(ref) and not rb.is_reference(ref + "x")
    from log_redact import redact
    assert redact(f"ref {ref} sent") == f"ref {ref} sent"


def test_ttl_is_the_challenge_plus_grant_window():
    from authz_grants import DEFAULT_GRANT_TTL_S, _CHALLENGE_TTL_S
    assert rb.reference_ttl_s() == _CHALLENGE_TTL_S + DEFAULT_GRANT_TTL_S


def test_deposit_binds_to_the_unique_in_flight_call():
    store, _ = _store()
    assert store.deposit(client_id="c1", slot="link", value=SENTINEL) == (None, "no_call_in_flight")
    _open(store)
    ref, err = store.deposit(client_id="c1", slot="link", value=SENTINEL)
    assert err is None and rb.is_reference(ref)
    assert store.deposit(client_id="c1", slot="link", value="again") == (None, "slot_already_deposited")
    assert store.deposit(client_id="c1", slot="other", value="x") == (None, "no_call_in_flight")
    assert store.deposit(client_id="c2", slot="link", value="x") == (None, "no_call_in_flight")
    assert store.reference_count() == 1
    assert SENTINEL not in repr(store._refs[ref])


def test_ambiguous_deposit_is_refused():
    store, _ = _store()
    _open(store, call="a")
    _open(store, call="b")
    assert store.deposit(client_id="c1", slot="link", value=SENTINEL) == (None, "ambiguous_call")
    assert store.reference_count() == 0


def test_two_open_calls_that_provide_one_slot_each_take_their_own_deposit():
    store, _ = _store()
    _open(store, call="a")
    _open(store, call="b")
    ref_b, err = store.deposit(client_id="c1", slot="link", value="for b", tool_use_id="b")
    assert err is None
    ref_a, err = store.deposit(client_id="c1", slot="link", value="for a", tool_use_id="a")
    assert err is None and ref_a != ref_b
    assert (store._refs[ref_a].value, store._refs[ref_b].value) == ("for a", "for b")
    assert store.deposit(client_id="c1", slot="link", value="again", tool_use_id="b") == (
        None, "slot_already_deposited")
    assert store.close_call("c1", "a").deposits == {"link": ref_a}
    assert store.close_call("c1", "b").deposits == {"link": ref_b}


def test_a_deposit_names_a_call_that_does_not_provide_the_slot():
    store, _ = _store()
    _open(store, call="a")
    _open(store, call="b", provides=("code",))
    for client, call in (("c1", "b"), ("c1", "nope"), ("c2", "a")):
        assert store.deposit(client_id=client, slot="link", value=SENTINEL,
                             tool_use_id=call) == (None, "no_call_in_flight")
    assert store.reference_count() == 0


def test_deposit_needs_an_identity_on_the_call():
    store, _ = _store()
    store.open_call(client_id="c1", artifact_id=ARTIFACT, tool_name=FETCH,
                    tool_use_id="x", identity=None, provides=("link",))
    assert store.deposit(client_id="c1", slot="link", value=SENTINEL) == (None, "no_identity")


def test_validate_result_requires_every_slot_with_its_own_reference():
    store, _ = _store()
    _open(store, provides=("link", "code"))
    r1, _ = store.deposit(client_id="c1", slot="link", value="v1")
    r2, _ = store.deposit(client_id="c1", slot="code", value="v2")
    call = store.close_call("c1", "call-1")
    assert store.validate_result(call, {"link": r1, "code": r2, "extra": 1}) is True
    assert store.validate_result(call, {"link": r1}) is False
    assert store.validate_result(call, {"link": r2, "code": r1}) is False
    assert store.validate_result(call, {"link": r1, "code": rb.new_reference()}) is False
    assert store.validate_result(call, ["not", "a", "dict"]) is False


# --- #1015: a delivered slot's deposit -----------------------------------------

LINK = "mcp__plugin_probe_api__link"
URL = "https://Bank.Example.com/approve?session=abc123"


def _open_delivering(store, *, call="link-1", identity=None):
    store.open_call(client_id="c1", artifact_id=ARTIFACT, tool_name=LINK,
                    tool_use_id=call, identity=identity or _identity(),
                    provides=("approval_link",),
                    delivers={"approval_link": "operator_link"})


def _dep(store, value=URL, **kw):
    return store.deposit(client_id="c1", slot="approval_link", value=value, **kw)


@pytest.mark.parametrize("value", [
    "http://bank.example.com/approve",          # not https
    "https:///approve",                         # hostless
    "https://bank.example.com/a b",             # whitespace
    "https://bank.example.com/a\tb",            # control character
    "https://bank.example.com/" + "x" * 2048,   # above MAX_LINK_BYTES, below MAX_VALUE_BYTES
    "ftp://bank.example.com/x",
    "bank.example.com/approve",
], ids=["http", "hostless", "space", "tab", "long", "ftp", "schemeless"])
def test_deposit_for_a_delivered_slot_refuses_a_bad_link(value):
    store, _ = _store()
    _open_delivering(store)
    assert len(value.encode()) < rb.MAX_VALUE_BYTES
    assert _dep(store, value) == (None, "bad_link")
    assert store._refs == {}


def test_deposit_for_a_delivered_slot_validates_caption_and_label():
    store, _ = _store()
    _open_delivering(store)
    assert _dep(store, caption="x" * 201) == (None, "bad_caption")
    assert _dep(store, caption="see https://evil.example/") == (None, "bad_caption")
    assert _dep(store, caption="see www.evil.example") == (None, "bad_caption")
    assert _dep(store, caption="two\nlines") == (None, "bad_caption")
    assert _dep(store, label="x" * 41) == (None, "bad_label")
    assert _dep(store, label="evil.example") == (None, "bad_label")
    assert _dep(store, label="see WWW.evil") == (None, "bad_label")
    assert _dep(store, label="a://b") == (None, "bad_label")
    assert store._refs == {}
    ref, err = _dep(store, caption="Rabobank, NL — one-time link, 30 minutes",
                    label="Approve at Rabobank v1")
    assert err is None
    r = store._refs[ref]
    assert (r.caption, r.label) == ("Rabobank, NL — one-time link, 30 minutes",
                                    "Approve at Rabobank v1")
    assert URL not in repr(r)


def test_deposit_for_an_undelivered_slot_ignores_caption_and_label():
    store, _ = _store()
    _open(store)      # provides ("link",), delivers nothing
    ref, err = store.deposit(client_id="c1", slot="link", value="not a url at all",
                             caption="x" * 500, label="evil.example")
    assert err is None
    assert (store._refs[ref].caption, store._refs[ref].label) == ("", "")


def test_take_for_delivery_is_once_and_refuses_used_expired_and_armed():
    store, clock = _store()
    _open_delivering(store)
    ref, _ = _dep(store, caption="c", label="Open it")
    store.close_call("c1", "link-1")
    taken = store.take_for_delivery(ref)
    assert taken == (URL, "c", "Open it", _identity(), "", None, "", "")   # S5: + the proposal object; S7a: + filename; #1312: + key
    assert store._refs[ref].used is True and store._refs[ref].value == ""
    assert store.take_for_delivery(ref) is None                    # once
    assert store.arm(reference=ref, identity=_identity(), slot="approval_link",
                     client_id="c1", tool_use_id="d") is None       # unredeemable
    assert store.reference_count() == 0                            # swept as used
    # expired
    _open_delivering(store, call="link-2")
    ref2, _ = _dep(store)
    clock.t += rb.reference_ttl_s() + 1
    assert store.take_for_delivery(ref2) is None
    # armed (unreachable through a valid manifest; the store refuses anyway)
    _open_delivering(store, call="link-3")
    ref3, _ = _dep(store)
    store.close_call("c1", "link-3")
    _open(store, client="c1", call="d", provides=(), tool=DONE)
    assert store.arm(reference=ref3, identity=_identity(), slot="approval_link",
                     client_id="c1", tool_use_id="d")
    assert store.take_for_delivery(ref3) is None
    assert store.take_for_delivery("casa-cap-" + "0" * 32) is None


def _minted(store, clock=None, **id_over):
    _open(store, identity=_identity(**id_over))
    ref, _ = store.deposit(client_id="c1", slot="link", value=SENTINEL)
    store.close_call("c1", "call-1")
    return ref


def test_arm_requires_same_identity_and_slot():
    store, _ = _store()
    ref = _minted(store)
    assert store.arm(reference=ref, identity=_identity(operator_id=7), slot="link",
                     client_id="c9", tool_use_id="d") is None
    assert store.arm(reference=ref, identity=_identity(chat_id=9), slot="link",
                     client_id="c9", tool_use_id="d") is None
    assert store.arm(reference=ref, identity=_identity(enforcement_role="other"), slot="link",
                     client_id="c9", tool_use_id="d") is None
    assert store.arm(reference=ref, identity=_identity(artifact_id=OTHER_ARTIFACT), slot="link",
                     client_id="c9", tool_use_id="d") is None
    assert store.arm(reference=ref, identity=_identity(engagement_id="eng"), slot="link",
                     client_id="c9", tool_use_id="d") is None
    assert store.arm(reference=ref, identity=_identity(), slot="code",
                     client_id="c9", tool_use_id="d") is None
    assert store.arm(reference="casa-cap-" + "f" * 32, identity=_identity(), slot="link",
                     client_id="c9", tool_use_id="d") is None
    ticket = store.arm(reference=ref, identity=_identity(), slot="link",
                       client_id="c9", tool_use_id="d")
    assert re.fullmatch(r"[0-9a-f]{32}", ticket)


def test_redeem_once_with_the_arming_call_in_flight():
    store, _ = _store()
    ref = _minted(store)
    # the consumer call must be in flight in the arming client
    _open(store, client="c9", call="d", provides=(), tool=DONE)
    ticket = store.arm(reference=ref, identity=_identity(), slot="link",
                       client_id="c9", tool_use_id="d")
    assert store.redeem(client_id="c9", reference=ref, ticket="0" * 32) == (None, "bad_ticket")
    assert store.redeem(client_id="c1", reference=ref, ticket=ticket) == (None, "wrong_client")
    assert store.redeem(client_id="c9", reference=ref, ticket=ticket) == (SENTINEL, None)
    assert store.redeem(client_id="c9", reference=ref, ticket=ticket) == (None, "unknown_or_used")
    assert store.reference_count() == 0


def test_redeem_refused_when_not_armed_or_call_closed():
    store, _ = _store()
    ref = _minted(store)
    assert store.redeem(client_id="c9", reference=ref, ticket="0" * 32) == (None, "not_armed")
    ticket = store.arm(reference=ref, identity=_identity(), slot="link",
                       client_id="c9", tool_use_id="d")   # no in-flight consumer call
    assert store.redeem(client_id="c9", reference=ref, ticket=ticket) == (None, "call_not_in_flight")
    assert SENTINEL not in json.dumps(store.redeem(client_id="c9", reference=ref, ticket=ticket))


def test_rearming_replaces_the_ticket():
    store, _ = _store()
    ref = _minted(store)
    _open(store, client="c9", call="d1", provides=(), tool=DONE)
    _open(store, client="c9", call="d2", provides=(), tool=DONE)
    t1 = store.arm(reference=ref, identity=_identity(), slot="link", client_id="c9", tool_use_id="d1")
    t2 = store.arm(reference=ref, identity=_identity(), slot="link", client_id="c9", tool_use_id="d2")
    assert t1 != t2
    assert store.redeem(client_id="c9", reference=ref, ticket=t1) == (None, "bad_ticket")
    assert store.redeem(client_id="c9", reference=ref, ticket=t2) == (SENTINEL, None)


def test_reference_expires_after_ttl_and_calls_after_cap():
    store, clock = _store()
    ref = _minted(store)
    clock.t += rb.reference_ttl_s() + 1
    assert store.reference_count() == 0
    assert store.arm(reference=ref, identity=_identity(), slot="link",
                     client_id="c9", tool_use_id="d") is None
    _open(store, call="late")
    clock.t += rb.INFLIGHT_CAP_S + 1
    assert store.inflight_count() == 0


def test_an_in_flight_call_that_is_not_capped_outlives_the_cap():
    store, clock = _store()
    store.open_call(client_id="c1", artifact_id=ARTIFACT, tool_name=FETCH, tool_use_id="kept",
                    identity=_identity(), provides=("link",), capped=False)
    _open(store, call="swept")
    kept, _ = store.deposit(client_id="c1", slot="link", value="v1", tool_use_id="kept")
    swept, _ = store.deposit(client_id="c1", slot="link", value="v2", tool_use_id="swept")
    clock.t += rb.INFLIGHT_CAP_S + 1
    assert store.inflight_count() == 1
    assert sorted(store._inflight) == [("c1", "kept")]
    assert kept in store._refs and swept not in store._refs


def _three_calls(store):
    """Client c1's calls by worker a1, by worker a2 and by the session itself,
    each with a deposit, and one call of client c2's worker a1."""
    refs = {}
    for call, agent in (("t1", "a1"), ("t2", "a2"), ("t3", None)):
        store.open_call(client_id="c1", artifact_id=ARTIFACT, tool_name=FETCH,
                        tool_use_id=call, identity=_identity(), provides=("link",),
                        agent_id=agent)
        refs[call], _ = store.deposit(client_id="c1", slot="link", value=call,
                                      tool_use_id=call)
    store.open_call(client_id="c2", artifact_id=ARTIFACT, tool_name=FETCH, tool_use_id="t4",
                    identity=_identity(), provides=("link",), agent_id="a1")
    return refs


def test_close_agent_closes_only_that_workers_calls():
    store, _ = _store()
    refs = _three_calls(store)
    assert store.close_agent("c1", "a1") == 1
    assert sorted(store._inflight) == [("c1", "t2"), ("c1", "t3"), ("c2", "t4")]
    # a closed call's deposit goes with it; the others keep theirs
    assert sorted(store._refs) == sorted([refs["t2"], refs["t3"]])
    # no worker id: the calls the session made itself
    assert store.close_agent("c1", None) == 1
    assert sorted(store._inflight) == [("c1", "t2"), ("c2", "t4")]
    assert list(store._refs) == [refs["t2"]]


def test_close_client_closes_every_call_of_that_client():
    store, _ = _store()
    _three_calls(store)
    assert store.close_client("c1") == 3
    assert sorted(store._inflight) == [("c2", "t4")]
    assert store._refs == {}
    assert store.close_client("c1") == 0


def test_two_racing_redemptions_release_exactly_one_value():
    store, _ = _store()
    ref = _minted(store)
    _open(store, client="c9", call="d", provides=(), tool=DONE)
    ticket = store.arm(reference=ref, identity=_identity(), slot="link",
                       client_id="c9", tool_use_id="d")
    results = []
    barrier = threading.Barrier(2)

    def go():
        barrier.wait()
        results.append(store.redeem(client_id="c9", reference=ref, ticket=ticket))

    ts = [threading.Thread(target=go) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sum(1 for v, e in results if v == SENTINEL) == 1
    assert sum(1 for v, e in results if e) == 1


def test_purge_by_artifact_and_by_role_and_fresh_store_is_empty():
    store, _ = _store()
    _minted(store)
    _open(store, call="pending")
    assert store.reference_count() == 1 and store.inflight_count() == 1
    assert store.purge_artifact(OTHER_ARTIFACT) == 0
    assert store.purge_artifact(ARTIFACT) == 1
    assert store.reference_count() == 0 and store.inflight_count() == 0
    _minted(store)
    assert store.purge_role("other") == 0
    assert store.purge_role("finance") == 1
    assert rb.ReferenceStore().reference_count() == 0


# ---------------------------------------------------------------------------
# the hooks — driven directly, like the red case
# ---------------------------------------------------------------------------

class _Origin:
    """A dm/direct finance origin (role == execution_role), or none."""

    def __init__(self, origin, engagement=None):
        self._origin, self._eng = origin, engagement

    def __enter__(self):
        self._o = agent_mod.origin_var.set(self._origin)
        self._e = tools_mod.engagement_var.set(self._eng)

    def __exit__(self, *exc):
        agent_mod.origin_var.reset(self._o)
        tools_mod.engagement_var.reset(self._e)


DM = {"role": "finance", "channel": "telegram", "chat_id": "42", "user_id": 100,
      "cid": "abc", "message_type": "channel_in", "source": "telegram",
      "execution_role": "finance", "_tg_bot": 111}


def _pre(tool, tool_input=None):
    return {"hook_event_name": "PreToolUse", "tool_name": tool,
            "tool_input": dict(tool_input or {})}


def _post(tool, response, tool_input=None):
    return {"hook_event_name": "PostToolUse", "tool_name": tool,
            "tool_input": dict(tool_input or {}), "tool_response": response}


def _deny_reason(out):
    return out["hookSpecificOutput"]["permissionDecisionReason"]


def _withheld_body(out):
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "PostToolUse"
    return hso["updatedToolOutput"]


@pytest.mark.asyncio
async def test_admission_branches():
    store, _ = _store()
    hook = rb.make_plugin_admission_hook("finance", _map(), client_id="c1", store=store)
    assert await hook(_pre("Bash", {"command": "ls"}), "t", {}) == {}
    assert await hook(_pre(SETUP), "t", {}) == {}
    assert "not executed" in _deny_reason(await hook(_pre(UNKNOWN), "t", {}))
    assert "casa.resultContract" in _deny_reason(await hook(_pre(LEGACY, {"secret_arg": "S3CR3T"}), "t", {}))
    assert "S3CR3T" not in _deny_reason(await hook(_pre(LEGACY, {"secret_arg": "S3CR3T"}), "t", {}))
    assert "not declared" in _deny_reason(await hook(_pre("mcp__plugin_probe_api__undeclared"), "t", {}))
    assert await hook(_pre(LIST), "t", {}) == {}
    # a capability tool with no operator-bound turn: denied, nothing registered
    with _Origin(None):
        assert "operator" in _deny_reason(await hook(_pre(FETCH), "t", {}))
    assert store.inflight_count() == 0
    with _Origin(DM):
        assert await hook(_pre(FETCH), "call-1", {}) == {}
    assert store.inflight_count() == 1


@pytest.mark.asyncio
async def test_admission_opens_a_call_with_the_worker_that_made_it():
    """A call a worker of the session makes carries the worker's id in the hook
    input; the session's own call carries none. Both are capped."""
    store, _ = _store()
    hook = rb.make_plugin_admission_hook("finance", _map(), client_id="c1", store=store)
    with _Origin(DM):
        assert await hook({**_pre(FETCH), "agent_id": "a1"}, "call-1", {}) == {}
        assert await hook(_pre(FETCH), "call-2", {}) == {}
        ref, _ = store.deposit(client_id="c1", slot="link", value=SENTINEL,
                               tool_use_id="call-2")
        store.close_call("c1", "call-2")
        # a consumer's redemption window is opened the same way
        assert "updatedInput" in (await hook(
            {**_pre(DONE, {"l": ref}), "agent_id": "a2"}, "call-3", {}))["hookSpecificOutput"]
    got = {call: (c.agent_id, c.capped) for (_, call), c in store._inflight.items()}
    assert got == {"call-1": ("a1", True), "call-3": ("a2", True)}
    assert store.close_agent("c1", "a2") == 1


@pytest.mark.parametrize("main", [False, True])
@pytest.mark.asyncio
async def test_a_mains_records_carry_no_expiry_and_every_other_sessions_do(main):
    """The builder of a role's main says so; its admission then opens every
    record of a call uncapped, a consumer's redemption window included."""
    store, _ = _store()
    hook = rb.make_plugin_admission_hook("finance", _map(), client_id="c1", store=store,
                                         main=main)
    with _Origin(DM):
        assert await hook(_pre(FETCH), "call-1", {}) == {}
        ref, _ = store.deposit(client_id="c1", slot="link", value=SENTINEL,
                               tool_use_id="call-1")
        store.close_call("c1", "call-1")
        assert "updatedInput" in (await hook(
            _pre(DONE, {"l": ref}), "call-2", {}))["hookSpecificOutput"]
        assert await hook(_pre(FETCH), "call-3", {}) == {}
    got = {call: c.capped for (_, call), c in store._inflight.items()}
    assert got == {"call-2": not main, "call-3": not main}


def test_a_call_is_quiet_only_when_it_is_opened_quiet():
    store, _ = _store()
    _open(store, call="a")
    store.open_call(client_id="c1", artifact_id=ARTIFACT, tool_name=FETCH, tool_use_id="b",
                    identity=_identity(), provides=("link",), quiet=True)
    assert store._inflight[("c1", "a")].quiet is False
    assert store._inflight[("c1", "b")].quiet is True


ASKED_BY_A_COLLEAGUE = {**DM, "role": "assistant", "_delegation_id": "d-1",
                        "delegation_depth": 2,
                        "_handoff_chain": ("assistant", "browser", "finance")}


@pytest.mark.parametrize("origin,quiet", [
    pytest.param(DM, False, id="its-own-turn"),
    pytest.param({**ASKED_BY_A_COLLEAGUE, "_operator_task": True}, True,
                 id="a-colleague-asked-under-the-operators-task"),
    pytest.param(ASKED_BY_A_COLLEAGUE, False, id="a-colleague-asked-outside-it"),
    pytest.param({**ASKED_BY_A_COLLEAGUE, "_operator_task": True,
                  "_handoff_chain": ("assistant", "finance"), "delegation_depth": 1},
                 False, id="the-resident-asked-under-the-operators-task"),
])
@pytest.mark.asyncio
async def test_admission_opens_a_call_quiet_only_for_a_helper_under_the_operators_task(
        origin, quiet):
    """An ordinary capability call (it asks Casa nothing and runs on no erase
    turn) is admitted on every one of these turns; what differs is whether its
    messages will notify."""
    store, _ = _store()
    hook = rb.make_plugin_admission_hook("finance", _map(), client_id="c1", store=store)
    with _Origin(origin):
        assert await hook(_pre(FETCH), "call-1", {}) == {}
    assert store._inflight[("c1", "call-1")].quiet is quiet


@pytest.mark.asyncio
async def test_a_capability_refused_off_his_turn_names_casas_rule_and_his_remedy():
    """casa-test 2026-11-03: refused on a follow-up turn nobody typed, the browsing
    specialist said "Casa Browser wouldn't accept the request", and the assistant later told
    the operator "Casa Browser only takes those directly from you". The rule is Casa's: the
    refusal says so, and what he can do."""
    store, _ = _store()
    hook = rb.make_plugin_admission_hook("finance", _map(), client_id="c1", store=store)
    with _Origin(None):
        reason = _deny_reason(await hook(_pre(FETCH), "t", {}))
    assert reason.startswith("not executed: Casa runs a tool that returns a capability only "
                             "on a turn the operator started himself")
    assert reason.count("This is Casa's rule, not the plugin's or its app's.") == 1
    assert reason.endswith("if the work is still wanted, he can send the request again "
                           "himself.")
    assert store.inflight_count() == 0


@pytest.mark.asyncio
async def test_admission_arms_a_declared_consumer_and_denies_a_stale_reference():
    store, _ = _store()
    hook = rb.make_plugin_admission_hook("finance", _map(), client_id="c1", store=store)
    with _Origin(DM):
        await hook(_pre(FETCH), "call-1", {})
        ref, _ = store.deposit(client_id="c1", slot="link", value=SENTINEL)
        store.close_call("c1", "call-1")
        out = await hook(_pre(DONE, {"l": ref, "note": "x"}), "call-2", {})
        hso = out["hookSpecificOutput"]
        assert hso["hookEventName"] == "PreToolUse"
        assert hso["updatedInput"]["note"] == "x"
        ref2, ticket = hso["updatedInput"]["l"].split(":")
        assert ref2 == ref and re.fullmatch(r"[0-9a-f]{32}", ticket)
        assert store.redeem(client_id="c1", reference=ref, ticket=ticket) == (SENTINEL, None)
        # an inert string in the declared parameter is left alone
        assert await hook(_pre(DONE, {"l": "not-a-reference"}), "call-3", {}) == {}
        # a spent / unknown reference is a deny, never a pass
        assert "not redeemable" in _deny_reason(await hook(_pre(DONE, {"l": ref}), "call-4", {}))
        assert "not redeemable" in _deny_reason(
            await hook(_pre(DONE, {"l": "casa-cap-" + "9" * 32}), "call-5", {}))


@pytest.mark.asyncio
async def test_admission_refuses_a_reference_from_another_identity():
    store, _ = _store()
    hook = rb.make_plugin_admission_hook("finance", _map(), client_id="c1", store=store)
    ref = _minted(store, operator_id=999)         # minted for another operator
    with _Origin(DM):
        assert "not redeemable" in _deny_reason(await hook(_pre(DONE, {"l": ref}), "d", {}))
    assert store.redeem(client_id="c1", reference=ref, ticket="0" * 32) == (None, "not_armed")


@pytest.mark.asyncio
async def test_exchange_tool_registers_and_arms():
    store, _ = _store()
    hook = rb.make_plugin_admission_hook("finance", _map(), client_id="c1", store=store)
    ref = _minted(store)
    with _Origin(DM):
        out = await hook(_pre(SWAP, {"l": ref}), "swap-1", {})
    assert out["hookSpecificOutput"]["updatedInput"]["l"].startswith(ref + ":")
    assert store.inflight_count() == 1
    assert store.deposit(client_id="c1", slot="token", value="t")[1] is None


@pytest.mark.asyncio
async def test_exchange_retry_after_a_stale_reference_returns_its_result():
    # #1651: the stale-reference refusal tells the model to fetch a fresh
    # reference and retry; that retry deposits and its result comes back.
    store, _ = _store()
    hook = rb.make_plugin_admission_hook("finance", _map(), client_id="c1", store=store)
    result_hook = rb.make_result_hook(_map(), client_id="c1", store=store)
    with _Origin(DM):
        stale = "casa-cap-" + "9" * 32
        assert "not redeemable" in _deny_reason(
            await hook(_pre(SWAP, {"l": stale}), "swap-1", {}))
        fresh = _minted(store)
        out = await hook(_pre(SWAP, {"l": fresh}), "swap-2", {})
        assert "updatedInput" in out["hookSpecificOutput"]
        ref, err = store.deposit(client_id="c1", slot="token", value="TOKEN")
        assert err is None
        assert await result_hook(
            _post(SWAP, json.dumps({"token": ref}), {"l": fresh}), "swap-2", {}) == {}
    assert store.inflight_count() == 0


@pytest.mark.asyncio
async def test_authorization_runs_before_arming_and_its_deny_arms_nothing():
    store, _ = _store()
    calls = []

    async def authz_deny(input_data, tool_use_id, ctx):
        calls.append(tool_use_id)
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                       "permissionDecision": "deny",
                                       "permissionDecisionReason": "needs approval"}}

    async def authz_allow(input_data, tool_use_id, ctx):
        calls.append(tool_use_id)
        return {}

    ref = _minted(store)
    protected = {DONE: {"artifact_id": ARTIFACT, "summary": None}}
    deny_hook = rb.make_plugin_admission_hook(
        "finance", _map(), client_id="c1", store=store, authz_hook=authz_deny, protected=protected)
    with _Origin(DM):
        out = await deny_hook(_pre(DONE, {"l": ref}), "d1", {})
    assert _deny_reason(out) == "needs approval" and calls == ["d1"]
    assert store._refs[ref].armed is None                 # nothing armed
    allow_hook = rb.make_plugin_admission_hook(
        "finance", _map(), client_id="c1", store=store, authz_hook=authz_allow, protected=protected)
    with _Origin(DM):
        out = await allow_hook(_pre(DONE, {"l": ref}), "d2", {})
    assert calls == ["d1", "d2"] and "updatedInput" in out["hookSpecificOutput"]
    # a non-adopting plugin's tool is refused BEFORE authorization is consulted
    with _Origin(DM):
        await allow_hook(_pre(LEGACY), "d3", {})
    assert calls == ["d1", "d2"]
    # an unprotected tool never consults authorization
    with _Origin(DM):
        await allow_hook(_pre(LIST), "d4", {})
    assert calls == ["d1", "d2"]
    assert getattr(allow_hook, "_casa_authz_role") == "finance"


@pytest.mark.asyncio
async def test_admission_exception_is_a_deny_never_a_pass():
    broken = SimpleNamespace(plugins=None, tools=None,
                             plugin_seg_of=lambda name: (_ for _ in ()).throw(RuntimeError("x")))
    hook = rb.make_plugin_admission_hook("finance", broken, client_id="c1", store=_store()[0])
    out = await hook(_pre(FETCH), "t", {})
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.asyncio
async def test_result_hook_branches():
    store, _ = _store()
    hook = rb.make_result_hook(_map(), client_id="c1", store=store)
    resp = json.dumps({"secret_field": SENTINEL})
    assert await hook(_post("Bash", "x"), "t", {}) == {}
    assert await hook(_post(SETUP, resp), "t", {}) == {}
    assert await hook(_post(LIST, resp), "t", {}) == {}
    for tool in (UNKNOWN, LEGACY, "mcp__plugin_probe_api__undeclared"):
        body = _withheld_body(await hook(_post(tool, resp), "t", {}))
        parsed = json.loads(body)
        assert parsed["casa_result_withheld"] is True
        assert body.count(SENTINEL) == 0 and body.count("secret_field") == 0
    assert json.loads(_withheld_body(await hook(_post(LEGACY, resp), "t", {})))["plugin"] == "legacy"


@pytest.mark.asyncio
async def test_capability_result_passes_only_with_its_own_references():
    store, _ = _store()
    hook = rb.make_result_hook(_map(), client_id="c1", store=store)
    # a conforming producer: deposit during the call, return the reference
    _open(store)
    ref, _ = store.deposit(client_id="c1", slot="link", value=SENTINEL)
    assert await hook(_post(FETCH, json.dumps({"account": "ops", "link": ref})), "call-1", {}) == {}
    assert store.inflight_count() == 0 and store.reference_count() == 1
    # the list-of-blocks projection (measured for a dict-returning tool)
    _open(store, call="call-2")
    ref2, _ = store.deposit(client_id="c1", slot="link", value=SENTINEL)
    blocks = [{"type": "text", "text": json.dumps({"link": ref2})}]
    assert await hook(_post(FETCH, blocks), "call-2", {}) == {}
    # a result that omits the declared slot: withheld, its deposit dropped
    _open(store, call="call-3")
    ref3, _ = store.deposit(client_id="c1", slot="link", value=SENTINEL)
    body = _withheld_body(await hook(_post(FETCH, json.dumps({"account": "ops"})), "call-3", {}))
    assert body.count(SENTINEL) == 0 and ref3 not in store._refs
    # a foreign reference, a non-object result, a call never admitted
    _open(store, call="call-4")
    store.deposit(client_id="c1", slot="link", value=SENTINEL)
    _withheld_body(await hook(_post(FETCH, json.dumps({"link": rb.new_reference()})), "call-4", {}))
    _open(store, call="call-5")
    store.deposit(client_id="c1", slot="link", value=SENTINEL)
    _withheld_body(await hook(_post(FETCH, "just a string"), "call-5", {}))
    _withheld_body(await hook(_post(FETCH, json.dumps({"link": ref})), "never-opened", {}))
    _withheld_body(await hook(_post(FETCH, {"dict": "projection"}), "x", {}))


@pytest.mark.asyncio
async def test_result_hook_exception_withholds():
    broken = SimpleNamespace(plugins=None, tools=None,
                             plugin_seg_of=lambda name: (_ for _ in ()).throw(RuntimeError("x")))
    hook = rb.make_result_hook(broken, client_id="c1", store=_store()[0])
    body = _withheld_body(await hook(_post(FETCH, SENTINEL), "t", {}))
    assert body.count(SENTINEL) == 0


@pytest.mark.asyncio
async def test_failure_hook_closes_the_call_and_drops_its_deposits():
    store, _ = _store()
    hook = rb.make_failure_hook(_map(), client_id="c1", store=store)
    _open(store)
    store.deposit(client_id="c1", slot="link", value=SENTINEL)
    out = await hook({"hook_event_name": "PostToolUseFailure", "tool_name": FETCH,
                      "tool_input": {}, "error": "Error executing tool: " + SENTINEL}, "call-1", {})
    assert out == {} and store.inflight_count() == 0 and store.reference_count() == 0
    assert await hook({"tool_name": "Bash"}, "t", {}) == {}


def test_matchers_and_env_shape():
    from claude_agent_sdk import HookMatcher
    res = SimpleNamespace(plugins=[])
    ms = rb.broker_matchers("finance", res, client_id="abc")
    assert sorted(ms) == ["PostToolUse", "PostToolUseFailure", "PreToolUse"]
    for event, lst in ms.items():
        assert len(lst) == 1 and isinstance(lst[0], HookMatcher)
        assert lst[0].matcher == "mcp__plugin_.*"
        # #1015: the matcher timeout is a commitment, not the SDK's default
        assert lst[0].timeout == 60.0 == rb.HOOK_TIMEOUT_S
        assert re.fullmatch(lst[0].matcher, FETCH) and not re.fullmatch(lst[0].matcher, "Bash")
    assert ms["PreToolUse"][0].hooks[0]._casa_result_broker == "admission"
    assert ms["PreToolUse"][0].hooks[0]._casa_result_broker_client == "abc"
    assert rb.broker_env("abc") == {"CASA_BROKER_CLIENT": "abc",
                                    "CASA_BROKER_SOCKET": "/run/casa/internal.sock"}
    assert not any(k.startswith("CASA_PLUGIN_") for k in rb.broker_env("abc"))


# ---------------------------------------------------------------------------
# the routes — resolved without a listening socket
# ---------------------------------------------------------------------------

async def _call(handler, body):
    from aiohttp import web
    app = web.Application()
    app.router.add_post("/x", handler)
    payload = body if isinstance(body, bytes) else json.dumps(body).encode()
    import aiohttp
    from unittest.mock import MagicMock
    stream = aiohttp.streams.StreamReader(MagicMock(), 2 ** 16, loop=asyncio.get_running_loop())
    stream.feed_data(payload)
    stream.feed_eof()
    req = make_mocked_request("POST", "/x", payload=stream, app=app,
                              headers={"Content-Type": "application/json"})
    resp = await handler(req)
    return resp.status, json.loads(resp.body)


@pytest.mark.asyncio
async def test_deposit_and_redeem_routes():
    store, _ = _store()
    dep = rb.build_broker_deposit_handler(store)
    red = rb.build_broker_redeem_handler(store)
    assert await _call(dep, b"{") == (200, {"error": "bad_json"})
    assert await _call(dep, ["x"]) == (200, {"error": "bad_json"})
    assert await _call(dep, {"slot": "link", "value": "v"}) == (200, {"error": "bad_client"})
    assert await _call(dep, {"client": "c1", "value": "v"}) == (200, {"error": "bad_slot"})
    assert await _call(dep, {"client": "c1", "slot": "link"}) == (200, {"error": "bad_value"})
    assert await _call(dep, {"client": "c1", "slot": "link", "value": "x" * (rb.MAX_VALUE_BYTES + 1)}) == (
        200, {"error": "value_too_large"})
    assert await _call(dep, {"client": "c1", "slot": "link", "value": SENTINEL}) == (
        200, {"error": "no_call_in_flight"})
    _open(store)
    status, body = await _call(dep, {"client": "c1", "slot": "link", "value": SENTINEL})
    assert status == 200 and rb.is_reference(body["reference"])
    ref = body["reference"]
    store.close_call("c1", "call-1")
    _open(store, client="c9", call="d", provides=(), tool=DONE)
    ticket = store.arm(reference=ref, identity=_identity(), slot="link", client_id="c9", tool_use_id="d")
    assert await _call(red, {"client": "c9", "reference": "nope", "ticket": ticket}) == (200, {"error": "bad_reference"})
    assert await _call(red, {"client": "c9", "reference": ref, "ticket": "zz"}) == (200, {"error": "bad_ticket"})
    assert await _call(red, {"reference": ref, "ticket": ticket}) == (200, {"error": "bad_client"})
    assert await _call(red, {"client": "c1", "reference": ref, "ticket": ticket}) == (200, {"error": "wrong_client"})
    assert await _call(red, {"client": "c9", "reference": ref, "ticket": ticket}) == (200, {"value": SENTINEL})
    assert await _call(red, {"client": "c9", "reference": ref, "ticket": ticket}) == (200, {"error": "unknown_or_used"})


@pytest.mark.asyncio
async def test_deposit_route_reaches_the_call_the_body_names():
    store, _ = _store()
    dep = rb.build_broker_deposit_handler(store)
    _open(store, call="a")
    _open(store, call="b")
    base = {"client": "c1", "slot": "link", "value": SENTINEL}
    assert await _call(dep, base) == (200, {"error": "ambiguous_call"})
    assert await _call(dep, {**base, "tool_use_id": 7}) == (200, {"error": "bad_tool_use_id"})
    assert await _call(dep, {**base, "tool_use_id": "nope"}) == (
        200, {"error": "no_call_in_flight"})
    assert store.reference_count() == 0
    status, body = await _call(dep, {**base, "tool_use_id": "b"})
    assert status == 200 and rb.is_reference(body["reference"])
    assert store._inflight[("c1", "b")].deposits == {"link": body["reference"]}
    assert store._inflight[("c1", "a")].deposits == {}


@pytest.mark.asyncio
async def test_deposit_route_carries_caption_and_label():
    store, _ = _store()
    dep = rb.build_broker_deposit_handler(store)
    _open_delivering(store)
    base = {"client": "c1", "slot": "approval_link", "value": URL}
    assert await _call(dep, {**base, "caption": 7}) == (200, {"error": "bad_caption"})
    assert await _call(dep, {**base, "label": ["x"]}) == (200, {"error": "bad_label"})
    assert await _call(dep, {**base, "value": "http://x.example/"}) == (200, {"error": "bad_link"})
    assert await _call(dep, {**base, "label": "www.x"}) == (200, {"error": "bad_label"})
    status, body = await _call(dep, {**base, "caption": "one-time", "label": "Approve"})
    assert status == 200 and rb.is_reference(body["reference"])
    r = store._refs[body["reference"]]
    assert (r.caption, r.label) == ("one-time", "Approve")


@pytest.mark.asyncio
async def test_deposit_route_ignores_metadata_for_an_undelivered_slot():
    """Diff round 1 (Astra S1): the base ignored unknown request members, so
    a deposit for a slot the call does NOT deliver must mint a reference
    whatever `caption`/`label` carry — even a non-string. Only a delivered
    slot judges them, type included."""
    store, _ = _store()
    dep = rb.build_broker_deposit_handler(store)
    _open(store)                       # provides ("link",), delivers nothing
    status, body = await _call(dep, {"client": "c1", "slot": "link", "value": SENTINEL,
                                     "caption": 7, "label": False})
    assert status == 200 and rb.is_reference(body["reference"])
    assert (store._refs[body["reference"]].caption,
            store._refs[body["reference"]].label) == ("", "")
    _open_delivering(store, call="link-1")
    assert await _call(dep, {"client": "c1", "slot": "approval_link", "value": URL,
                             "caption": 7}) == (200, {"error": "bad_caption"})
    assert await _call(dep, {"client": "c1", "slot": "approval_link", "value": URL,
                             "label": False}) == (200, {"error": "bad_label"})
    assert store.reference_count() == 1


# ---------------------------------------------------------------------------
# the builders
# ---------------------------------------------------------------------------

def _broker_hooks(opts):
    out = {}
    for event, ms in (opts.hooks or {}).items():
        for m in ms:
            for h in m.hooks:
                tag = getattr(h, "_casa_result_broker", None)
                if tag:
                    out.setdefault(event, []).append(h)
    return out


def test_executor_builder_carries_no_broker(tmp_path, monkeypatch):
    """Executors are outside the contract (#923). Since v0.351.0 the
    only executor, the configurator, is built through the specialist builder
    and loads no plugin — not even one assigned to ``executor:configurator``
    — so it carries no broker matchers and no broker env."""
    import agent_loader
    from plugin_registry import reload_snapshot
    from plugin_fixtures import entry, mk_artifact, mk_registry
    store = tmp_path / "store"
    e = entry("execplug", ["executor:configurator"], source_type="bundled")
    mk_artifact(store, "execplug", e["artifact_id"], mcp_servers={"execplug": {}})
    reload_snapshot(registry_path=mk_registry(tmp_path, [e]), store_root=store)
    monkeypatch.setattr(tools_mod, "_mcp_registry", None, raising=False)
    monkeypatch.setattr(tools_mod, "_agent_registry", None, raising=False)
    opts = tools_mod._build_specialist_options(agent_loader.load_configurator())
    assert opts.plugins == []
    assert _broker_hooks(opts) == {}
    assert not any(k.startswith("CASA_BROKER_") for k in (opts.env or {}))


def test_resident_and_specialist_builders_carry_one_of_each(tmp_path, monkeypatch):
    from plugin_registry import reload_snapshot
    from plugin_fixtures import entry, mk_artifact, mk_registry
    from test_agent_plugin_binding import _make_agent, _spec_cfg
    store = tmp_path / "store"
    e = entry("probe", ["resident:assistant", "specialist:finance"])
    mk_artifact(store, "probe", e["artifact_id"], mcp_servers={"api": {}},
                extra_manifest={"casa": {"protectedTools": ["danger"]}})
    reload_snapshot(registry_path=mk_registry(tmp_path, [e]), store_root=store)
    monkeypatch.setattr(tools_mod, "_mcp_registry", None, raising=False)
    monkeypatch.setattr(tools_mod, "_agent_registry", None, raising=False)

    async def run():
        return await _make_agent(tmp_path)._build_options(
            channel="telegram", channel_key="k", resume_sid=None)

    for opts in (asyncio.run(run()), tools_mod._build_specialist_options(_spec_cfg("finance"))):
        hooks = _broker_hooks(opts)
        assert {k: len(v) for k, v in hooks.items()} == {
            "PreToolUse": 1, "PostToolUse": 1, "PostToolUseFailure": 1}
        admission = hooks["PreToolUse"][0]
        assert opts.env["CASA_BROKER_CLIENT"] == admission._casa_result_broker_client
        # the protected plugin's authz decision rides on the composite, and
        # the standalone authz matcher is gone
        assert getattr(admission, "_casa_authz_role", None) is not None
        standalone = [h for m in opts.hooks["PreToolUse"] for h in m.hooks
                      if getattr(h, "_casa_authz_role", None) is not None
                      and getattr(h, "_casa_result_broker", None) is None]
        assert standalone == []


def test_plugin_free_session_carries_no_broker(tmp_path, monkeypatch):
    from plugin_registry import reload_snapshot
    from plugin_fixtures import mk_registry
    from test_agent_plugin_binding import _spec_cfg
    reload_snapshot(registry_path=mk_registry(tmp_path, []), store_root=tmp_path / "store")
    monkeypatch.setattr(tools_mod, "_mcp_registry", None, raising=False)
    monkeypatch.setattr(tools_mod, "_agent_registry", None, raising=False)
    opts = tools_mod._build_specialist_options(_spec_cfg("finance"))
    assert opts.plugins == [] and _broker_hooks(opts) == {}
    assert not any(k.startswith("CASA_BROKER_") for k in (opts.env or {}))


# ---------------------------------------------------------------------------
# the plugin lifecycle — the REAL update / remove / unassign paths
# ---------------------------------------------------------------------------

def _seed(artifact, role):
    _open(rb.STORE, client=f"c-{artifact[:4]}-{role}", call="call",
          identity=_identity(artifact_id=artifact, enforcement_role=role), artifact=artifact)
    ref, err = rb.STORE.deposit(client_id=f"c-{artifact[:4]}-{role}", slot="link", value=SENTINEL)
    assert err is None
    rb.STORE.close_call(f"c-{artifact[:4]}-{role}", "call")
    return ref


@pytest.fixture
def clean_store(monkeypatch):
    fresh = rb.ReferenceStore()
    monkeypatch.setattr(rb, "STORE", fresh)
    return fresh


@pytest.mark.asyncio
async def test_plugin_update_purges_the_old_artifact_references(monkeypatch, tmp_path, clean_store):
    from test_plugin_tools import _State, _entry, _wire, _pr
    st = _State()
    st.raw["plugins"].append(_entry())
    tools_mod2 = _wire(monkeypatch, tmp_path, st, publish=_pr(version="2.0.0"))
    old_id = st.raw["plugins"][0]["artifact_id"]
    _seed(old_id, "assistant")
    _seed(OTHER_ARTIFACT, "assistant")
    assert clean_store.reference_count() == 2
    r = await tools_mod2.plugin_update.handler({"name": "probe", "new_ref": "v2"})
    assert r.get("is_error") is not True
    assert clean_store.reference_count() == 1
    assert clean_store.purge_artifact(old_id) == 0


@pytest.mark.asyncio
async def test_plugin_remove_purges_artifact_and_role_references(monkeypatch, tmp_path, clean_store):
    from test_plugin_tools import _State, _entry, _wire, _pr
    st = _State()
    st.raw["plugins"].append(_entry())
    tools_mod2 = _wire(monkeypatch, tmp_path, st, publish=_pr())
    old_id = st.raw["plugins"][0]["artifact_id"]
    _seed(old_id, "assistant")
    _seed(OTHER_ARTIFACT, "assistant")        # same role, other artifact
    _seed(OTHER_ARTIFACT, "finance")          # neither
    assert clean_store.reference_count() == 3
    r = await tools_mod2.plugin_remove.handler({"name": "probe"})
    assert r.get("is_error") is not True
    assert clean_store.reference_count() == 1


@pytest.mark.asyncio
async def test_plugin_unassign_purges_the_role_references(monkeypatch, tmp_path, clean_store):
    from test_plugin_tools import _State, _entry, _wire, _pr
    st = _State()
    st.raw["plugins"].append(_entry())
    tools_mod2 = _wire(monkeypatch, tmp_path, st, publish=_pr())
    _seed(ARTIFACT, "assistant")
    _seed(ARTIFACT, "finance")
    assert clean_store.reference_count() == 2
    r = await tools_mod2.plugin_unassign.handler({"name": "probe", "target": "resident:assistant"})
    assert r.get("is_error") is not True
    assert clean_store.reference_count() == 1
