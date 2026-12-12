"""Task 7 (A:§3.2): the fail-closed PreToolUse authorization hook + its wiring
into residents and specialists (executors get nothing).

The hook is the enforcement core of v0.76.0. It:
  - passes unprotected tools through untouched (never touches store/coordinator);
  - denies FIRST for unsupported transport/execution, then for an explicit
    role mismatch;
  - checks provenance BEFORE consuming any grant (a copied webhook chat/user id
    can never spend a grant);
  - consumes a single-use, argument-bound grant if one exists (allow ⇒ ``{}``);
  - otherwise posts (or reuses) ONE confirmation challenge and denies, naming
    the button — settled_post delivery_failed / inactive get their own denials;
  - wraps the entire protected path fail-closed: every non-CancelledError
    exception at ANY stage is logged and returns a VALID SDK deny;
    CancelledError propagates.

Coordinator/broker/channel test doubles mirror ``tests/test_authz_grants.py``
(the real ``VerdictBroker`` + a recording ``_FakeChannel``) so the settled_post
outcomes are driven END-TO-END through the real coordinator.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import agent as agent_mod
import tools as tools_mod
import provenance as provenance_mod
import authz_grants
from authz_grants import (
    ChallengeCoordinator, GrantKey, GrantStore,
    canonical_args_hash, make_resident_authz_hook,
    _DENY_UNSUPPORTED_ORIGIN, _DENY_ROLE_MISMATCH,
    _DENY_UNRENDERABLE, _DENY_PENDING, _DENY_DELIVERY_FAILED, _DENY_INACTIVE,
    _DENY_POSTED, _DENY_INTERNAL, _DENY_NOT_OPERATOR,
)

from _fixture_a import as_endpoint, install_transport, transport_for

pytestmark = pytest.mark.unit


def AuthzDeps(*, channel, **kw):
    """``authz_grants.AuthzDeps`` with the recording *channel* registered as
    bot 111's endpoint of a real transport, which becomes both the deps'
    channel and the transport the identity is resolved through."""
    transport = install_transport(transport_for(as_endpoint(channel)))
    return authz_grants.AuthzDeps(channel=transport, **kw)


@pytest.fixture(autouse=True)
def _casa_bot(monkeypatch):
    """Bot 111 serves the turn's route even in a test that builds no deps."""
    install_transport(transport_for(_FakeChannel()), monkeypatch)


TOOL = "mcp__plugin_p_p__invoice_reset"
ARTIFACT = "artifact-1"
# protected_map values are {"artifact_id", "summary", "plugin", "tool"} — the
# hook binds ONLY artifact_id into the grant; summary, plugin and the declared
# tool name feed the card.
PROTECTED = {TOOL: {"artifact_id": ARTIFACT, "summary": None, "plugin": "p",
                    "tool": "invoice_reset"}}


# ---------------------------------------------------------------------------
# Origin + hook drivers
# ---------------------------------------------------------------------------


def _origin(**overrides) -> dict:
    """A dm/direct finance origin by default (role == execution_role)."""
    base = {
        "role": "finance",
        "channel": "telegram",
        "chat_id": "42",
        "user_id": 100,
        "cid": "abc",
        "message_type": "channel_in",
        "source": "telegram",
        "execution_role": "finance",
        "_tg_bot": 111,
    }
    base.update(overrides)
    return base


class _OriginCtx:
    """Set agent.origin_var for the block."""

    def __init__(self, origin: dict | None):
        self._origin = origin

    def __enter__(self):
        self._otok = agent_mod.origin_var.set(self._origin)
        return self

    def __exit__(self, *exc):
        agent_mod.origin_var.reset(self._otok)


def _mk_hook(*, role="finance", protected=None, deps=None, deps_factory=None):
    protected = PROTECTED if protected is None else protected
    if deps_factory is None:
        def deps_factory():
            return deps
    return make_resident_authz_hook(role, protected, deps_factory)


async def _call(hook, *, tool_name=TOOL, tool_input=None):
    if tool_input is None:
        tool_input = {"amount": 10}
    return await hook({"tool_name": tool_name, "tool_input": tool_input},
                      None, {})


def _deny_reason(out):
    hso = (out or {}).get("hookSpecificOutput", {})
    assert hso.get("permissionDecision") == "deny", out
    return hso.get("permissionDecisionReason", "")


def _expected_key(tool_input, *, role="finance", operator_id=100, chat_id=42,
                  artifact=ARTIFACT, tool=TOOL) -> GrantKey:
    return GrantKey(operator_id=operator_id, bot_id=111, chat_id=chat_id,
                    enforcement_role=role, artifact_id=artifact,
                    tool_name=tool, args_hash=canonical_args_hash(tool_input))


# ---------------------------------------------------------------------------
# Coordinator / broker / channel doubles (mirror test_authz_grants.py)
# ---------------------------------------------------------------------------


class _FakeChannel:
    def __init__(self):
        self.posts: list = []
        self.edits: list = []
        self.dispatches: list = []
        self.post_result: int | None = 55
        self.post_raises = False
        self.post_gate: asyncio.Event | None = None
        self.dispatch_result = True
        # #368: fakes model the CONFIGURED-operator sender by default; the
        # operator-only gate tests flip this to model a stranger (or an
        # accept-all deployment, where NO sender is the operator).
        self.operator_ok = True

    def _user_id_is_operator(self, user_id) -> bool:
        return self.operator_ok

    async def post_dm_keyboard(self, *, chat_id, request_id, text, options,
                               entities=None):
        self.posts.append((chat_id, request_id, text, tuple(options)))
        if self.post_gate is not None:
            await self.post_gate.wait()
        if self.post_raises:
            raise RuntimeError("post boom")
        return self.post_result

    async def edit_dm_message(self, chat_id, message_id, text, literal=False):
        self.edits.append((chat_id, message_id, text))
        return True

    async def _dispatch_button_continuation(self, **kw):
        self.dispatches.append(kw)
        return self.dispatch_result



def _fresh_coord(monkeypatch, *, ttl=None):
    """A fresh real broker (monkeypatched into the singleton slot the
    coordinator resolves at call time), a fresh coordinator, a fake channel."""
    import verdict_broker
    broker = verdict_broker.VerdictBroker()
    monkeypatch.setattr(verdict_broker, "BROKER", broker)
    if ttl is not None:
        monkeypatch.setattr(authz_grants, "_CHALLENGE_TTL_S", ttl)
    return broker, ChallengeCoordinator(), _FakeChannel()


async def _settle(n: int = 6):
    for _ in range(n):
        await asyncio.sleep(0)


class _ExplodingStore:
    """A grant store whose every method raises — proves the passthrough path
    never touches it, and stands in for the injected store-stage failure."""

    def consume(self, key):
        raise AssertionError("store must not be consulted here")

    def mint(self, key, **kw):
        raise AssertionError("store must not be minted here")


class _ExplodingCoord:
    def get_or_create(self, *a, **kw):
        raise AssertionError("coordinator must not be consulted here")


# ===========================================================================
# Passthrough
# ===========================================================================


class TestPassthrough:
    async def test_unprotected_tool_returns_empty_no_deps_no_store_touch(self):
        called = {"factory": False}

        def factory():
            called["factory"] = True
            return AuthzDeps(channel=_FakeChannel(), grants=_ExplodingStore(),
                             challenges=_ExplodingCoord())

        hook = _mk_hook(deps_factory=factory)
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_name="Read", tool_input={"x": 1})
        assert out == {}
        assert called["factory"] is False  # deps never resolved for passthrough


# ===========================================================================
# Provenance gates (before any grant lookup)
# ===========================================================================


class TestProvenanceGates:
    async def test_other_transport_denies_without_challenge(self):
        channel = _FakeChannel()
        deps = AuthzDeps(channel=channel, grants=_ExplodingStore(),
                         challenges=_ExplodingCoord())
        hook = _mk_hook(deps=deps)
        # webhook-style turn: not a telegram channel_in
        with _OriginCtx(_origin(message_type="webhook", source="webhook")):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_UNSUPPORTED_ORIGIN
        assert channel.posts == []

    async def test_role_mismatch_explicit_deny(self):
        channel = _FakeChannel()
        deps = AuthzDeps(channel=channel, grants=_ExplodingStore(),
                         challenges=_ExplodingCoord())
        # dm/direct origin (role==execution_role==butler) but the hook's closure
        # role is finance — an explicit deny, not an assert.
        hook = _mk_hook(role="finance", deps=deps)
        with _OriginCtx(_origin(role="butler", execution_role="butler")):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_ROLE_MISMATCH
        assert channel.posts == []

    async def test_no_channel_reachable_denies_unsupported_origin(self):
        """deps_factory returning None (no DM) ⇒ the unsupported-origin deny."""
        hook = _mk_hook(deps_factory=lambda: None)
        with _OriginCtx(_origin()):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_UNSUPPORTED_ORIGIN

    async def test_provenance_checked_before_consume_grant_intact(self):
        """A webhook turn with a LIVE grant consumes NOTHING (provenance denies
        first) — the grant remains consumable afterward (B4)."""
        store = GrantStore()
        ti = {"amount": 10}
        key = _expected_key(ti)
        store.mint(key)
        # spy: if the hook ever calls consume, it would spend the grant.
        deps = AuthzDeps(channel=_FakeChannel(), grants=store,
                         challenges=_ExplodingCoord())
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin(message_type="webhook", source="webhook")):
            out = await _call(hook, tool_input=ti)
        assert _deny_reason(out) == _DENY_UNSUPPORTED_ORIGIN
        assert store.consume(key) is True  # grant untouched by the hook


# ===========================================================================
# Operator-only authorization (#368)
# ===========================================================================


class TestOperatorOnlyAuthorization:
    """#368: an authorization challenge is answerable only by the configured
    operator, so for any other sender the hook denies OUTRIGHT — no challenge
    is posted (the requester must never approve their own protected call) and
    no grant is consumed."""

    async def test_non_operator_sender_is_denied_with_no_challenge(self):
        channel = _FakeChannel()
        channel.operator_ok = False
        deps = AuthzDeps(channel=channel, grants=_ExplodingStore(),
                         challenges=_ExplodingCoord())
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_NOT_OPERATOR
        assert channel.posts == []  # no self-approvable challenge
        # #221 discipline: instruction, not UI description, and nothing
        # about the user to paraphrase back at them.
        assert "the user" not in _DENY_NOT_OPERATOR

    async def test_accept_all_mode_denies_protected_tools_for_everyone(self):
        """With telegram_chat_id empty ("accept all chats") NO sender is the
        operator — `_user_id_is_operator` is False for every id — so protected
        tools are always denied. Same mechanics as the stranger case; pinned
        separately because it is the deliberate #368 behavior change for
        accept-all deployments."""
        channel = _FakeChannel()
        channel.operator_ok = False  # empty telegram_chat_id: nobody matches
        deps = AuthzDeps(channel=channel, grants=_ExplodingStore(),
                         challenges=_ExplodingCoord())
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin(user_id=999, chat_id="999")):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_NOT_OPERATOR
        assert channel.posts == []

    async def test_non_operator_with_live_grant_consumes_nothing(self):
        """The operator gate runs BEFORE consume: a non-operator turn with a
        LIVE grant for the identical call spends nothing (the grant remains
        consumable afterward)."""
        store = GrantStore()
        ti = {"amount": 10}
        key = _expected_key(ti)
        store.mint(key)
        channel = _FakeChannel()
        channel.operator_ok = False
        deps = AuthzDeps(channel=channel, grants=store,
                         challenges=_ExplodingCoord())
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input=ti)
        assert _deny_reason(out) == _DENY_NOT_OPERATOR
        assert store.consume(key) is True  # grant untouched by the hook

    async def test_operator_sender_still_reaches_consume(self):
        """The gate passes the configured operator through unchanged: a live
        grant is consumed and the call allowed."""
        store = GrantStore()
        ti = {"amount": 10}
        store.mint(_expected_key(ti))
        channel = _FakeChannel()  # operator_ok defaults True
        deps = AuthzDeps(channel=channel, grants=store,
                         challenges=_ExplodingCoord())
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input=ti)
        assert out == {}

    async def test_channel_without_operator_check_fails_closed(self):
        """A channel object that cannot answer the operator question denies —
        the gate must fail closed, never pass by default."""
        class _NoOperatorMethodChannel:
            posts: list = []

        deps = AuthzDeps(channel=_NoOperatorMethodChannel(),
                         grants=_ExplodingStore(),
                         challenges=_ExplodingCoord())
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_NOT_OPERATOR


# ===========================================================================
# Consume / challenge behaviour
# ===========================================================================


class TestConsumeAndChallenge:
    async def test_happy_path_challenge_posted_once_deny_names_button(
        self, monkeypatch,
    ):
        broker, coord, channel = _fresh_coord(monkeypatch)
        deps = AuthzDeps(channel=channel, grants=GrantStore(), challenges=coord)
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook)
        reason = _deny_reason(out)
        assert reason == _DENY_POSTED
        # #221: the deny is an INSTRUCTION to the model, not a description of
        # the operator's UI. It must carry the retry contract…
        assert "retry the SAME call" in reason
        # …and it must tell the model to stay silent, because the old
        # UI-describing wording got paraphrased straight back to the operator
        # in violation of the §Protected tools no-narration rule.
        assert "NO user-facing narration" in reason
        # The guard is the BOUNDARY, not one banned phrase: any statement
        # ABOUT THE USER is relayable ("posted to the user" and "delivered to
        # the user" are equally paraphrasable), so the deny must say nothing
        # about them at all.
        assert "the user" not in reason
        assert len(channel.posts) == 1  # exactly one keyboard

    async def test_pending_dedup_second_call_one_keyboard(self, monkeypatch):
        broker, coord, channel = _fresh_coord(monkeypatch)
        deps = AuthzDeps(channel=channel, grants=GrantStore(), challenges=coord)
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out1 = await _call(hook)
            out2 = await _call(hook)
        assert _deny_reason(out1) == _DENY_POSTED
        assert _deny_reason(out2) == _DENY_PENDING
        # #221: the dedup deny is an instruction too — the keyboard is already
        # in front of the operator, so the model must not narrate it either,
        # and the same say-nothing-about-them boundary applies.
        assert "NO user-facing narration" in _deny_reason(out2)
        assert "waiting for" not in _deny_reason(out2)
        assert "the user" not in _deny_reason(out2)
        assert len(channel.posts) == 1  # ONE keyboard for both calls

    async def test_mint_then_identical_call_allows(self, monkeypatch):
        broker, coord, channel = _fresh_coord(monkeypatch)
        store = GrantStore()
        ti = {"amount": 10}
        store.mint(_expected_key(ti))
        deps = AuthzDeps(channel=channel, grants=store, challenges=coord)
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input=ti)
        assert out == {}  # allow
        assert channel.posts == []

    async def test_third_call_rechallenges_single_use(self, monkeypatch):
        """mint → 1st identical call allows; 2nd identical call (grant spent) →
        re-challenge (single-use).

        Pins INV-PLUG-004. Red case demonstrated: dropping the `grant.used`
        half of GrantStore.consume's check fails this test.
        """
        broker, coord, channel = _fresh_coord(monkeypatch)
        store = GrantStore()
        ti = {"amount": 10}
        store.mint(_expected_key(ti))
        deps = AuthzDeps(channel=channel, grants=store, challenges=coord)
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            first = await _call(hook, tool_input=ti)
            second = await _call(hook, tool_input=ti)
        assert first == {}
        assert _deny_reason(second) == _DENY_POSTED
        assert len(channel.posts) == 1  # the re-challenge

    async def test_args_drift_rechallenges(self, monkeypatch):
        broker, coord, channel = _fresh_coord(monkeypatch)
        store = GrantStore()
        store.mint(_expected_key({"amount": 10}))
        deps = AuthzDeps(channel=channel, grants=store, challenges=coord)
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input={"amount": 999})  # drift
        assert _deny_reason(out) == _DENY_POSTED
        assert len(channel.posts) == 1

    async def test_enforcement_role_mismatch_cannot_consume(self, monkeypatch):
        """Two roles, same plugin+args: a grant minted for finance cannot be
        consumed by butler — its key's enforcement_role differs (B5)."""
        broker, coord, channel = _fresh_coord(monkeypatch)
        store = GrantStore()
        ti = {"amount": 10}
        store.mint(_expected_key(ti, role="finance"))  # minted for finance
        deps = AuthzDeps(channel=channel, grants=store, challenges=coord)
        hook = _mk_hook(role="butler", deps=deps)  # butler tries to consume
        with _OriginCtx(_origin(role="butler", execution_role="butler")):
            out = await _call(hook, tool_input=ti)
        assert _deny_reason(out) == _DENY_POSTED  # no consume ⇒ challenge

    async def test_artifact_mismatch_cannot_consume(self, monkeypatch):
        """A grant minted against a stale artifact_id cannot be consumed after a
        plugin update changes the resolved artifact."""
        broker, coord, channel = _fresh_coord(monkeypatch)
        store = GrantStore()
        ti = {"amount": 10}
        store.mint(_expected_key(ti, artifact="OLD-artifact"))
        deps = AuthzDeps(channel=channel, grants=store, challenges=coord)
        # hook's protected map names the NEW artifact.
        hook = _mk_hook(
            protected={TOOL: {"artifact_id": ARTIFACT, "summary": None}},
            deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input=ti)
        assert _deny_reason(out) == _DENY_POSTED

    async def test_restart_loses_grants_fresh_store_rechallenges(
        self, monkeypatch,
    ):
        """Pins INV-PLUG-005. Red case demonstrated: backing GrantStore._grants
        with a module-level dict shared across instances (persistence stand-in)
        fails this test."""
        broker, coord, channel = _fresh_coord(monkeypatch)
        old_store = GrantStore()
        ti = {"amount": 10}
        old_store.mint(_expected_key(ti))
        # a fresh process ⇒ a brand-new empty store; the grant is gone.
        deps = AuthzDeps(channel=channel, grants=GrantStore(), challenges=coord)
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input=ti)
        assert _deny_reason(out) == _DENY_POSTED
        assert old_store.consume(_expected_key(ti)) is True  # old one still had it

    async def test_delegated_target_role_is_originating_resident(
        self, monkeypatch,
    ):
        """A delegated specialist's challenge routes back to the ORIGINATING
        resident (origin.role, e.g. Ellen), not the enforcement role."""
        broker, coord, channel = _fresh_coord(monkeypatch)
        deps = AuthzDeps(channel=channel, grants=GrantStore(), challenges=coord)
        hook = _mk_hook(role="finance", deps=deps)
        # origin.role = assistant (Ellen), execution_role = finance ⇒ delegated.
        with _OriginCtx(_origin(role="assistant", execution_role="finance")):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_POSTED
        # the broker record's meta names Ellen as the continuation target.
        ((chat_id, rid, _text, _opts),) = channel.posts
        meta = broker.get_meta(namespace="resident_ask",
                               scope=f"authz:111:{chat_id}", request_id=rid)
        assert meta["target_role"] == "assistant"
        assert meta["enforcement_role"] == "finance"

    async def test_hook_threads_summary_and_display_name_end_to_end(
        self, monkeypatch,
    ):
        """The summary and the plugin travel: the hook reads them from
        ``protected_map`` next to ``artifact_id`` → passes them into
        get_or_create → the card the model is asked for carries them with the
        display name and the arguments. The posted card is the model's, titled
        with the display name, and shows neither the tool id nor the raw
        canonical JSON."""
        import approval_card
        import json

        seen = []
        reply = json.dumps({
            "action": "delete the May 2025 invoice draft",
            "summary": "The draft is removed; issued invoices stay.",
            "lines": [{"label": "Period", "value": "2025-05",
                       "sensitive": False}],
        })

        async def _ask(system, user):
            seen.append(json.loads(user))
            return reply

        monkeypatch.setattr(approval_card, "_ask", _ask)
        broker, coord, channel = _fresh_coord(monkeypatch)
        deps = AuthzDeps(channel=channel, grants=GrantStore(), challenges=coord,
                         display_name="Alex")
        protected = {TOOL: {"artifact_id": ARTIFACT,
                            "summary": "Delete the invoice draft for {period}",
                            "plugin": "lantern-invoice",
                            "tool": "invoice.reset"}}
        hook = _mk_hook(deps=deps, protected=protected)
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input={"period": "2025-05"})
        assert _deny_reason(out) == _DENY_POSTED
        assert len(seen) == 1
        assert seen[0]["requested_by"] == "Alex"
        assert seen[0]["plugin"] == "lantern-invoice"
        assert seen[0]["tool"] == "invoice.reset"  # the declared name
        assert seen[0]["what_the_plugin_says_it_does"] == (
            "Delete the invoice draft for {period}")
        assert seen[0]["arguments"] == {"period": "2025-05"}
        ((_chat_id, _rid, text, _opts),) = channel.posts
        assert text == (
            "🔐 Allow Alex to delete the May 2025 invoice draft?\n\n"
            "The draft is removed; issued invoices stay.\n\n"
            "Period: 2025-05\n"
            # Nothing was listed for the tool, so its details went unchecked.
            "⚠️ " + authz_grants.UNCHECKED_NOTE
        )
        assert "mcp__" not in text
        assert '{"period":"2025-05"}' not in text

    async def test_deeply_nested_arguments_still_get_an_answerable_card(
        self, monkeypatch,
    ):
        """Arguments nested 500 deep are canonical (they bind a grant like any
        other), so the operator must still get a card to answer: with the model
        unresponsive, exactly one card Casa wrote itself is posted, within its
        budget, with Approve and Deny."""
        import functools

        import approval_card
        from authz_grants import canonical_args_json
        from text_util import utf16_len

        async def _hang(system, user):
            await asyncio.Event().wait()

        monkeypatch.setattr(approval_card, "_ask", _hang)
        # The model's time budget, shortened so the hang ends in the fallback
        # quickly; everything else about the request is the real one.
        monkeypatch.setattr(approval_card, "CardRequest", functools.partial(
            approval_card.CardRequest, budget_s=0.05))
        deep: dict = {"leaf": "x"}
        for _ in range(499):
            deep = {"a": deep}
        canonical_args_json(deep)  # accepted: it binds a grant like any other
        broker, coord, channel = _fresh_coord(monkeypatch)
        deps = AuthzDeps(channel=channel, grants=GrantStore(), challenges=coord,
                         display_name="Alex")
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input=deep)
        assert _deny_reason(out) == _DENY_POSTED
        assert len(channel.posts) == 1
        (_chat_id, _rid, text, opts) = channel.posts[0]
        assert opts == ("Approve", "Deny")
        assert text.startswith("🔐 Allow Alex to use invoice_reset (p)?")
        assert utf16_len(text) <= 2600


# ===========================================================================
# #1791: names the tool would never receive are refused before any card
# ===========================================================================

_FASTMCP = json.loads(
    (Path(__file__).parent / "fixtures" / "fastmcp_schemas.json").read_text())
_SCHEMA = {"type": "object", "properties": {"id": {"type": "string"},
                                            "amount": {"type": "integer"}}}
_TYPO = {"id": "INV-1", "amout": 10}


def _list_schema(schema):
    """The tool's input schema, as the plugin's own listing put it in the cache."""
    import tool_descriptions
    tool_descriptions._cache[(ARTIFACT, "invoice_reset")] = {
        "description": None, "inputSchema": schema}


def _has_note(text: str) -> bool:
    return text.endswith("\n⚠️ " + authz_grants.UNCHECKED_NOTE)


class TestUndeclaredArguments:
    @pytest.fixture(autouse=True)
    def _short_wait(self, monkeypatch):
        import tool_descriptions
        tool_descriptions._reset_for_tests()
        monkeypatch.setattr(tool_descriptions, "WAIT_S", 0.05)

    def _env(self, monkeypatch, store=None):
        broker, coord, channel = _fresh_coord(monkeypatch)
        deps = AuthzDeps(channel=channel, grants=store or GrantStore(),
                         challenges=coord)
        return coord, channel, _mk_hook(deps=deps)

    async def test_an_undeclared_argument_is_refused_before_any_card(self, monkeypatch):
        """Pins INV-PLUG-064."""
        _list_schema(_SCHEMA)
        coord, channel, hook = self._env(monkeypatch)
        with _OriginCtx(_origin()):
            reason = _deny_reason(await _call(hook, tool_input=_TYPO))
        assert "amout" in reason and "id, amount" in reason
        assert channel.posts == [] and coord._entries == {}

    async def test_a_nested_undeclared_argument_is_refused_before_any_card(
            self, monkeypatch):
        """Pins INV-PLUG-064."""
        _list_schema(_FASTMCP["send"])
        coord, channel, hook = self._env(monkeypatch)
        call = {"payload": {"recipient": "a", "attachments": ["invoice.pdf"]}}
        with _OriginCtx(_origin()):
            reason = _deny_reason(await _call(hook, tool_input=call))
        assert "payload › attachments" in reason
        assert channel.posts == [] and coord._entries == {}

    async def test_a_grant_approved_for_undeclared_arguments_is_never_consumed(
            self, monkeypatch):
        """Pins INV-PLUG-064: a grant approved while nothing was listed is
        left alone once the listing shows the call names an undeclared
        argument; it expires at its TTL."""
        store = GrantStore()
        key = _expected_key(_TYPO)
        store.mint(key)
        _list_schema(_SCHEMA)
        coord, channel, hook = self._env(monkeypatch, store)
        with _OriginCtx(_origin()):
            reason = _deny_reason(await _call(hook, tool_input=_TYPO))
        assert "amout" in reason and channel.posts == []
        assert store.consume(key) is True

    async def test_a_call_waits_for_the_listing_in_flight_and_is_checked(
            self, monkeypatch):
        """Pins INV-PLUG-064."""
        import tool_descriptions
        tool_descriptions.bind_loop(asyncio.get_running_loop())
        monkeypatch.setattr(tool_descriptions, "WAIT_S", 1.0)

        async def listing():
            await asyncio.sleep(0.05)
            _list_schema(_SCHEMA)

        tool_descriptions._inflight[ARTIFACT] = asyncio.ensure_future(listing())
        coord, channel, hook = self._env(monkeypatch)
        with _OriginCtx(_origin()):
            reason = _deny_reason(await _call(hook, tool_input=_TYPO))
        assert "amout" in reason and channel.posts == []

    async def test_with_no_listed_schema_through_challenge_and_retry_the_card_says_it_was_not_checked(
            self, monkeypatch):
        """Pins INV-PLUG-064: with no schema to be had, the card says its
        details were not checked, and the operator's approval of that card
        is consumed by the retry."""
        import tool_descriptions
        store = GrantStore()
        coord, channel, hook = self._env(monkeypatch, store)
        with _OriginCtx(_origin()):
            first = await _call(hook, tool_input=_TYPO)
            await _settle()
            assert _deny_reason(first) == _DENY_POSTED
            assert len(channel.posts) == 1 and _has_note(channel.posts[0][2])
            store.mint(_expected_key(_TYPO))
            assert await _call(hook, tool_input=_TYPO) == {}
        assert tool_descriptions._cache == {}

    async def test_a_json_encoded_object_is_not_checked(self, monkeypatch):
        """Pins INV-PLUG-064: an object sent as JSON text where the schema
        declares an object is not certified as checked."""
        _list_schema(_FASTMCP["send"])
        coord, channel, hook = self._env(monkeypatch)
        call = {"payload": '{"recipient":"alice","attachments":["invoice.pdf"]}'}
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input=call)
            await _settle()
        assert _deny_reason(out) == _DENY_POSTED
        assert len(channel.posts) == 1 and _has_note(channel.posts[0][2])

    async def test_a_union_of_object_branches_is_not_checked(self, monkeypatch):
        """Pins INV-PLUG-064: which branch of a union the tool's validator
        picks decides what it drops, so such a call is not checked."""
        call = {"payload": {"channel": "mail", "recipient": "alice",
                            "attachment_paths": ["invoice.pdf"]}}
        for name in ("plain_union", "disc_union"):
            _list_schema(_FASTMCP[name])
            coord, channel, hook = self._env(monkeypatch)
            with _OriginCtx(_origin()):
                out = await _call(hook, tool_input=call)
                await _settle()
            assert _deny_reason(out) == _DENY_POSTED, name
            assert len(channel.posts) == 1 and _has_note(channel.posts[0][2]), name

    async def test_the_schema_is_found_under_the_tools_declared_name(self, monkeypatch):
        """Pins INV-PLUG-064: a tool declared ``invoice.reset`` runs as
        ``invoice_reset``; its listing is cached under the declared name, so a
        typo is refused before any card, with the grant left alone."""
        import tool_descriptions
        protected = {TOOL: dict(PROTECTED[TOOL], tool="invoice.reset")}
        tool_descriptions._cache[(ARTIFACT, "invoice.reset")] = {
            "description": None, "inputSchema": _SCHEMA}
        store = GrantStore()
        store.mint(_expected_key(_TYPO))
        broker, coord, channel = _fresh_coord(monkeypatch)
        hook = _mk_hook(protected=protected, deps=AuthzDeps(
            channel=channel, grants=store, challenges=coord))
        with _OriginCtx(_origin()):
            reason = _deny_reason(await _call(hook, tool_input=_TYPO))
        assert "invoice.reset does not take amout" in reason
        assert channel.posts == [] and coord._entries == {}
        assert store.consume(_expected_key(_TYPO)) is True

    async def test_a_tool_on_two_servers_gets_a_card_naming_its_server(self, monkeypatch):
        names = {"draft": "mcp__plugin_p_draft__publish",
                 "live": "mcp__plugin_p_live__publish"}
        protected = {full: dict(PROTECTED[TOOL], tool="publish", server=server)
                     for server, full in names.items()}
        for server, full in names.items():
            coord, channel, _hook = self._env(monkeypatch)
            hook = _mk_hook(protected=protected, deps=AuthzDeps(
                channel=channel, grants=GrantStore(), challenges=coord,
                display_name="Ellen"))
            with _OriginCtx(_origin()):
                out = await _call(hook, tool_name=full, tool_input={"id": "1"})
                await _settle()
            assert _deny_reason(out) == _DENY_POSTED
            assert channel.posts[0][2].startswith(
                f"🔐 Allow Ellen to use publish (p, {server} server)?")

    @pytest.mark.parametrize("servers, tool, calls", [
        ({"reports.v1": {"command": "x"}, "reports_v1": {"command": "y"}}, "count",
         ["mcp__plugin_p_reports_v1__count"]),
        ({"draft": {"command": "x"}, "live": {"command": "y"}}, "invoice.reset",
         ["mcp__plugin_p_draft__invoice_reset", "mcp__plugin_p_live__invoice_reset"]),
    ])
    async def test_a_name_that_is_not_one_to_one_is_carded_by_its_runtime_id(
            self, monkeypatch, tmp_path, servers, tool, calls):
        """Two servers that sanitize to one segment, or a declared spelling the
        runtime id does not carry: the card names the runtime id that runs,
        without the plugin's summary, and the call stays protected."""
        from plugin_grants import protected_map
        from plugin_registry import ResolutionResult, ResolvedPlugin
        (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))
        rp = ResolvedPlugin(name="p", artifact_id=ARTIFACT, path=str(tmp_path),
                            version="1.0.0", manifest={"casa": {"protectedTools": [
                                {"name": tool, "summary": "Reset the books"}]}})
        protected = protected_map(ResolutionResult(registry_valid=True, plugins=[rp]))
        for full in calls:
            coord, channel, _hook = self._env(monkeypatch)
            hook = _mk_hook(protected=protected, deps=AuthzDeps(
                channel=channel, grants=GrantStore(), challenges=coord,
                display_name="Ellen"))
            with _OriginCtx(_origin()):
                out = await _call(hook, tool_name=full, tool_input={"id": "1"})
                await _settle()
            assert _deny_reason(out) == _DENY_POSTED
            text = channel.posts[0][2]
            assert text.split("\n")[0] == f"🔐 Allow Ellen to use {full}?"
            assert "Reset the books" not in text and _has_note(text)

    async def test_an_ordinary_two_server_tool_keeps_its_friendly_title(
            self, monkeypatch, tmp_path):
        from plugin_grants import protected_map
        from plugin_registry import ResolutionResult, ResolvedPlugin
        (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {
            "draft": {"command": "x"}, "live": {"command": "y"}}}))
        rp = ResolvedPlugin(name="p", artifact_id=ARTIFACT, path=str(tmp_path),
                            version="1.0.0", manifest={"casa": {"protectedTools": [
                                "publish"]}})
        protected = protected_map(ResolutionResult(registry_valid=True, plugins=[rp]))
        coord, channel, _hook = self._env(monkeypatch)
        hook = _mk_hook(protected=protected, deps=AuthzDeps(
            channel=channel, grants=GrantStore(), challenges=coord, display_name="Ellen"))
        with _OriginCtx(_origin()):
            await _call(hook, tool_name="mcp__plugin_p_live__publish", tool_input={"id": "1"})
            await _settle()
        assert channel.posts[0][2].split("\n")[0] == (
            "🔐 Allow Ellen to use publish (p, live server)?")

    async def test_a_listing_that_does_not_land_in_time_leaves_the_card_unchecked(
            self, monkeypatch):
        import tool_descriptions
        tool_descriptions.bind_loop(asyncio.get_running_loop())

        async def slow():
            await asyncio.sleep(1)
            _list_schema(_SCHEMA)

        task = asyncio.ensure_future(slow())
        tool_descriptions._inflight[ARTIFACT] = task
        coord, channel, hook = self._env(monkeypatch)
        try:
            with _OriginCtx(_origin()):
                out = await _call(hook, tool_input=_TYPO)
                await _settle()
            assert _deny_reason(out) == _DENY_POSTED
            assert len(channel.posts) == 1 and _has_note(channel.posts[0][2])
            assert not task.done()               # shielded: the listing goes on
        finally:
            task.cancel()

    async def test_without_a_listed_schema_the_call_is_challenged_as_before(
            self, monkeypatch):
        coord, channel, hook = self._env(monkeypatch)
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input={"id": "INV-1", "amount": 10})
            await _settle()
        assert _deny_reason(out) == _DENY_POSTED
        assert len(channel.posts) == 1 and _has_note(channel.posts[0][2])

    async def test_a_schema_that_accepts_other_names_lets_them_through(self, monkeypatch):
        _list_schema(dict(_SCHEMA, additionalProperties=True))
        coord, channel, hook = self._env(monkeypatch)
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input=_TYPO)
            await _settle()
        assert _deny_reason(out) == _DENY_POSTED
        assert len(channel.posts) == 1 and not _has_note(channel.posts[0][2])

    async def test_declared_arguments_reach_the_challenge(self, monkeypatch):
        _list_schema(_SCHEMA)
        coord, channel, hook = self._env(monkeypatch)
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input={"id": "INV-1", "amount": 10})
            await _settle()
        assert _deny_reason(out) == _DENY_POSTED
        assert len(channel.posts) == 1 and not _has_note(channel.posts[0][2])


# ===========================================================================
# Unrenderable / oversized args
# ===========================================================================


class TestUnrenderable:
    async def test_unserializable_args_deny_without_challenge(self):
        channel = _FakeChannel()
        deps = AuthzDeps(channel=channel, grants=GrantStore(),
                         challenges=_ExplodingCoord())
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input={"bad": {1, 2, 3}})  # a set
        assert _deny_reason(out) == _DENY_UNRENDERABLE
        assert channel.posts == []  # no coordinator/keyboard touched

    async def test_args_too_large_refusal_denies_no_keyboard(self, monkeypatch):
        broker, coord, channel = _fresh_coord(monkeypatch)
        deps = AuthzDeps(channel=channel, grants=GrantStore(), challenges=coord)
        hook = _mk_hook(deps=deps)
        big = {"blob": "x" * 5000}  # rendered challenge exceeds the 3900 ceiling
        with _OriginCtx(_origin()):
            out = await _call(hook, tool_input=big)
        assert _deny_reason(out) == _DENY_UNRENDERABLE
        assert channel.posts == []  # refused before any post


# ===========================================================================
# settled_post outcomes (driven end-to-end through the real coordinator)
# ===========================================================================


class TestSettledPostOutcomes:
    async def test_delivery_failed_deny(self, monkeypatch):
        broker, coord, channel = _fresh_coord(monkeypatch)
        channel.post_raises = True  # the keyboard post fails
        deps = AuthzDeps(channel=channel, grants=GrantStore(), challenges=coord)
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_DELIVERY_FAILED

    async def test_inactive_timeout_while_posting_deny(self, monkeypatch):
        """The TTL fires while the post is still blocked in flight — even though
        the post then succeeds, the button is already expired (inactive)."""
        broker, coord, channel = _fresh_coord(monkeypatch, ttl=0.02)
        channel.post_gate = asyncio.Event()
        deps = AuthzDeps(channel=channel, grants=GrantStore(), challenges=coord)
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            task = asyncio.ensure_future(_call(hook))
            await asyncio.sleep(0)      # hook runs; post blocks on the gate
            await asyncio.sleep(0.05)   # the 0.02s TTL fires while blocked
            channel.post_gate.set()     # post now completes (returns a mid)
            out = await task
        assert _deny_reason(out) == _DENY_INACTIVE
        await _settle()
        assert len(channel.posts) == 1

    async def test_inactive_new_while_posting_deny(self, monkeypatch):
        """/new cancels the chat's authz scope while the post is in flight."""
        broker, coord, channel = _fresh_coord(monkeypatch)
        channel.post_gate = asyncio.Event()
        deps = AuthzDeps(channel=channel, grants=GrantStore(), challenges=coord)
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            task = asyncio.ensure_future(_call(hook))
            await asyncio.sleep(0)      # hook runs; post blocks
            broker.cancel_scope(namespace="resident_ask", scope="authz:111:42",
                                reason="new_session")
            channel.post_gate.set()
            out = await task
        assert _deny_reason(out) == _DENY_INACTIVE
        await _settle()


# ===========================================================================
# Fail-closed wrapper — injected failures per stage
# ===========================================================================


class _RaisingConsumeStore(GrantStore):
    def consume(self, key):
        raise RuntimeError("store boom")


class _RaisingCoord:
    def get_or_create(self, *a, **kw):
        raise RuntimeError("coordinator boom")


class _RaisingSettleHandle:
    created = True
    refused = None

    async def settled_post(self):
        raise RuntimeError("posting boom")


class _RaisingSettleCoord:
    def get_or_create(self, *a, **kw):
        return _RaisingSettleHandle()


class TestFailClosedWrapper:
    async def test_provenance_stage_raise_denies(self, monkeypatch):
        monkeypatch.setattr(
            provenance_mod, "turn_provenance",
            Mock(side_effect=RuntimeError("prov boom")))
        deps = AuthzDeps(channel=_FakeChannel(), grants=GrantStore(),
                         challenges=_ExplodingCoord())
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_INTERNAL

    async def test_store_stage_raise_denies(self):
        deps = AuthzDeps(channel=_FakeChannel(), grants=_RaisingConsumeStore(),
                         challenges=_ExplodingCoord())
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_INTERNAL

    async def test_canonicalization_stage_raise_denies(self, monkeypatch):
        # A NON-ValueError from canonicalization ⇒ the internal-error deny (a
        # ValueError is the semantic unrenderable deny, tested separately).
        monkeypatch.setattr(
            authz_grants, "canonical_args_json",
            Mock(side_effect=RuntimeError("canon boom")))
        deps = AuthzDeps(channel=_FakeChannel(), grants=GrantStore(),
                         challenges=_ExplodingCoord())
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_INTERNAL

    async def test_coordinator_stage_raise_denies(self):
        deps = AuthzDeps(channel=_FakeChannel(), grants=GrantStore(),
                         challenges=_RaisingCoord())
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_INTERNAL

    async def test_posting_stage_raise_denies(self):
        deps = AuthzDeps(channel=_FakeChannel(), grants=GrantStore(),
                         challenges=_RaisingSettleCoord())
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_INTERNAL

    async def test_deps_factory_raise_denies(self):
        def factory():
            raise RuntimeError("factory boom")

        hook = _mk_hook(deps_factory=factory)
        with _OriginCtx(_origin()):
            out = await _call(hook)
        assert _deny_reason(out) == _DENY_INTERNAL

    async def test_cancelled_error_propagates(self, monkeypatch):
        monkeypatch.setattr(
            provenance_mod, "turn_provenance",
            Mock(side_effect=asyncio.CancelledError()))
        deps = AuthzDeps(channel=_FakeChannel(), grants=GrantStore(),
                         challenges=_ExplodingCoord())
        hook = _mk_hook(deps=deps)
        with _OriginCtx(_origin()):
            with pytest.raises(asyncio.CancelledError):
                await _call(hook)


# ===========================================================================
# Wiring — residents AND specialists carry the appended matcher WITH the
# pre-existing settings guard intact; executors get NOTHING.
# ===========================================================================


def _authz_matcher(opts):
    for m in (opts.hooks or {}).get("PreToolUse", []):
        for h in getattr(m, "hooks", []):
            if getattr(h, "_casa_authz_role", None) is not None:
                return m, getattr(h, "_casa_authz_role")
    return None


def _authz_hook(opts):
    """The appended authz hook callable itself (carries ``_casa_authz_role``
    and ``_casa_authz_deps_factory`` markers)."""
    for m in (opts.hooks or {}).get("PreToolUse", []):
        for h in getattr(m, "hooks", []):
            if getattr(h, "_casa_authz_role", None) is not None:
                return h
    return None


def _has_settings_guard(opts):
    pre = (opts.hooks or {}).get("PreToolUse", [])
    return any(getattr(m, "matcher", None)
               == "Write|Edit|MultiEdit|NotebookEdit|Bash" for m in pre)


_PROTECTED_MANIFEST = {"casa": {"protectedTools": ["invoice_reset"]}}


class TestWiring:
    def test_resident_options_append_authz_matcher_guard_intact(self, tmp_path):
        from plugin_registry import reload_snapshot
        from plugin_fixtures import entry, mk_artifact, mk_registry
        # Import the resident-options test harness helpers.
        from test_agent_plugin_binding import _make_agent

        store = tmp_path / "store"
        e = entry("p", ["resident:assistant"])
        mk_artifact(store, "p", e["artifact_id"], mcp_servers={"p": {}},
                    extra_manifest=_PROTECTED_MANIFEST)
        reload_snapshot(registry_path=mk_registry(tmp_path, [e]),
                        store_root=store)
        a = _make_agent(tmp_path, role="assistant")

        async def run():
            return await a._build_options(
                channel="telegram", channel_key="k",
                resume_sid=None)

        opts = asyncio.run(run())
        found = _authz_matcher(opts)
        assert found is not None, "resident options missing the authz matcher"
        _matcher, role = found
        assert role == "assistant"
        assert _has_settings_guard(opts), "settings guard clobbered"

    def test_specialist_options_append_authz_matcher_guard_intact(
        self, tmp_path, monkeypatch,
    ):
        import plugin_registry
        from plugin_registry import reload_snapshot
        from plugin_fixtures import entry, mk_artifact, mk_registry
        from test_agent_plugin_binding import _spec_cfg

        store = tmp_path / "store"
        e = entry("p", ["specialist:finance"])
        mk_artifact(store, "p", e["artifact_id"], mcp_servers={"p": {}},
                    extra_manifest=_PROTECTED_MANIFEST)
        reload_snapshot(registry_path=mk_registry(tmp_path, [e]),
                        store_root=store)
        monkeypatch.setattr(tools_mod, "_mcp_registry", None, raising=False)
        resolution = plugin_registry.resolve_for("specialist:finance")

        opts = tools_mod._build_specialist_options(
            _spec_cfg("finance"), resolution=resolution)
        found = _authz_matcher(opts)
        assert found is not None, "specialist options missing the authz matcher"
        _matcher, role = found
        assert role == "finance"
        assert _has_settings_guard(opts), "settings guard clobbered"
        # artifact ids flow from protected_map, not an injected set.
        from plugin_grants import protected_map
        assert protected_map(resolution) == {
            "mcp__plugin_p_p__invoice_reset":
                {"artifact_id": e["artifact_id"], "summary": None, "plugin": "p",
                 "tool": "invoice_reset"}}

    def test_specialist_without_protected_tools_has_no_authz_matcher(
        self, tmp_path, monkeypatch,
    ):
        import plugin_registry
        from plugin_registry import reload_snapshot
        from plugin_fixtures import entry, mk_artifact, mk_registry
        from test_agent_plugin_binding import _spec_cfg

        store = tmp_path / "store"
        e = entry("p", ["specialist:finance"])
        mk_artifact(store, "p", e["artifact_id"], mcp_servers={"p": {}})  # none
        reload_snapshot(registry_path=mk_registry(tmp_path, [e]),
                        store_root=store)
        monkeypatch.setattr(tools_mod, "_mcp_registry", None, raising=False)
        resolution = plugin_registry.resolve_for("specialist:finance")

        opts = tools_mod._build_specialist_options(
            _spec_cfg("finance"), resolution=resolution)
        assert _authz_matcher(opts) is None
        assert _has_settings_guard(opts)  # guard still present

    def test_executor_options_have_no_authz_matcher(self, tmp_path, monkeypatch):
        """Since v0.351.0 the configurator (the only executor) is
        built through the specialist builder and loads no plugin — not even
        one assigned to ``executor:configurator`` — so it has no protected
        tool and no authz matcher."""
        import agent_loader
        from plugin_registry import reload_snapshot
        from plugin_fixtures import entry, mk_artifact, mk_registry

        store = tmp_path / "store"
        e = entry("p", ["executor:configurator"])
        mk_artifact(store, "p", e["artifact_id"], mcp_servers={"p": {}},
                    extra_manifest=_PROTECTED_MANIFEST)
        reload_snapshot(registry_path=mk_registry(tmp_path, [e]),
                        store_root=store)
        monkeypatch.setattr(tools_mod, "_mcp_registry", None, raising=False)
        monkeypatch.setattr(tools_mod, "_agent_registry", None, raising=False)

        opts = tools_mod._build_specialist_options(agent_loader.load_configurator())
        assert opts.plugins == []
        assert _authz_matcher(opts) is None  # executors get NOTHING


# ===========================================================================
# Display-name threading through BOTH AuthzDeps factory sites (W2). The factory
# reads the CURRENT loaded cfg.character.name at call time — never a boot-time
# snapshot — so the challenge/settlement can name the agent.
# ===========================================================================


class TestDisplayNameFactoryWiring:
    def test_resident_factory_threads_current_character_name(self, tmp_path):
        from plugin_registry import reload_snapshot
        from plugin_fixtures import entry, mk_artifact, mk_registry
        from test_agent_plugin_binding import _make_agent

        store = tmp_path / "store"
        e = entry("p", ["resident:assistant"])
        mk_artifact(store, "p", e["artifact_id"], mcp_servers={"p": {}},
                    extra_manifest=_PROTECTED_MANIFEST)
        reload_snapshot(registry_path=mk_registry(tmp_path, [e]),
                        store_root=store)
        a = _make_agent(tmp_path, role="assistant")
        a.config.character.name = "Alex"
        a._channel_manager.register(SimpleNamespace(name="telegram"))

        async def run():
            return await a._build_options(
                channel="telegram", channel_key="k",
                resume_sid=None)

        hook = _authz_hook(asyncio.run(run()))
        assert hook is not None
        deps = hook._casa_authz_deps_factory()
        assert deps is not None and deps.display_name == "Alex"

    def test_specialist_factory_threads_current_character_name(
        self, tmp_path, monkeypatch,
    ):
        import plugin_registry
        from plugin_registry import reload_snapshot
        from plugin_fixtures import entry, mk_artifact, mk_registry
        from test_agent_plugin_binding import _spec_cfg
        from channels import ChannelManager

        store = tmp_path / "store"
        e = entry("p", ["specialist:finance"])
        mk_artifact(store, "p", e["artifact_id"], mcp_servers={"p": {}},
                    extra_manifest=_PROTECTED_MANIFEST)
        reload_snapshot(registry_path=mk_registry(tmp_path, [e]),
                        store_root=store)
        monkeypatch.setattr(tools_mod, "_mcp_registry", None, raising=False)
        cm = ChannelManager()
        cm.register(SimpleNamespace(name="telegram"))
        monkeypatch.setattr(tools_mod, "_channel_manager", cm, raising=False)
        resolution = plugin_registry.resolve_for("specialist:finance")

        cfg = _spec_cfg("finance")
        cfg.character = SimpleNamespace(name="Alex")
        opts = tools_mod._build_specialist_options(cfg, resolution=resolution)
        hook = _authz_hook(opts)
        assert hook is not None
        deps = hook._casa_authz_deps_factory()
        assert deps is not None and deps.display_name == "Alex"

    def test_specialist_factory_without_character_degrades_not_raises(
        self, tmp_path, monkeypatch,
    ):
        """A specialist cfg lacking a ``character`` (defensive) yields
        display_name=None — the render-time guard then uses the role string;
        the factory must never raise."""
        import plugin_registry
        from plugin_registry import reload_snapshot
        from plugin_fixtures import entry, mk_artifact, mk_registry
        from test_agent_plugin_binding import _spec_cfg
        from channels import ChannelManager

        store = tmp_path / "store"
        e = entry("p", ["specialist:finance"])
        mk_artifact(store, "p", e["artifact_id"], mcp_servers={"p": {}},
                    extra_manifest=_PROTECTED_MANIFEST)
        reload_snapshot(registry_path=mk_registry(tmp_path, [e]),
                        store_root=store)
        monkeypatch.setattr(tools_mod, "_mcp_registry", None, raising=False)
        cm = ChannelManager()
        cm.register(SimpleNamespace(name="telegram"))
        monkeypatch.setattr(tools_mod, "_channel_manager", cm, raising=False)
        resolution = plugin_registry.resolve_for("specialist:finance")

        opts = tools_mod._build_specialist_options(
            _spec_cfg("finance"), resolution=resolution)  # no .character
        deps = _authz_hook(opts)._casa_authz_deps_factory()
        assert deps is not None and deps.display_name is None
