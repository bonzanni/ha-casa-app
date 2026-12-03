"""#494 — on-demand consent re-issue (`consent_reprompt`).

The committing consent surface is the server-posted DM keyboard; when it
expires or is missed, agents used to relay the question through an ask —
which accepts the tap, acks ✔, and commits NOTHING. These tests pin the
recovery mechanism shipped for that incident:

* ``consent_denials`` — commit-ordered latest-decision registry (Approve
  clears, Deny records, expiry writes nothing) for trigger and callback
  consents; an event consent's denial is stored with its acks instead;
* per-kind ``reprompt_pending`` — PROMPT-ONLY (no reconcile, no setup-round
  sealing/re-arming: the round-2 design wedge is pinned as a red case);
* ``plugin_setup_episodes.open_member_nonce`` — read-only nonce reuse;
* the refused-obligation re-arm at the synchronous approve commit;
* ``retire_for_removed`` — removal leaves no unsealable `pending` row;
* the ``consent_reprompt`` tool — delivery classified from
  ``ChallengeHandle.settled_post()``, never inferred from pending rows.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

import callback_reconcile as cr
import consent_denials
import plugin_setup_episodes as pse
from callback_acks import CallbackAckStore
from plugin_callbacks import ack_identity, declaration_digest


# ---------------------------------------------------------------------------
# fixtures / doubles (mirrors tests/test_callback_reconcile.py)
# ---------------------------------------------------------------------------


def _manifest(names):
    return {"name": "x", "casa": {"callbacks": [{"name": n} for n in names]}}


def _plugin(name="gmail", artifact_id="art-1", callbacks=("authorize",)):
    return SimpleNamespace(
        name=name, artifact_id=artifact_id,
        path=f"/store/{name}/{artifact_id}", version="1.0.0",
        manifest_name=name, manifest=_manifest(callbacks))


def _resolver(plugins, *, valid=True, issues=()):
    def resolve(target):
        return SimpleNamespace(registry_valid=valid, plugins=list(plugins),
                               issues=list(issues))
    return resolve


def _entries(*plugins, targets=("resident:assistant",)):
    rows = [{"name": p.name, "artifact_id": p.artifact_id,
             "targets": list(targets)} for p in plugins]
    return lambda: rows


def _identity(plugin="gmail", declared="authorize"):
    effective = f"plg-{plugin}--{declared}"
    return ack_identity(plugin, effective,
                        declaration_digest({"declared": declared,
                                            "effective": effective}))


class _FakeTelegram:
    chat_id = "100"
    bot_id = 111

    def __init__(self, *, deliver=True):
        self.posts = []
        self._deliver = deliver

    async def post_dm_keyboard(self, *, chat_id, request_id, text, options,
                               entities=None):
        if not self._deliver:
            return None
        self.posts.append((chat_id, request_id, text, tuple(options)))
        return 55

    async def edit_dm_message(self, chat_id, message_id, text, literal=False):
        return True


class _FakeChannelManager:
    """The ``"telegram"`` channel is a real transport with *telegram*
    registered as Casa's endpoint, bot 111."""

    def __init__(self, telegram=None):
        from _fixture_a import transport_for
        self._telegram = transport_for(telegram) if telegram is not None else None

    def get(self, name):
        return self._telegram if name == "telegram" else None


def _runtime(telegram):
    return SimpleNamespace(
        trigger_registry=SimpleNamespace(
            replace_callback_overlay=lambda o: None),
        role_configs={"assistant": SimpleNamespace(channels=["telegram"])},
        channel_manager=_FakeChannelManager(telegram))


@pytest.fixture(autouse=True)
def _clean_denials(monkeypatch):
    monkeypatch.setattr(consent_denials, "_denied", set())


@pytest.fixture(autouse=True)
def _fresh_challenge_state(monkeypatch):
    import authz_grants
    import verdict_broker
    monkeypatch.setattr(verdict_broker, "BROKER",
                        verdict_broker.VerdictBroker())
    monkeypatch.setattr(authz_grants, "CHALLENGES",
                        authz_grants.ChallengeCoordinator())


@pytest.fixture
def episodes_store(tmp_path, monkeypatch):
    monkeypatch.setattr(pse, "STORE_PATH", tmp_path / "episodes.json")
    monkeypatch.setattr(pse, "_worker_task", None)
    monkeypatch.setattr(pse, "_lock", asyncio.Lock())
    monkeypatch.setattr(pse, "_kick", asyncio.Event())
    monkeypatch.setattr(pse, "_resolve_registry_entry",
                        lambda plugin: {"artifact_id": "art-1"})
    return tmp_path / "episodes.json"


# ---------------------------------------------------------------------------
# consent_denials — commit-ordered latest decision
# ---------------------------------------------------------------------------


def test_denials_latest_decision_wins():
    k = consent_denials.key("callback", "abc")
    assert not consent_denials.denied(k)
    consent_denials.record(k)
    assert consent_denials.denied(k)
    consent_denials.clear(k)
    assert not consent_denials.denied(k)
    consent_denials.clear(k)              # idempotent


def test_denial_keys_are_kind_scoped():
    consent_denials.record(consent_denials.key("trigger", "abc"))
    assert not consent_denials.denied(consent_denials.key("callback", "abc"))


class _CaptureCoordinator:
    """Captures register_challenge kwargs without posting anything."""

    def __init__(self):
        self.calls = []

    def register_challenge(self, key, **kwargs):
        self.calls.append((key, kwargs))
        return SimpleNamespace(created=True, refused=None)


def _commit_hook_for_callback(coord_calls):
    (_key, kwargs), = coord_calls
    return kwargs["on_commit_sync"]


def test_callback_commit_hooks_write_the_registry(tmp_path, episodes_store):
    import callback_consent
    coord = _CaptureCoordinator()
    acks = CallbackAckStore(path=tmp_path / "acks.json")
    effective = "plg-gmail--authorize"
    digest = declaration_digest({"declared": "authorize",
                                 "effective": effective})
    callback_consent.prompt_callback_consent(
        coordinator=coord, channel=_FakeTelegram(), chat_id=100,
        operator_id=100, plugin="gmail", artifact_id="art-1",
        declared="authorize", effective=effective,
        declaration_digest=digest, acks=acks)
    hook = _commit_hook_for_callback(coord.calls)
    identity = ack_identity("gmail", effective, digest)
    k = consent_denials.key("callback", identity)

    hook(1, {})                                    # Deny
    assert consent_denials.denied(k)
    hook(0, {})                                    # Approve — latest wins
    assert not consent_denials.denied(k)
    assert acks.get(identity) is not None


def test_trigger_commit_hooks_write_the_registry(tmp_path, episodes_store):
    import trigger_consent
    from trigger_acks import TriggerAckStore
    import plugin_triggers

    coord = _CaptureCoordinator()
    t_acks = TriggerAckStore(path=tmp_path / "t.json")
    auth = {"mode": "none"}
    trigger_consent.prompt_trigger_consent(
        coordinator=coord, channel=_FakeTelegram(), chat_id=100,
        operator_id=100, plugin="gmail", artifact_id="art-1",
        effective="plg-gmail--hook", target="resident:assistant",
        auth=auth, acks=t_acks)
    t_ident = plugin_triggers.ack_identity(
        plugin="gmail", artifact_id="art-1", effective="plg-gmail--hook",
        target="resident:assistant", auth=auth)
    hook = _commit_hook_for_callback([coord.calls[0]])
    hook(1, {})
    assert consent_denials.denied(consent_denials.key("trigger", t_ident))
    hook(0, {})
    assert not consent_denials.denied(consent_denials.key("trigger", t_ident))


async def test_a_denied_event_consent_still_reads_denied_after_a_restart(
        tmp_path):
    """An event consent's Deny is stored with its acks, so the on-demand
    re-issue still skips it once Casa has restarted; an Approve clears it."""
    import event_consent
    import event_reconcile
    import plugin_events
    from event_acks import EventAckStore

    gmail = SimpleNamespace(
        name="gmail", artifact_id="art-g", manifest_name="gmail",
        manifest={"name": "gmail", "casa": {"emits": [{"name": "mail"}]}})
    fin = SimpleNamespace(
        name="fin", artifact_id="art-1", manifest_name="fin",
        manifest={"name": "fin", "casa": {"subscribes": [
            {"plugin": "gmail", "event": "mail"}]}})
    digest = plugin_events.subscribe_declaration_digest(
        {"plugin": "gmail", "event": "mail"})
    path = tmp_path / "e.json"
    coord = _CaptureCoordinator()
    event_consent.prompt_event_consent(
        coordinator=coord, channel=_FakeTelegram(), chat_id=100,
        operator_id=100, subscriber="fin", artifact_id="art-1",
        emitter="gmail", event="mail", digest=digest,
        targets=["resident:assistant"], acks=EventAckStore(path=path))
    hook = _commit_hook_for_callback(coord.calls)

    async def reprompt():
        """A reprompt by a Casa that has just started: the store is read
        again from its file and the in-process denial registry is empty."""
        consent_denials._denied.clear()
        telegram, report = _FakeTelegram(), []
        await event_reconcile.reprompt_pending(
            _runtime(telegram), report=report, acks=EventAckStore(path=path),
            resolver=_resolver([gmail, fin]), entries=_entries(gmail, fin))
        await _drain()
        return telegram.posts, report

    hook(1, {})                                    # Deny
    posts, report = await reprompt()
    assert posts == []
    assert report == [{"kind": "event", "plugin": "fin",
                       "name": "gmail:mail", "status": "denied"}]

    hook(0, {})                                    # Approve — latest wins
    posts, report = await reprompt()
    assert posts == [] and report == []            # approved: nothing pending


# ---------------------------------------------------------------------------
# plugin_setup_episodes — read-only nonce + refused re-arm + removal retire
# ---------------------------------------------------------------------------


def test_open_member_nonce_reads_only_open_members(episodes_store):
    nonces = pse.open_round(plugin="gmail", artifact_id="art-1",
                            identities=["i1"], verdict=True)
    assert pse.open_member_nonce("gmail", "i1") == nonces["i1"]
    assert pse.open_member_nonce("gmail", "i2") == ""
    assert pse.open_member_nonce("ghost", "i1") == ""
    before = json.loads(episodes_store.read_text())
    pse.open_member_nonce("gmail", "i1")
    assert json.loads(episodes_store.read_text()) == before   # read-only


def test_refused_obligation_rearms_on_sync_approval(episodes_store):
    assert pse.ensure_obligation(plugin="gmail", artifact_id="art-1")
    pse.open_round(plugin="gmail", artifact_id="art-1", identities=["i1"],
                   verdict=True)
    # Expiry path: the member denies with its own nonce → obligation refused.
    data = pse._load()
    data["rounds"]["gmail"]["members"]["i1"]["state"] = "denied"
    released, _ = pse._settle_locked(data, "gmail")
    pse._save(data)
    assert not released
    row = pse._row_for(pse._load(), "gmail")
    assert row["status"] == "refused"

    # The #494 recovery: an on-demand keyboard's Approve commits — the SAME
    # yield-free step re-arms the refused obligation.
    pse.record_approval_sync(plugin="gmail", artifact_id="art-1",
                             identity="i1", gen="1")
    row = pse._row_for(pse._load(), "gmail")
    assert row["status"] == "pending"
    assert row["gate"] == "awaiting_verdict"
    assert int(row["gen"]) == 1


def test_rearm_declines_when_plugin_does_not_resolve(episodes_store,
                                                     monkeypatch):
    assert pse.ensure_obligation(plugin="gmail", artifact_id="art-1")
    data = pse._load()
    pse._row_for(data, "gmail").update({"status": "refused"})
    pse._save(data)
    monkeypatch.setattr(pse, "_resolve_registry_entry", lambda plugin: None)
    pse.record_approval_sync(plugin="gmail", artifact_id="art-1",
                             identity="i1", gen="1")
    assert pse._row_for(pse._load(), "gmail")["status"] == "refused"


def test_rearm_is_narrow_refused_only(episodes_store):
    assert pse.ensure_obligation(plugin="gmail", artifact_id="art-1")
    data = pse._load()
    pse._row_for(data, "gmail").update({"status": "failed"})
    pse._save(data)
    pse.record_approval_sync(plugin="gmail", artifact_id="art-1",
                             identity="i1", gen="1")
    assert pse._row_for(pse._load(), "gmail")["status"] == "failed"


def test_retire_for_removed_stales_row_and_drops_round(episodes_store):
    assert pse.ensure_obligation(plugin="gmail", artifact_id="art-1")
    pse.open_round(plugin="gmail", artifact_id="art-1", identities=["i1"],
                   verdict=True)
    pse.retire_for_removed("gmail")
    data = pse._load()
    row = pse._row_for(data, "gmail")
    assert row["status"] == "stale"          # decays out of health
    assert row["last_error"] == "plugin removed"
    assert "gmail" not in data["rounds"]


# ---------------------------------------------------------------------------
# callback reprompt_pending — prompt-only, denial-aware, ack-rechecked
# ---------------------------------------------------------------------------


async def _drain():
    for _ in range(8):
        await asyncio.sleep(0)


async def test_reprompt_posts_committing_keyboard_with_open_nonce(
        tmp_path, episodes_store, monkeypatch):
    """The #494 recovery: an expired consent DM is re-postable on demand,
    threading the SEALED member's nonce (read-only) into the new keyboard."""
    import callback_consent
    captured = {}
    real_prompt = callback_consent.prompt_callback_consent

    def spy(**kwargs):
        captured.update(kwargs)
        return real_prompt(**kwargs)

    monkeypatch.setattr(callback_consent, "prompt_callback_consent", spy)
    nonces = pse.open_round(plugin="gmail", artifact_id="art-1",
                            identities=[_identity()], verdict=True)
    telegram = _FakeTelegram()
    acks = CallbackAckStore(path=tmp_path / "acks.json")
    p = _plugin()
    report = []
    store_before = episodes_store.read_bytes()
    await cr.reprompt_pending(_runtime(telegram), report=report, acks=acks,
                              resolver=_resolver([p]), entries=_entries(p))
    await _drain()
    assert len(telegram.posts) == 1
    assert captured["setup_nonce"] == nonces[_identity()]
    (row,) = report
    assert row["kind"] == "callback" and row["plugin"] == "gmail"
    assert await row["handle"].settled_post() == "posted"
    # PROMPT-ONLY: the setup-round store is byte-identical (the round-2
    # design wedge — resealing/re-arming from the on-demand path — pinned).
    assert episodes_store.read_bytes() == store_before


async def test_reprompt_skips_denied_identity(tmp_path, episodes_store):
    telegram = _FakeTelegram()
    acks = CallbackAckStore(path=tmp_path / "acks.json")
    consent_denials.record(consent_denials.key("callback", _identity()))
    p = _plugin()
    report = []
    await cr.reprompt_pending(_runtime(telegram), report=report, acks=acks,
                              resolver=_resolver([p]), entries=_entries(p))
    await _drain()
    assert telegram.posts == []
    assert report == [{"kind": "callback", "plugin": "gmail",
                       "name": "plg-gmail--authorize", "status": "denied"}]


async def test_reprompt_fires_again_after_approve_clears_denial(
        tmp_path, episodes_store):
    """Deny → (mutation-fired keyboard) Approve → the registry is cleared, so
    a later reprompt may fire again for a NEW pending consent."""
    k = consent_denials.key("callback", _identity())
    consent_denials.record(k)
    consent_denials.clear(k)               # the approve commit step clears
    telegram = _FakeTelegram()
    acks = CallbackAckStore(path=tmp_path / "acks.json")
    p = _plugin()
    report = []
    await cr.reprompt_pending(_runtime(telegram), report=report, acks=acks,
                              resolver=_resolver([p]), entries=_entries(p))
    await _drain()
    assert len(telegram.posts) == 1


async def test_reprompt_rereads_ack_store_before_registering(
        tmp_path, episodes_store, monkeypatch):
    """Design r3 (Sol): a concurrent Approve landing during the compute must
    not earn a fresh keyboard — the ack store is re-read synchronously."""
    telegram = _FakeTelegram()
    acks = CallbackAckStore(path=tmp_path / "acks.json")
    p = _plugin()
    real_compute = cr.compute_desired

    def racing_compute(**kwargs):
        desired = real_compute(**kwargs)
        # The operator taps Approve while the compute runs.
        effective = "plg-gmail--authorize"
        digest = declaration_digest({"declared": "authorize",
                                     "effective": effective})
        acks.record(plugin="gmail", effective=effective,
                    declaration_digest=digest)
        return desired

    monkeypatch.setattr(cr, "compute_desired", racing_compute)
    report = []
    await cr.reprompt_pending(_runtime(telegram), report=report, acks=acks,
                              resolver=_resolver([p]), entries=_entries(p))
    await _drain()
    assert telegram.posts == []
    assert report == [{"kind": "callback", "plugin": "gmail",
                       "name": "plg-gmail--authorize",
                       "status": "already_acked"}]


async def test_reprompt_no_channel_is_a_noop(tmp_path, episodes_store):
    acks = CallbackAckStore(path=tmp_path / "acks.json")
    report = []
    await cr.reprompt_pending(
        SimpleNamespace(role_configs={}, channel_manager=None,
                        trigger_registry=object()),
        report=report, acks=acks, resolver=_resolver([_plugin()]),
        entries=_entries(_plugin()))
    assert report == []


# ---------------------------------------------------------------------------
# the consent_reprompt tool — delivery-truth classification
# ---------------------------------------------------------------------------


def _tool_env(monkeypatch, telegram, *, runtime="auto"):
    import agent as agent_mod
    import tools
    if runtime == "auto":
        runtime = _runtime(telegram)
    monkeypatch.setattr(agent_mod, "active_runtime", runtime, raising=False)
    monkeypatch.setattr(tools, "_regenerate_plugin_health", lambda x: None)
    return tools


def _handle(settled, created=True, refused=None):
    async def settled_post():
        return settled
    return SimpleNamespace(created=created, refused=refused,
                           settled_post=settled_post)


def _patch_kind(monkeypatch, mod_name, rows):
    import importlib
    mod = importlib.import_module(mod_name)

    async def fake(runtime, *, report, **kwargs):
        report.extend(rows)

    monkeypatch.setattr(mod, "reprompt_pending", fake)


async def _run_tool(tools):
    res = await tools.consent_reprompt.handler({})
    return json.loads(res["content"][0]["text"])


async def test_tool_reports_posted_from_settled_outcome(monkeypatch):
    tools = _tool_env(monkeypatch, _FakeTelegram())
    _patch_kind(monkeypatch, "trigger_reconcile", [])
    _patch_kind(monkeypatch, "callback_reconcile", [
        {"kind": "callback", "plugin": "gmail", "name": "x",
         "handle": _handle("posted")}])
    _patch_kind(monkeypatch, "event_reconcile", [])
    payload = await _run_tool(tools)
    assert payload["ok"] is True
    assert payload["reprompted"] == 1
    assert payload["rows"][0]["status"] == "posted"


async def test_tool_deduped_live_keyboard_is_not_claimed_reposted(monkeypatch):
    tools = _tool_env(monkeypatch, _FakeTelegram())
    _patch_kind(monkeypatch, "trigger_reconcile", [])
    _patch_kind(monkeypatch, "callback_reconcile", [
        {"kind": "callback", "plugin": "gmail", "name": "x",
         "handle": _handle("posted", created=False)}])
    _patch_kind(monkeypatch, "event_reconcile", [])
    payload = await _run_tool(tools)
    assert payload["ok"] is True
    assert payload["reprompted"] == 0
    assert payload["rows"][0]["status"] == "already_pending"


async def test_tool_delivery_failure_is_loud(monkeypatch):
    """Design r1 (Sol+Terra): pending rows are NOT delivery — when every
    needed keyboard failed to post, the tool fails typed, never ok:true."""
    tools = _tool_env(monkeypatch, _FakeTelegram())
    _patch_kind(monkeypatch, "trigger_reconcile", [])
    _patch_kind(monkeypatch, "callback_reconcile", [
        {"kind": "callback", "plugin": "gmail", "name": "x",
         "handle": _handle("delivery_failed")}])
    _patch_kind(monkeypatch, "event_reconcile", [])
    payload = await _run_tool(tools)
    assert payload["ok"] is False
    assert payload["kind"] == "delivery_failed"
    assert payload["rows"][0]["status"] == "delivery_failed"


async def test_tool_deduped_handle_delivery_failure_still_fails(monkeypatch):
    """Design r3 (Sol): created=False must not short-circuit classification —
    a deduped handle whose shared driver failed is a delivery failure."""
    tools = _tool_env(monkeypatch, _FakeTelegram())
    _patch_kind(monkeypatch, "trigger_reconcile", [])
    _patch_kind(monkeypatch, "callback_reconcile", [
        {"kind": "callback", "plugin": "gmail", "name": "x",
         "handle": _handle("delivery_failed", created=False)}])
    _patch_kind(monkeypatch, "event_reconcile", [])
    payload = await _run_tool(tools)
    assert payload["ok"] is False
    assert payload["kind"] == "delivery_failed"


async def test_tool_denied_rows_reported_not_reposted(monkeypatch):
    tools = _tool_env(monkeypatch, _FakeTelegram())
    _patch_kind(monkeypatch, "trigger_reconcile", [
        {"kind": "trigger", "plugin": "gmail", "name": "x",
         "status": "denied"}])
    _patch_kind(monkeypatch, "callback_reconcile", [])
    _patch_kind(monkeypatch, "event_reconcile", [])
    payload = await _run_tool(tools)
    assert payload["ok"] is True
    assert payload["reprompted"] == 0
    assert payload["rows"][0]["status"] == "denied"
    assert "DENIED" in payload["message"]


async def test_tool_nothing_pending(monkeypatch):
    tools = _tool_env(monkeypatch, _FakeTelegram())
    for m in ("trigger_reconcile", "callback_reconcile", "event_reconcile"):
        _patch_kind(monkeypatch, m, [])
    payload = await _run_tool(tools)
    assert payload["ok"] is True
    assert payload["reprompted"] == 0
    assert payload["rows"] == []


async def test_tool_reports_live_specialist_consent(monkeypatch, tmp_path):
    """#1164 red case: a live specialist install/upgrade keyboard is not
    "no consent is pending" — the tool names its kind and how it is
    re-asked, and posts, re-issues and resolves nothing."""
    import approval_records
    import authz_grants
    import tools as tools_mod
    from approval_values import NO_SETTINGS, specialist_identity, use_tmp_approval_store
    from specialist_install_consent import prompt_specialist_install_consent

    use_tmp_approval_store(monkeypatch, tmp_path)
    telegram = _FakeTelegram()
    tools = _tool_env(monkeypatch, telegram)
    for mod in ("trigger_reconcile", "callback_reconcile", "event_reconcile"):
        _patch_kind(monkeypatch, mod, [])

    inspection = SimpleNamespace(
        component_id="example", version="1.0.0", slug="example",
        root_digest="root", receipt_digest="",
        component_checksum="component", mission="Example",
        default_persona_ref="default",
        dependencies=(), plugin_resolutions=(),
    )

    def unexpected_record(**kwargs):
        raise AssertionError("consent_reprompt must not commit consent")

    async with tools_mod._plugin_tools_guard():
        record, _, _ = approval_records.request(
            "specialist_install", "example:example",
            specialist_identity(inspection, values=NO_SETTINGS), NO_SETTINGS)
    handle = prompt_specialist_install_consent(
        coordinator=authz_grants.CHALLENGES,
        channel=telegram, chat_id=100, operator_id=100,
        record=record, inspection_facts=inspection, continuation="carry on",
        acks=SimpleNamespace(record=unexpected_record),
    )
    challenge = handle._challenge
    try:
        assert await asyncio.wait_for(handle.settled_post(), 5) == "posted"
        assert len(telegram.posts) == 1
        assert challenge.req.meta["kind"] == "specialist_install_consent"
        assert not challenge.req._future.done()

        payload = await asyncio.wait_for(_run_tool(tools), 5)

        assert set(payload) == {"ok", "reprompted", "rows", "message"}
        assert payload["ok"] is True
        assert payload["reprompted"] == 0
        assert payload["rows"] == []
        assert len(telegram.posts) == 1
        assert not challenge.req._future.done()

        assert payload["message"] != (
            "no consent is pending — nothing to re-issue"
        )
        assert "specialist install/upgrade consent" in payload["message"]
        assert "specialist_install_request_approval" in payload["message"]
    finally:
        challenge.broker.cancel(
            namespace="resident_ask",
            scope=challenge.scope,
            request_id=challenge.rid,
            reason="test_cleanup",
        )
        await asyncio.wait_for(challenge.driver, 5)
        await asyncio.wait_for(challenge.broker.drain_hooks(), 5)



_NOTHING = "no consent is pending — nothing to re-issue"


def _open_challenge(channel, kind, *, key=None, chat_id=100, operator_id=100,
                    meta_extra=None, text="challenge"):
    import authz_grants
    return authz_grants.CHALLENGES.register_challenge(
        key or ("t1164", kind, chat_id, operator_id), bot_id=111, chat_id=chat_id,
        operator_id=operator_id, channel=channel, challenge_text=text,
        kind=kind, meta_extra=meta_extra)


async def _close(*handles):
    for h in handles:
        ch = h._challenge
        ch.broker.cancel(namespace="resident_ask", scope=ch.scope,
                         request_id=ch.rid, reason="test_cleanup")
        await asyncio.wait_for(ch.driver, 5)
        await asyncio.wait_for(ch.broker.drain_hooks(), 5)


async def test_tool_nothing_live_message_unchanged(monkeypatch):
    """#1164 companion: with no keyboard open of any kind the answer is the
    unchanged literal."""
    telegram = _FakeTelegram()
    tools = _tool_env(monkeypatch, telegram)
    for m in ("trigger_reconcile", "callback_reconcile", "event_reconcile"):
        _patch_kind(monkeypatch, m, [])
    payload = await _run_tool(tools)
    assert payload == {"ok": True, "reprompted": 0, "rows": [],
                       "message": _NOTHING}
    assert telegram.posts == []


@pytest.mark.parametrize("kind, needle", [
    ("persona_install_consent", "persona_install_inspect"),
    ("plugin_erase_choice", "called without erase_data"),
    ("authz", "an authorization request"),
    ("future_kind", "a future_kind keyboard"),
])
async def test_tool_names_every_other_live_kind(monkeypatch, kind, needle):
    """#1164: the rule is general over the coordinator's kinds, an unknown
    one included; nothing is posted or resolved by the call."""
    telegram = _FakeTelegram()
    tools = _tool_env(monkeypatch, telegram)
    for m in ("trigger_reconcile", "callback_reconcile", "event_reconcile"):
        _patch_kind(monkeypatch, m, [])
    h = _open_challenge(telegram, kind)
    try:
        assert await h.settled_post() == "posted"
        payload = await _run_tool(tools)
        assert payload["ok"] is True and payload["reprompted"] == 0
        assert payload["rows"] == []
        assert payload["message"].startswith(
            "no plugin consent needed re-issuing; still open")
        assert payload["message"].count(needle) == 1
        assert len(telegram.posts) == 1
        assert not h._challenge.req._future.done()
    finally:
        await _close(h)


async def test_tool_authz_discloses_only_existence(monkeypatch):
    """#1164 privilege bar: a live authorization request is named by its
    existence alone — no tool, argument, requester or count."""
    telegram = _FakeTelegram()
    tools = _tool_env(monkeypatch, telegram)
    for m in ("trigger_reconcile", "callback_reconcile", "event_reconcile"):
        _patch_kind(monkeypatch, m, [])
    sentinels = ("SENTINEL_TOOL_9f2", "SENTINEL_ARG_77c", "SENTINEL_ROLE_c41")
    meta = {"tool_name": sentinels[0], "canonical_json": sentinels[1],
            "target_role": sentinels[2]}
    hs = [_open_challenge(telegram, "authz", key=("t1164", n),
                          meta_extra=meta, text=" ".join(sentinels))
          for n in range(2)]
    try:
        for h in hs:
            assert await h.settled_post() == "posted"
        raw = json.dumps(await _run_tool(tools))
        for s in sentinels:
            assert raw.count(s) == 0
        assert raw.count("an authorization request") == 1
    finally:
        await _close(*hs)


async def test_tool_live_plugin_kind_reported_unless_a_row_shows_it(
        monkeypatch):
    """#1164 seam: a DENIED consent's keyboard re-asked by the lifecycle is
    live but reported `denied`, so it is named; a kind a posted or
    already_pending row shows is not named twice."""
    telegram = _FakeTelegram()
    tools = _tool_env(monkeypatch, telegram)
    _patch_kind(monkeypatch, "trigger_reconcile", [
        {"kind": "trigger", "plugin": "gmail", "name": "t",
         "handle": _handle("posted", created=False)}])
    _patch_kind(monkeypatch, "callback_reconcile", [
        {"kind": "callback", "plugin": "gmail", "name": "x",
         "status": "denied"}])
    _patch_kind(monkeypatch, "event_reconcile", [])
    hs = [_open_challenge(telegram, "callback_consent"),
          _open_challenge(telegram, "trigger_consent")]
    try:
        for h in hs:
            assert await h.settled_post() == "posted"
        payload = await _run_tool(tools)
        msg = payload["message"]
        assert payload["ok"] is True
        assert msg.startswith("a consent keyboard is already open")
        assert msg.count("DENIED") == 1
        assert msg.count("a plugin callback consent") == 1
        assert msg.count("trigger consent") == 0
    finally:
        await _close(*hs)


async def test_live_kinds_reads_the_request_and_the_operator():
    """#1164: liveness is the unresolved REQUEST, not `_entries` membership
    (an entry outlives its request until both latches land), filtered to
    the operator's DM chat and id."""
    import authz_grants
    gate = asyncio.Event()

    class _SlowPost(_FakeTelegram):
        async def post_dm_keyboard(self, **kw):
            await gate.wait()
            return await super().post_dm_keyboard(**kw)

    slow = _SlowPost()
    tg = _FakeTelegram()
    settled = _open_challenge(slow, "authz", key="settled")
    pending = _open_challenge(slow, "persona_install_consent", key="pending")
    other_chat = _open_challenge(tg, "plugin_erase_choice", key="oc",
                                 chat_id=200, operator_id=100)
    other_op = _open_challenge(tg, "trigger_consent", key="oo",
                               chat_id=100, operator_id=300)
    co = authz_grants.CHALLENGES
    try:
        await asyncio.sleep(0)
        ch = settled._challenge
        ch.broker.cancel(namespace="resident_ask", scope=ch.scope,
                         request_id=ch.rid, reason="test")
        assert "settled" in co._entries          # second latch not landed
        assert co.live_kinds(chat_id=100, operator_id=100) == [
            "persona_install_consent"]           # in flight, not posted
        assert co.live_kinds(chat_id=200, operator_id=100) == [
            "plugin_erase_choice"]
        assert co.live_kinds(chat_id=100, operator_id=300) == [
            "trigger_consent"]
    finally:
        gate.set()
        await _close(pending, other_chat, other_op)
        await asyncio.wait_for(settled._challenge.driver, 5)


async def test_tool_runtime_unavailable(monkeypatch):
    tools = _tool_env(monkeypatch, None, runtime=None)
    payload = await _run_tool(tools)
    assert payload == {"ok": False, "kind": "runtime_unavailable",
                       "message": "runtime not ready"}


async def test_tool_dm_unreachable_posts_nothing(monkeypatch):
    called = []

    class _NoDM:
        chat_id = "-100"          # group chat — operator_identity → None

    tools = _tool_env(monkeypatch, _NoDM())
    import callback_reconcile

    async def marker(runtime, *, report, **kwargs):
        called.append(True)

    monkeypatch.setattr(callback_reconcile, "reprompt_pending", marker)
    payload = await _run_tool(tools)
    assert payload["ok"] is False
    assert payload["kind"] == "dm_unreachable"
    assert called == []


# ---------------------------------------------------------------------------
# diff-gate round 1 fixes (Sol/Terra)
# ---------------------------------------------------------------------------


def test_rearm_runs_before_ack_persist(tmp_path, episodes_store, monkeypatch):
    """Sol diff r1 S2: the re-arm and the ack live in different files, so
    their ORDER is the crash contract — re-arm first. A crash after the
    re-arm but before the ack leaves the consent pending (re-prompted later);
    the reverse order left an approved consent's obligation refused forever."""
    import callback_consent
    coord = _CaptureCoordinator()
    seq = []
    monkeypatch.setattr(pse, "rearm_refused_sync",
                        lambda **kw: (seq.append("rearm"), True)[1])

    class _SeqAcks:
        def record(self, **kw):
            seq.append("ack")
            return {"gen": 1}

        def get(self, identity):
            return {"gen": 1}

    effective = "plg-gmail--authorize"
    digest = declaration_digest({"declared": "authorize",
                                 "effective": effective})
    callback_consent.prompt_callback_consent(
        coordinator=coord, channel=_FakeTelegram(), chat_id=100,
        operator_id=100, plugin="gmail", artifact_id="art-1",
        declared="authorize", effective=effective,
        declaration_digest=digest, acks=_SeqAcks())
    hook = _commit_hook_for_callback(coord.calls)
    hook(0, {})
    assert seq[:2] == ["rearm", "ack"]


def test_trigger_rearm_runs_before_ack_persist(tmp_path, episodes_store,
                                               monkeypatch):
    import trigger_consent
    coord = _CaptureCoordinator()
    seq = []
    monkeypatch.setattr(pse, "rearm_refused_sync",
                        lambda **kw: (seq.append("rearm"), True)[1])

    class _SeqAcks:
        def record(self, **kw):
            seq.append("ack")

        def get(self, identity):
            return {"gen": 1}

    trigger_consent.prompt_trigger_consent(
        coordinator=coord, channel=_FakeTelegram(), chat_id=100,
        operator_id=100, plugin="gmail", artifact_id="art-1",
        effective="plg-gmail--hook", target="resident:assistant",
        auth={"mode": "none"}, acks=_SeqAcks())
    hook = _commit_hook_for_callback(coord.calls)
    hook(0, {})
    assert seq[:2] == ["rearm", "ack"]


def test_failed_required_rearm_aborts_the_commit(tmp_path, episodes_store,
                                                 monkeypatch):
    """Sol diff r2: a REQUIRED re-arm whose save fails must abort the commit
    BEFORE the ack write — recording the ack anyway recreates the no-exit
    refused-forever window. The raise lands in the coordinator's documented
    swallow; `acked` stays absent, so the finish hook shows internal-error."""
    import callback_consent
    # A refused row makes the re-arm REQUIRED; the failing save fails it.
    assert pse.ensure_obligation(plugin="gmail", artifact_id="art-1")
    data = pse._load()
    pse._row_for(data, "gmail").update({"status": "refused"})
    pse._save(data)
    monkeypatch.setattr(pse, "_save",
                        lambda d: (_ for _ in ()).throw(OSError("disk")))
    assert pse.rearm_refused_sync(plugin="gmail", artifact_id="art-1") is False

    coord = _CaptureCoordinator()
    acks = CallbackAckStore(path=tmp_path / "acks.json")
    effective = "plg-gmail--authorize"
    digest = declaration_digest({"declared": "authorize",
                                 "effective": effective})
    callback_consent.prompt_callback_consent(
        coordinator=coord, channel=_FakeTelegram(), chat_id=100,
        operator_id=100, plugin="gmail", artifact_id="art-1",
        declared="authorize", effective=effective,
        declaration_digest=digest, acks=acks)
    hook = _commit_hook_for_callback(coord.calls)
    meta = {}
    with pytest.raises(RuntimeError):
        hook(0, meta)
    assert "acked" not in meta
    assert acks.get(ack_identity("gmail", effective, digest)) is None


def test_failed_required_rearm_aborts_the_trigger_commit(
        tmp_path, episodes_store, monkeypatch):
    """Terra diff r3: the trigger hook carries the identical guard — pin it
    independently so a trigger-side revert cannot hide behind the callback
    test."""
    import trigger_consent
    from trigger_acks import TriggerAckStore
    import plugin_triggers
    assert pse.ensure_obligation(plugin="gmail", artifact_id="art-1")
    data = pse._load()
    pse._row_for(data, "gmail").update({"status": "refused"})
    pse._save(data)
    monkeypatch.setattr(pse, "_save",
                        lambda d: (_ for _ in ()).throw(OSError("disk")))

    coord = _CaptureCoordinator()
    acks = TriggerAckStore(path=tmp_path / "t.json")
    auth = {"mode": "none"}
    trigger_consent.prompt_trigger_consent(
        coordinator=coord, channel=_FakeTelegram(), chat_id=100,
        operator_id=100, plugin="gmail", artifact_id="art-1",
        effective="plg-gmail--hook", target="resident:assistant",
        auth=auth, acks=acks)
    hook = _commit_hook_for_callback(coord.calls)
    meta = {}
    with pytest.raises(RuntimeError):
        hook(0, meta)
    assert "acked" not in meta
    ident = plugin_triggers.ack_identity(
        plugin="gmail", artifact_id="art-1", effective="plg-gmail--hook",
        target="resident:assistant", auth=auth)
    assert acks.get(ident) is None


def test_rearm_refused_sync_rearms_durably(episodes_store):
    assert pse.ensure_obligation(plugin="gmail", artifact_id="art-1")
    data = pse._load()
    pse._row_for(data, "gmail").update({"status": "refused"})
    pse._save(data)
    pse.rearm_refused_sync(plugin="gmail", artifact_id="art-1")
    row = pse._row_for(pse._load(), "gmail")
    assert row["status"] == "pending" and row["gate"] == "awaiting_verdict"


async def test_plugin_remove_retires_setup_obligation_on_the_loop(
        episodes_store, monkeypatch):
    """Sol diff r1 S1: the retire must run SYNCHRONOUSLY on the event loop —
    a threaded retire can interleave a loop-confined feed's load/save and be
    overwritten by its stale `pending` snapshot."""
    import tools
    seen = {}

    def spying_retire(plugin):
        # get_running_loop() raises in a to_thread worker — this is the pin.
        asyncio.get_running_loop()
        seen["plugin"] = plugin

    monkeypatch.setattr(pse, "retire_for_removed", spying_retire)
    monkeypatch.setattr(
        tools, "_plugin_remove_sync",
        lambda name: {"ok": True, "name": name, "artifact_id": "art-1",
                      "targets": []})
    monkeypatch.setattr(tools, "_invalidate_lifecycle",
                        lambda **kw: None)

    async def fake_seq(name, targets, expect):
        return {}

    async def fake_remove_cbs(name):
        return None

    monkeypatch.setattr(tools, "_reload_and_verify_targets", fake_seq)
    monkeypatch.setattr(tools, "_remove_plugin_callbacks", fake_remove_cbs)
    res = await tools.plugin_remove.handler({"name": "gmail"})
    payload = json.loads(res["content"][0]["text"])
    assert payload["ok"] is True
    assert seen == {"plugin": "gmail"}


async def test_reprompt_compute_failure_is_a_visible_error_row(
        tmp_path, episodes_store, monkeypatch):
    """Sol/Terra diff r1: a compute failure must never read as "nothing
    pending" — it appends an error row the tool turns into a typed failure."""
    def boom(**kwargs):
        raise RuntimeError("synthetic compute failure")

    monkeypatch.setattr(cr, "compute_desired", boom)
    acks = CallbackAckStore(path=tmp_path / "acks.json")
    report = []
    await cr.reprompt_pending(_runtime(_FakeTelegram()), report=report,
                              acks=acks)
    assert report == [{"kind": "callback", "plugin": "", "name": "",
                       "status": "error"}]


async def test_tool_error_row_yields_typed_failure(monkeypatch):
    tools = _tool_env(monkeypatch, _FakeTelegram())
    _patch_kind(monkeypatch, "trigger_reconcile", [
        {"kind": "trigger", "plugin": "", "name": "", "status": "error"}])
    _patch_kind(monkeypatch, "callback_reconcile", [
        {"kind": "callback", "plugin": "gmail", "name": "x",
         "handle": _handle("posted")}])
    _patch_kind(monkeypatch, "event_reconcile", [])
    payload = await _run_tool(tools)
    assert payload["ok"] is False
    assert payload["kind"] == "reprompt_failed"
    # The kind that DID post still reports it in rows — nothing hidden.
    assert {"kind": "callback", "plugin": "gmail", "name": "x",
            "status": "posted"} in payload["rows"]


async def test_tool_kind_raise_yields_typed_failure(monkeypatch):
    tools = _tool_env(monkeypatch, _FakeTelegram())
    import importlib
    mod = importlib.import_module("trigger_reconcile")

    async def boom(runtime, *, report, **kwargs):
        raise RuntimeError("synthetic kind failure")

    monkeypatch.setattr(mod, "reprompt_pending", boom)
    _patch_kind(monkeypatch, "callback_reconcile", [])
    _patch_kind(monkeypatch, "event_reconcile", [])
    payload = await _run_tool(tools)
    assert payload["ok"] is False
    assert payload["kind"] == "reprompt_failed"


def test_tool_registered_and_granted():
    import tools
    names = {t.name for t in tools.CASA_TOOLS}
    assert "consent_reprompt" in names


async def test_plugin_remove_retires_before_its_first_await(
        episodes_store, monkeypatch):
    """#928: the whole durable settlement runs before the removal reaches the
    RELOAD. The registry write is already committed when the sync core
    returns; a cancellation anywhere in the reload used to leave the entry
    gone and the row untouched — no `stale` conversion (the #494 window,
    reopened) and no removal stamp. Reproduced: the reload raises
    CancelledError, the tool call is cancelled, and the row is still retired
    and stamped — and the callback teardown, which now precedes the reload,
    has already run."""
    import tools
    assert pse.ensure_obligation(plugin="gmail", artifact_id="art-1")
    monkeypatch.setattr(
        tools, "_plugin_remove_sync",
        lambda name: {"ok": True, "name": name, "artifact_id": "art-1",
                      "targets": []})
    monkeypatch.setattr(tools, "_invalidate_lifecycle", lambda **kw: None)

    async def cancelled_seq(name, targets, expect):
        raise asyncio.CancelledError()

    torn_down = []

    async def record_remove_cbs(name):
        torn_down.append(name)

    monkeypatch.setattr(tools, "_reload_and_verify_targets", cancelled_seq)
    monkeypatch.setattr(tools, "_remove_plugin_callbacks", record_remove_cbs)
    with pytest.raises(asyncio.CancelledError):
        await tools.plugin_remove.handler({"name": "gmail"})
    assert torn_down == ["gmail"]
    rows = pse.episodes()
    assert len(rows) == 1
    assert rows[0]["status"] == "stale"
    assert pse._removal_mark(rows[0]) is not None
    assert len(pse.episodes("pending")) == 0


async def test_plugin_remove_cancelled_on_its_core_await_still_retires(
        episodes_store, monkeypatch):
    """#928 (handback review, terra S2): the registry write runs in a thread,
    so a cancellation landing on the FIRST await — while the core is still
    running — could not stop the removal from committing, and used to leave
    the committed removal with its setup row untouched. Reproduced: the core
    is held at a barrier, the tool call is cancelled there, the barrier is
    released; the call still ends cancelled AND the row is retired and
    stamped — through a second cancellation as well."""
    import threading
    import tools
    assert pse.ensure_obligation(plugin="gmail", artifact_id="art-1")
    entered, release = threading.Event(), threading.Event()

    def held_core(name):
        entered.set()
        assert release.wait(5.0)
        return {"ok": True, "name": name, "artifact_id": "art-1",
                "targets": []}

    async def unreachable_seq(name, targets, expect):
        raise AssertionError("the cancelled call must not reach the reload")

    monkeypatch.setattr(tools, "_plugin_remove_sync", held_core)
    monkeypatch.setattr(tools, "_invalidate_lifecycle", lambda **kw: None)
    monkeypatch.setattr(tools, "_reload_and_verify_targets", unreachable_seq)
    task = asyncio.create_task(tools.plugin_remove.handler({"name": "gmail"}))
    await asyncio.to_thread(entered.wait, 5.0)
    task.cancel()
    await asyncio.sleep(0)                     # the first cancel is delivered
    task.cancel()                              # and a second one, while held
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    rows = pse.episodes()
    assert len(rows) == 1
    assert rows[0]["status"] == "stale"
    assert pse._removal_mark(rows[0]) is not None
    assert len(pse.episodes("pending")) == 0


async def test_plugin_remove_cancelled_on_a_failing_core_is_not_swallowed(
        episodes_store, monkeypatch):
    """#928: the shielded core drains on the failure path too, and a
    cancellation delivered while it ran is re-raised rather than swallowed
    into a normal tool result. Nothing committed, so nothing is retired:
    the row is left exactly as it was."""
    import threading
    import tools
    assert pse.ensure_obligation(plugin="gmail", artifact_id="art-1")
    entered, release = threading.Event(), threading.Event()

    def held_failing_core(name):
        entered.set()
        assert release.wait(5.0)
        return {"ok": False, "name": name, "error": "absent"}

    async def unreachable_seq(name, targets, expect):
        raise AssertionError("the cancelled call must not reach the reload")

    monkeypatch.setattr(tools, "_plugin_remove_sync", held_failing_core)
    monkeypatch.setattr(tools, "_invalidate_lifecycle", lambda **kw: None)
    monkeypatch.setattr(tools, "_reload_and_verify_targets", unreachable_seq)
    task = asyncio.create_task(tools.plugin_remove.handler({"name": "gmail"}))
    await asyncio.to_thread(entered.wait, 5.0)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    rows = pse.episodes()
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"
    assert pse._removal_mark(rows[0]) is None


async def test_a_cancelled_committed_removal_still_revokes_the_real_acks(
        episodes_store, tmp_path, monkeypatch):
    """#928 (diff review r1, terra S2; refutation round, astra): the wrong
    OUTCOME, pinned against the real ack store rather than a stub.

    A committed removal whose caller is cancelled used to reach neither the
    reload nor the callback teardown, so a same-artifact reinstall inherited
    the persisted consent — and because the removal now stamps the setup row,
    that inherited ack makes the re-armed consent round empty and
    authoritative, releasing a setup dispatch on a consent the removal was
    supposed to revoke (measured base 0 dispatches, head 1). The settlement
    runs the revocation before the reload, so the state a reinstall could
    inherit is gone even when the caller never came back."""
    import threading
    import callback_acks
    import callback_spool
    import tools
    from plugin_callbacks import ack_identity

    store = callback_acks.CallbackAckStore(tmp_path / "acks.json")
    store.record("gmail", "plg-gmail--authorize", "d1")
    monkeypatch.setattr(callback_acks, "ACKS", store)
    spool = callback_spool.CallbackSpool(tmp_path / "cb")
    spool.ensure_plugin_dirs("gmail")
    monkeypatch.setattr(callback_spool, "get_spool", lambda: spool)

    assert pse.ensure_obligation(plugin="gmail", artifact_id="art-1")
    entered, release = threading.Event(), threading.Event()

    def held_core(name):
        entered.set()
        assert release.wait(5.0)
        return {"ok": True, "name": name, "artifact_id": "art-1",
                "targets": []}

    async def unreachable_seq(name, targets, expect):
        raise AssertionError("the cancelled call must not reach the reload")

    monkeypatch.setattr(tools, "_plugin_remove_sync", held_core)
    monkeypatch.setattr(tools, "_invalidate_lifecycle", lambda **kw: None)
    monkeypatch.setattr(tools, "_reload_and_verify_targets", unreachable_seq)
    try:
        task = asyncio.create_task(
            tools.plugin_remove.handler({"name": "gmail"}))
        await asyncio.to_thread(entered.wait, 5.0)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()                          # and again, while held
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The durable state a reinstall would have inherited, read back from
        # disk rather than from the live object.
        fresh = callback_acks.CallbackAckStore(tmp_path / "acks.json")
        assert fresh.get(
            ack_identity("gmail", "plg-gmail--authorize", "d1")) is None
        assert not (spool.root / "gmail").exists()
        # …and the setup row settled exactly as #928 requires.
        rows = pse.episodes()
        assert len(rows) == 1
        assert rows[0]["status"] == "stale"
        assert pse._removal_mark(rows[0]) is not None
    finally:
        spool.close()


async def test_the_committed_removal_settles_in_order_exactly_once(
        episodes_store, monkeypatch):
    """#928 (converged design, terra pin 4): the ordering IS the mechanism, so
    it is pinned as an event log and not as a set of counts — counts alone pass
    with the block in the wrong place. The reload runs LAST and outside the
    settlement, and every settlement step runs exactly once."""
    import tools
    log = []
    monkeypatch.setattr(
        tools, "_plugin_remove_sync",
        lambda name: (log.append("core"),
                      {"ok": True, "name": name, "artifact_id": "art-1",
                       "targets": []})[1])
    monkeypatch.setattr(pse, "retire_for_removed",
                        lambda plugin: log.append("retire"))
    monkeypatch.setattr(tools, "_invalidate_lifecycle",
                        lambda **kw: log.append("invalidate"))

    async def teardown(name):
        log.append("teardown")

    async def seq(name, targets, expect):
        log.append("reload")
        return {}

    monkeypatch.setattr(tools, "_remove_plugin_callbacks", teardown)
    monkeypatch.setattr(tools, "_reload_and_verify_targets", seq)
    res = await tools.plugin_remove.handler({"name": "gmail"})
    assert json.loads(res["content"][0]["text"])["ok"] is True
    assert log == ["core", "retire", "invalidate", "teardown", "reload"]


async def test_a_cancellation_during_the_teardown_itself_drains_it(
        episodes_store, monkeypatch):
    """#928 (converged design, astra/terra pin 2): the drain covers the whole
    settlement, not just the core. With the teardown held and two
    cancellations delivered while it is held, the call is still unfinished;
    releasing it completes the teardown exactly once and only then does the
    cancellation propagate."""
    import tools
    log = []
    gate = asyncio.Event()
    monkeypatch.setattr(
        tools, "_plugin_remove_sync",
        lambda name: {"ok": True, "name": name, "artifact_id": "art-1",
                      "targets": []})
    monkeypatch.setattr(pse, "retire_for_removed", lambda plugin: None)
    monkeypatch.setattr(tools, "_invalidate_lifecycle", lambda **kw: None)

    async def held_teardown(name):
        log.append("teardown-entered")
        await gate.wait()
        log.append("teardown-done")

    async def unreachable_seq(name, targets, expect):
        raise AssertionError("the cancelled call must not reach the reload")

    monkeypatch.setattr(tools, "_remove_plugin_callbacks", held_teardown)
    monkeypatch.setattr(tools, "_reload_and_verify_targets", unreachable_seq)
    task = asyncio.create_task(tools.plugin_remove.handler({"name": "gmail"}))
    while "teardown-entered" not in log:
        await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()                     # still draining the settlement
    assert log == ["teardown-entered"]
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert log == ["teardown-entered", "teardown-done"]


async def test_a_cancellation_during_the_reload_finds_the_settlement_done(
        episodes_store, monkeypatch):
    """#928 (converged design, astra/terra pin 3): the reload is the ONE part
    a cancelled caller abandons. Held at an await and cancelled, it does not
    keep the tool alive — the settlement is already complete, exactly once.
    This is the mutation that rejects "shield the whole tail"."""
    import tools
    log = []
    monkeypatch.setattr(
        tools, "_plugin_remove_sync",
        lambda name: {"ok": True, "name": name, "artifact_id": "art-1",
                      "targets": []})
    monkeypatch.setattr(pse, "retire_for_removed",
                        lambda plugin: log.append("retire"))
    monkeypatch.setattr(tools, "_invalidate_lifecycle", lambda **kw: None)

    async def teardown(name):
        log.append("teardown")

    async def held_seq(name, targets, expect):
        log.append("reload-entered")
        await asyncio.Event().wait()           # never resolves

    monkeypatch.setattr(tools, "_remove_plugin_callbacks", teardown)
    monkeypatch.setattr(tools, "_reload_and_verify_targets", held_seq)
    task = asyncio.create_task(tools.plugin_remove.handler({"name": "gmail"}))
    while "reload-entered" not in log:
        await asyncio.sleep(0)
    task.cancel()
    # BOUNDED on purpose: the mutation this test exists to reject is shielding
    # the reload too, under which the cancellation never lands and a bare
    # `await task` would hang the suite instead of failing it.
    await asyncio.wait([task], timeout=5.0)
    assert task.done(), "the reload is not abandoned on cancellation"
    with pytest.raises(asyncio.CancelledError):
        task.result()
    assert log == ["retire", "teardown", "reload-entered"]
    # The lock the tool held is free again — nothing is drained on this path.
    assert not tools._PLUGIN_TOOLS_LOCK.locked()


# ---------------------------------------------------------------------------
# #1748 — the agents call consent_reprompt when the operator asks, not on
# their own. The tool has no plugin selector: it re-posts every pending
# consent card, so a call made because one card expired brings back the cards
# of every other plugin too. These rules live in shipped prose, so each test
# pins a whole sentence, collapsed on whitespace.
# ---------------------------------------------------------------------------

_ADD_RECIPE = "configurator/doctrine/recipes/plugin/add.md"
_INSTALL_RECIPE = "configurator/doctrine/recipes/specialist/install.md"
_ASSISTANT_PROMPT = "agents/assistant/prompts/system.md"


def _shipped_prose(rel: str) -> str:
    import re
    from pathlib import Path
    path = (Path(__file__).resolve().parents[1]
            / "casa/rootfs/opt/casa/defaults" / rel)
    assert path.is_file(), f"doctrine surface moved: {path}"
    return re.sub(r"\s+", " ", path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("rel, sentence", [
    (_ADD_RECIPE,
     "Call `consent_reprompt` only when the operator asks for the question "
     "again, and relay its result."),
    (_ADD_RECIPE,
     "Do not call it because health shows `*_pending_ack` or because a card "
     "expired: it checks the pending consents of every plugin and posts a "
     "card wherever one is needed."),
    (_ADD_RECIPE,
     "If a consent card expired during your run and the operator had not "
     "denied that consent, say in your answer that the approval is still "
     "open and that the operator can ask for the card again."),
    (_INSTALL_RECIPE,
     "Call `consent_reprompt` only when the operator asks for the question "
     "again, and relay its result."),
    (_INSTALL_RECIPE,
     "If the card expired during your run and the operator had not denied "
     "that consent, say in your answer that the approval is still open and "
     "that the operator can ask for the card again."),
    (_ASSISTANT_PROMPT,
     "When the user asks for a consent question again, call "
     "`consent_reprompt`"),
    (_ASSISTANT_PROMPT, "Call it only on the user's request."),
    (_ASSISTANT_PROMPT,
     "When you learn that a consent card expired or that an approval is "
     "still open, and the user had not denied that consent, tell the user "
     "that and that they can ask for the card again."),
])
def test_agents_reissue_a_consent_card_only_when_asked(rel, sentence):
    assert sentence in _shipped_prose(rel), sentence


@pytest.mark.parametrize("rel, unprompted", [
    (_ADD_RECIPE,
     "when health shows `*_pending_ack` and no keyboard is live, call "
     "`consent_reprompt`"),
    (_INSTALL_RECIPE,
     "when it expired or was missed, call `consent_reprompt`"),
    (_ASSISTANT_PROMPT,
     "If the user missed a consent prompt or it expired, call "
     "`consent_reprompt`"),
])
def test_no_agent_is_told_to_reissue_a_card_on_its_own(rel, unprompted):
    assert unprompted not in _shipped_prose(rel)


def test_the_tool_description_says_when_to_call_it():
    import re
    import tools
    desc = re.sub(r"\s+", " ", tools.consent_reprompt.description)
    assert ("Call it only when the operator asks for a consent question "
            "again: it checks the pending consents of all plugins and posts a "
            "card wherever one is needed.") in desc, desc
    # a consent with a card still open, and a denied one, get no new card
    assert "re-posts every pending consent" not in desc


@pytest.mark.parametrize("tool_name", ["trigger_ack_revoke",
                                       "callback_ack_revoke"])
def test_a_revoke_tool_names_the_way_back_for_a_card_that_timed_out(tool_name):
    """A revoke leaves the consent pending. A reload asks it again unless an
    earlier card for it timed out unanswered and the operator has not denied
    it; the description says which tool posts that one. (A denied consent is
    asked by the reload and refused by consent_reprompt.)"""
    import re
    import tools
    desc = re.sub(r"\s+", " ", getattr(tools, tool_name).description)
    assert ("except for a consent whose earlier card timed out unanswered "
            "and that the operator has not denied: while that timeout is on "
            "record, consent_reprompt posts its card") in desc, desc
