"""#1748 — a plugin consent card that timed out unanswered is not posted
again by a later reconcile pass.

The first half pins ``consent_lapses``, the record of such cards. The second
runs the same sequences for the three consent kinds (trigger, callback,
event) through the real reconcile pass with ``prompt=True``, the real consent
cards on the real coordinator and broker, and a Telegram double that records
each keyboard it accepted. A lapse is the card's own timeout, with the consent
TTL shortened; a tap is the broker's claim and commit plus the card's
synchronous commit step.

What every sequence counts is keyboards Telegram accepted, and what it reads
back is the record itself.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

import consent_lapse_steps as steps
import consent_lapses


# ---------------------------------------------------------------------------
# the record
# ---------------------------------------------------------------------------


def test_a_recorded_lapse_is_read_back_from_the_file():
    assert not consent_lapses.lapsed("art-1", "callback", "ident")
    consent_lapses.record("art-1", "callback", "ident")
    consent_lapses.record("art-1", "callback", "ident")       # idempotent
    assert json.loads(consent_lapses.PATH.read_text()) == {
        "art-1": ["callback:ident"]}
    assert consent_lapses.lapsed("art-1", "callback", "ident")
    # the artifact, the kind and the identity each tell records apart
    assert not consent_lapses.lapsed("art-2", "callback", "ident")
    assert not consent_lapses.lapsed("art-1", "trigger", "ident")
    assert not consent_lapses.lapsed("art-1", "callback", "other")


def test_the_file_is_created_private():
    consent_lapses.record("art-1", "event", "ident")
    assert stat.S_IMODE(os.stat(consent_lapses.PATH).st_mode) == 0o600


def test_forget_drops_one_consent_and_forget_artifact_one_artifact():
    for artifact, kind, ident in (("art-1", "callback", "a"),
                                  ("art-1", "trigger", "b"),
                                  ("art-2", "event", "c")):
        consent_lapses.record(artifact, kind, ident)

    consent_lapses.forget("art-1", "callback", "a")
    assert not consent_lapses.lapsed("art-1", "callback", "a")
    assert consent_lapses.lapsed("art-1", "trigger", "b")

    consent_lapses.forget_artifact("art-1")
    assert not consent_lapses.lapsed("art-1", "trigger", "b")
    assert consent_lapses.lapsed("art-2", "event", "c")
    assert json.loads(consent_lapses.PATH.read_text()) == {
        "art-2": ["event:c"]}


@pytest.mark.parametrize("content", [
    None,                                   # absent
    "{not json",
    "[1, 2]",
    '{"art-1": "callback:ident"}',
    '{"art-1": [1, "callback:ident"]}',     # one element is not a string
])
def test_an_absent_or_malformed_file_reads_as_empty(content):
    if content is not None:
        consent_lapses.PATH.write_text(content, encoding="utf-8")
    assert consent_lapses.lapsed("art-1", "callback", "ident") is False
    consent_lapses.forget("art-1", "callback", "ident")       # never raises
    consent_lapses.forget_artifact("art-1")
    # and the next lapse is recorded over it
    consent_lapses.record("art-1", "callback", "ident")
    assert consent_lapses.lapsed("art-1", "callback", "ident") is True


def test_an_unreadable_file_reads_as_empty():
    consent_lapses.PATH.mkdir()             # a read fails with an OSError
    assert consent_lapses.lapsed("art-1", "callback", "ident") is False
    consent_lapses.record("art-1", "callback", "ident")       # never raises
    consent_lapses.forget("art-1", "callback", "ident")
    consent_lapses.forget_artifact("art-1")


def _fail_lapse_writes(monkeypatch):
    """Writes to the lapse file fail while the file stays readable, as when
    its directory turns read-only; every other file is written as usual.
    Returns the states the module tried to write and the call that gives
    write access back."""
    import atomic_io
    real = atomic_io.atomic_write_json
    attempts: list = []

    def write(path, data, **kwargs):
        if Path(path) == consent_lapses.PATH:
            attempts.append(json.loads(json.dumps(data)))
            raise OSError("read-only file system")
        return real(path, data, **kwargs)

    monkeypatch.setattr(atomic_io, "atomic_write_json", write)
    return attempts, lambda: monkeypatch.setattr(
        atomic_io, "atomic_write_json", real)


def _restart(monkeypatch):
    """A new Casa process: the module starts from nothing but the file."""
    path = consent_lapses.PATH
    importlib.reload(consent_lapses)
    # Put back directly: the conftest redirect restores the real path at
    # teardown, and no test's undo stack ever holds it.
    consent_lapses.PATH = path


def _on_file() -> dict:
    return json.loads(consent_lapses.PATH.read_text())


class _UnreadablePath(type(Path())):
    """The lapse file's path, whose reads fail while ``blocked`` is set."""

    blocked = False

    def read_text(self, *args, **kwargs):
        if type(self).blocked:
            raise PermissionError(13, "Permission denied", str(self))
        return super().read_text(*args, **kwargs)


def _fail_lapse_reads(monkeypatch):
    """Reads of the lapse file fail with a permission error; writes to it,
    and every other file, go through. Returns the call that makes it readable
    again."""
    monkeypatch.setattr(_UnreadablePath, "blocked", True)
    monkeypatch.setattr(consent_lapses, "PATH",
                        _UnreadablePath(consent_lapses.PATH))
    return lambda: monkeypatch.setattr(_UnreadablePath, "blocked", False)


def test_after_a_failed_write_nothing_is_suppressed_until_a_write_succeeds(
        monkeypatch):
    """Pins INV-TOOL-016 (every failure of the record ends in asking). Red
    case demonstrated: with ``lapsed`` reading the file whatever the last
    write did, the erased record still answers True after its erasure
    failed."""
    consent_lapses.record("art-1", "callback", "gone")
    consent_lapses.record("art-2", "trigger", "kept")
    attempts, writable = _fail_lapse_writes(monkeypatch)

    consent_lapses.forget_artifact("art-1")     # fails, and raises nothing

    assert attempts == [{"art-2": ["trigger:kept"]}]
    assert "art-1" in _on_file()                # the file is stale…
    assert consent_lapses.lapsed("art-1", "callback", "gone") is False
    # …so nothing read from it suppresses a card, the untouched record too
    assert consent_lapses.lapsed("art-2", "trigger", "kept") is False

    writable()
    # write access alone resumes nothing: a write has to succeed first
    assert consent_lapses.lapsed("art-2", "trigger", "kept") is False
    consent_lapses.forget("art-9", "event", "never-recorded")   # the retry
    assert _on_file() == {"art-2": ["trigger:kept"]}
    assert consent_lapses.lapsed("art-2", "trigger", "kept") is True
    assert consent_lapses.lapsed("art-1", "callback", "gone") is False


def test_an_erasure_that_failed_is_never_undone_by_a_later_write(monkeypatch):
    consent_lapses.record("art-1", "callback", "gone")
    attempts, writable = _fail_lapse_writes(monkeypatch)
    consent_lapses.forget("art-1", "callback", "gone")          # fails
    consent_lapses.record("art-2", "trigger", "new")            # fails too
    assert _on_file() == {"art-1": ["callback:gone"]}
    assert consent_lapses.lapsed("art-2", "trigger", "new") is False

    writable()
    consent_lapses.record("art-3", "event", "later")

    assert _on_file() == {"art-2": ["trigger:new"], "art-3": ["event:later"]}
    assert consent_lapses.lapsed("art-1", "callback", "gone") is False
    assert consent_lapses.lapsed("art-2", "trigger", "new") is True


def test_an_erasure_that_could_not_read_the_file_drops_what_the_file_held(
        monkeypatch):
    """Pins INV-TOOL-016 (every failure of the record ends in asking). Red
    case demonstrated: with a read error taken for an empty store, the
    erasure finds nothing to erase and writes nothing, and the record it
    was meant to erase suppresses again once the file is readable."""
    consent_lapses.record("art-1", "callback", "gone")
    readable = _fail_lapse_reads(monkeypatch)
    _attempts, writable = _fail_lapse_writes(monkeypatch)

    consent_lapses.forget_artifact("art-1")     # cannot read, cannot write

    readable()
    writable()
    assert _on_file() == {"art-1": ["callback:gone"]}      # stale on disk
    assert consent_lapses.lapsed("art-1", "callback", "gone") is False
    # a later successful write for another artifact does not keep it
    consent_lapses.record("art-2", "trigger", "new")
    assert _on_file() == {"art-2": ["trigger:new"]}
    assert consent_lapses.lapsed("art-1", "callback", "gone") is False
    assert consent_lapses.lapsed("art-2", "trigger", "new") is True


def test_an_erasure_that_could_not_read_the_file_replaces_it_when_it_can_write(
        monkeypatch):
    consent_lapses.record("art-1", "callback", "gone")
    consent_lapses.record("art-2", "trigger", "other")
    readable = _fail_lapse_reads(monkeypatch)

    consent_lapses.forget("art-1", "callback", "gone")

    readable()
    assert _on_file() == {}                  # nothing unread stays in effect
    assert consent_lapses.lapsed("art-1", "callback", "gone") is False
    assert consent_lapses.lapsed("art-2", "trigger", "other") is False


def test_a_lookup_that_could_not_read_the_file_leaves_no_half_state(
        monkeypatch):
    consent_lapses.record("art-1", "callback", "unread")
    readable = _fail_lapse_reads(monkeypatch)

    assert consent_lapses.lapsed("art-1", "callback", "unread") is False

    readable()
    # the unread record does not come back into effect on its own…
    assert consent_lapses.lapsed("art-1", "callback", "unread") is False
    # …nor through a later write for something else
    consent_lapses.record("art-2", "trigger", "new")
    assert _on_file() == {"art-2": ["trigger:new"]}
    assert consent_lapses.lapsed("art-1", "callback", "unread") is False
    assert consent_lapses.lapsed("art-2", "trigger", "new") is True


def test_a_file_that_does_not_exist_is_an_ordinary_empty_store():
    assert consent_lapses.lapsed("art-1", "callback", "ident") is False
    consent_lapses.forget("art-1", "callback", "ident")
    consent_lapses.forget_artifact("art-1")
    assert not consent_lapses.PATH.exists()  # nothing to write
    consent_lapses.record("art-1", "callback", "ident")
    assert consent_lapses.lapsed("art-1", "callback", "ident") is True


# ---------------------------------------------------------------------------
# the three kinds, one world each
# ---------------------------------------------------------------------------


def _callback_world(monkeypatch, tmp_path, manager):
    import callback_reconcile as cr
    import test_callback_reconcile as t
    from callback_acks import CallbackAckStore

    monkeypatch.setattr(cr, "_base_url", lambda: t.BASE)
    w = SimpleNamespace(
        kind="callback", plugin="gmail", artifact="art-1",
        identity=t._identity(),
        acks=CallbackAckStore(path=tmp_path / "callback_acks.json"),
        registry=t._SpyRegistry(), spool=t._SpoolStub([]))
    plugins = [t._plugin()]
    roles = t._role_configs(assistant=["telegram"])
    runtime = SimpleNamespace(trigger_registry=w.registry, role_configs=roles,
                              channel_manager=manager)

    async def reload_pass(channel_manager=manager):
        await cr.reconcile_plugin_callbacks(
            trigger_registry=w.registry, role_configs=roles,
            channel_manager=channel_manager, acks=w.acks, spool=w.spool,
            resolver=t._resolver(plugins), entries=t._entries(*plugins),
            prompt=True)

    async def reprompt(report):
        await cr.reprompt_pending(runtime, report=report, acks=w.acks,
                                  resolver=t._resolver(plugins),
                                  entries=t._entries(*plugins))

    w.reload_pass, w.reprompt = reload_pass, reprompt
    w.approved = lambda: w.acks.get(w.identity) is not None
    w.revoke_ack = lambda: w.acks.revoke_plugin("gmail")
    return w


def _trigger_world(monkeypatch, tmp_path, manager):
    import test_plugin_triggers_reconcile as t
    import trigger_reconcile as tr
    from trigger_acks import TriggerAckStore

    w = SimpleNamespace(
        kind="trigger", plugin="elevenlabs", artifact="art-1",
        acks=TriggerAckStore(path=tmp_path / "trigger_acks.json"),
        registry=t._registry())
    p = t._plugin()
    roles = t._role_configs(assistant=["webhook"])
    resolver = t._resolver({None: [p], "resident:assistant": [p]})
    common = dict(acks=w.acks, resolver=resolver,
                  global_secret_ok=lambda: True)
    # The reconciler's own pending row: its auth map is the normalized one.
    (row,) = tr.compute_desired(role_configs=roles, **common).pending
    w.identity = tr.ack_identity(
        plugin=row["plugin"], artifact_id=row["artifact_id"],
        effective=row["effective"], target=row["target"], auth=row["auth"])
    runtime = SimpleNamespace(trigger_registry=w.registry, role_configs=roles,
                              channel_manager=manager)

    async def reload_pass(channel_manager=manager):
        await tr.reconcile_plugin_triggers(
            trigger_registry=w.registry, role_configs=roles,
            channel_manager=channel_manager,
            secrets_dir=tmp_path / "webhook_secrets", prompt=True, **common)

    async def reprompt(report):
        await tr.reprompt_pending(runtime, report=report, **common)

    w.reload_pass, w.reprompt = reload_pass, reprompt
    w.approved = lambda: w.acks.get(w.identity) is not None
    w.revoke_ack = lambda: w.acks.revoke_plugin("elevenlabs")
    return w


def _event_world(monkeypatch, tmp_path, manager):
    import agent as agent_mod
    import event_episodes
    import event_reconcile as er
    import test_event_reconcile as t
    from event_acks import EventAckStore

    path = tmp_path / "event_acks.json"
    w = SimpleNamespace(
        kind="event", plugin="finance", artifact="art-1",
        identity=t._identity("finance", "art-1", "gmail", "mail_in"),
        acks=EventAckStore(path=path))
    plugins = [t._rp("gmail", emits=["mail_in"]),
               t._rp("finance", subscribes=[("gmail", "mail_in")])]
    resolver, entries = t._resolver(plugins), t._entries(*plugins)
    runtime = SimpleNamespace(
        role_configs=t._role_configs(assistant=["telegram"]),
        channel_manager=manager)
    monkeypatch.setattr(agent_mod, "active_runtime", runtime)
    monkeypatch.setattr(event_episodes, "kick_all", lambda: None)

    async def _no_health_regen():
        return None
    monkeypatch.setattr(er, "_regen_health_safe", _no_health_regen)

    async def reload_pass(channel_manager=manager):
        await er.reconcile_plugin_events(
            SimpleNamespace(role_configs=runtime.role_configs,
                            channel_manager=channel_manager),
            acks=w.acks, resolver=resolver, entries=entries, prompt=True)

    async def reprompt(report):
        await er.reprompt_pending(runtime, report=report, acks=w.acks,
                                  resolver=resolver, entries=entries)

    async def revoke():
        """The operator's ``event_ack_revoke`` for the subscription."""
        await er.revoke_and_unroute(
            "finance", "gmail", "mail_in", acks=w.acks, operator_denied=True,
            resolver=resolver, entries=entries)

    def reopen_store():
        """Casa restarts: the consent store is read again from its file."""
        w.acks = EventAckStore(path=path)

    w.reload_pass, w.reprompt = reload_pass, reprompt
    w.revoke, w.reopen_store = revoke, reopen_store
    w.approved = lambda: w.acks.get(w.identity) is not None
    w.revoke_ack = lambda: w.acks.revoke_subscriber("finance")
    return w


_WORLDS = {"callback": _callback_world, "trigger": _trigger_world,
           "event": _event_world}


def _build(kind, monkeypatch, tmp_path):
    """One plugin with one unanswered consent of *kind*, a reachable operator
    DM, and consent cards that expire after ``steps.TTL_S``."""
    import authz_grants
    import consent_denials
    import plugin_setup_episodes as pse
    import verdict_broker
    from test_callback_reconcile import _FakeChannelManager

    monkeypatch.setattr(verdict_broker, "BROKER",
                        verdict_broker.VerdictBroker())
    monkeypatch.setattr(authz_grants, "CHALLENGES",
                        authz_grants.ChallengeCoordinator())
    monkeypatch.setattr(consent_denials, "_denied", set())
    monkeypatch.setattr(pse, "STORE_PATH", tmp_path / "episodes.json")
    steps.short_ttl(monkeypatch)
    telegram = steps.Telegram()
    w = _WORLDS[kind](monkeypatch, tmp_path, _FakeChannelManager(telegram))
    w.telegram = telegram
    w.no_channel = _FakeChannelManager(None)
    w.lapsed = lambda: consent_lapses.lapsed(w.artifact, w.kind, w.identity)

    async def lapse():
        """A pass posts the card and nobody answers it."""
        before = len(telegram.posts)
        await w.reload_pass()
        await steps.settle()
        assert len(telegram.posts) == before + 1
        await steps.expire()

    w.lapse = lapse
    return w


@pytest.fixture(params=sorted(_WORLDS))
def world(request, monkeypatch, tmp_path):
    return _build(request.param, monkeypatch, tmp_path)


@pytest.fixture
def event_world(monkeypatch, tmp_path):
    return _build("event", monkeypatch, tmp_path)


async def _passes(w, n=1):
    for _ in range(n):
        await w.reload_pass()
        await steps.settle()


# ---------------------------------------------------------------------------
# the rule
# ---------------------------------------------------------------------------


async def test_a_card_that_timed_out_unanswered_is_not_posted_by_later_passes(
        world):
    """Pins INV-TOOL-016. Red case demonstrated: with the consent cards and
    the reconcilers as they were before the lapse record, the next pass posts
    the card again, and this test fails on the count (two keyboards)."""
    w = world
    await w.lapse()
    assert "expired" in w.telegram.edits[-1].lower()

    await _passes(w, 3)

    assert len(w.telegram.posts) == 1
    assert w.lapsed()
    assert steps.open_cards() == []
    assert not w.approved()                 # unanswered is never given


async def test_the_record_is_on_disk_and_a_restart_does_not_ask_again(
        world, monkeypatch):
    """Boot never posts a card, and what a later pass reads is the file:
    the pass after the restart runs on a lapse module that holds nothing in
    memory."""
    import consent_denials
    w = world
    await w.lapse()
    assert w.lapsed()
    assert _on_file() == {w.artifact: [f"{w.kind}:{w.identity}"]}
    monkeypatch.setattr(consent_denials, "_denied", set())    # a new process
    _restart(monkeypatch)
    if w.kind == "event":
        w.reopen_store()

    await _passes(w)

    assert len(w.telegram.posts) == 1


async def test_a_corrupt_record_file_makes_the_pass_ask(world):
    w = world
    await w.lapse()
    assert w.lapsed()
    consent_lapses.PATH.write_text("{not json", encoding="utf-8")

    await _passes(w)

    assert len(w.telegram.posts) == 2


async def test_a_record_that_cannot_be_written_makes_the_pass_ask(
        world, monkeypatch):
    """…and once the file can be written again, the lapse of the card that
    pass posted is recorded, so the asking stops at two keyboards."""
    w = world
    recorded = {w.artifact: [f"{w.kind}:{w.identity}"]}
    attempts, writable = _fail_lapse_writes(monkeypatch)

    await w.lapse()

    # the timeout did try to record the lapse, and the failure stopped
    # nothing: the card was still retired as expired
    assert attempts == [recorded]
    assert "expired" in w.telegram.edits[-1].lower()
    assert not w.lapsed()
    await _passes(w)
    assert len(w.telegram.posts) == 2
    # write access returns before the second card expires
    writable()
    await steps.expire()
    assert w.lapsed()
    assert _on_file() == recorded
    await _passes(w, 2)
    assert len(w.telegram.posts) == 2


# ---------------------------------------------------------------------------
# never asked: no record, so the next pass asks
# ---------------------------------------------------------------------------


async def test_no_reachable_dm_leaves_no_record(world):
    w = world
    await w.reload_pass(w.no_channel)
    await steps.expire()
    assert w.telegram.posts == [] and not w.lapsed()

    await _passes(w)

    assert len(w.telegram.posts) == 1


async def test_a_card_telegram_did_not_accept_leaves_no_record(world):
    w = world
    w.telegram.deliver = False
    await _passes(w)
    await steps.expire()
    assert w.telegram.posts == [] and not w.lapsed()

    w.telegram.deliver = True
    await _passes(w)

    assert len(w.telegram.posts) == 1


@pytest.mark.parametrize("withdraw", ["revoke", "shutdown"])
async def test_a_withdrawn_card_leaves_no_record(world, withdraw):
    """A revoke's ``cancel_matching(plugin=…)`` and Casa stopping both retire
    a live card as cancelled, which is not a lapse."""
    import authz_grants
    import verdict_broker
    w = world
    await _passes(w)
    assert len(w.telegram.posts) == 1
    if withdraw == "revoke":
        assert authz_grants.CHALLENGES.cancel_matching(plugin=w.plugin) == 1
    else:
        assert verdict_broker.BROKER.cancel_all(reason="casa_shutdown") == 1
    await steps.expire()
    assert not w.lapsed()

    await _passes(w)

    assert len(w.telegram.posts) == 2


async def test_a_card_posted_after_its_request_timed_out_leaves_no_record(
        world):
    """The answer window opens at registration. A post that returns after it
    closed still gets the timeout delivered to its finish hook, for a card
    nobody could have answered."""
    import verdict_broker
    w = world
    w.telegram.hold()
    await w.reload_pass()
    for _ in range(200):                     # the request's own timeout
        if not verdict_broker.BROKER._live:
            break
        await asyncio.sleep(0.02)
    assert not verdict_broker.BROKER._live
    assert w.telegram.posts == []
    w.telegram.release()                     # now Telegram accepts the card
    await steps.expire()
    assert len(w.telegram.posts) == 1
    assert "expired" in w.telegram.edits[-1].lower()   # the hook did run
    assert not w.lapsed()

    await _passes(w)

    assert len(w.telegram.posts) == 2


# ---------------------------------------------------------------------------
# the ways back
# ---------------------------------------------------------------------------


async def test_consent_reprompt_posts_a_lapsed_card_and_keeps_the_record(
        world):
    w = world
    await w.lapse()
    assert w.lapsed()

    report: list = []
    await w.reprompt(report)
    await steps.settle()

    assert len(w.telegram.posts) == 2
    (row,) = report
    assert await row["handle"].settled_post() == "posted"
    assert w.lapsed()                        # the reprompt never reads it
    # a pass while that card is open posts no second one
    await _passes(w)
    assert len(w.telegram.posts) == 2


async def test_approve_on_a_later_card_erases_the_record(world):
    w = world
    await w.lapse()
    assert w.lapsed()
    await w.reprompt([])

    await steps.tap(0)

    assert w.approved()
    assert not w.lapsed()


async def test_deny_on_a_later_card_erases_the_record(world):
    w = world
    await w.lapse()
    assert w.lapsed()
    await w.reprompt([])

    await steps.tap(1)

    assert not w.approved()
    assert not w.lapsed()
    # and the reload passes ask it again, as after any Deny
    await _passes(w)
    assert len(w.telegram.posts) == 3


async def test_a_denied_consent_whose_next_card_lapses_is_still_asked(world):
    """Deny, then the card a reload posts for it expires: the consent is
    denied AND lapsed. ``consent_reprompt`` answers ``denied`` for it, so the
    reload pass stays the way back and keeps asking."""
    w = world
    await _passes(w)
    await steps.tap(1)                       # Deny on the first card
    await w.lapse()                          # the reload's card expires
    assert w.lapsed()
    assert len(w.telegram.posts) == 2
    if w.kind == "event":
        w.reopen_store()                     # the denial is on file

    await _passes(w)

    assert len(w.telegram.posts) == 3
    report: list = []
    await w.reprompt(report)
    assert [r.get("status") for r in report] == ["denied"]


async def test_a_lapsed_event_subscription_the_operator_then_revokes_is_asked(
        event_world):
    """``event_ack_revoke`` denies without a tap, also a subscription whose
    card had lapsed; ``consent_reprompt`` then answers ``denied`` for it."""
    w = event_world
    await w.lapse()
    assert w.lapsed()

    await w.revoke()
    await _passes(w)

    assert len(w.telegram.posts) == 2


# ---------------------------------------------------------------------------
# the plugin changed: its artifact's records go, through the real tools
# ---------------------------------------------------------------------------


def _tool_world(monkeypatch, tmp_path):
    """``plugin_update`` and ``plugin_remove`` as the runtime calls them. Real:
    the handlers and ``tools._invalidate_lifecycle``. Stubbed: the registry
    write each performs (named per test) and the reload sequencer."""
    import tools
    import trigger_acks

    monkeypatch.setattr(tools, "_PLUGIN_TOOLS_LOCK", asyncio.Lock())
    monkeypatch.setattr(trigger_acks, "ACKS", trigger_acks.TriggerAckStore(
        path=tmp_path / "invalidated_trigger_acks.json"))

    async def no_reload(name, targets, expect):
        return {}

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(tools, "_reload_and_verify_targets", no_reload)
    monkeypatch.setattr(tools, "_remove_plugin_callbacks", nothing)
    monkeypatch.setattr(tools, "_revoke_event_consents", nothing)
    monkeypatch.setattr(tools, "_resolved_observability",
                        lambda name, manifest=None: {})
    monkeypatch.setattr(tools, "_secret_candidates",
                        lambda name, env, manifest=None: {})
    return tools


def _ok(result) -> bool:
    return json.loads(result["content"][0]["text"])["ok"] is True


async def test_plugin_remove_erases_the_record_so_a_reinstall_is_asked(
        world, monkeypatch, tmp_path):
    w = world
    tools = _tool_world(monkeypatch, tmp_path)
    await w.lapse()
    await _passes(w)
    assert w.lapsed() and len(w.telegram.posts) == 1
    monkeypatch.setattr(
        tools, "_plugin_remove_sync",
        lambda name: {"ok": True, "name": name, "artifact_id": w.artifact,
                      "targets": ["resident:assistant"]})

    assert _ok(await tools.plugin_remove.handler({"name": w.plugin}))

    assert not w.lapsed()
    await _passes(w)                         # the same download, added again
    assert len(w.telegram.posts) == 2


async def test_plugin_update_erases_the_old_artifacts_record(
        world, monkeypatch, tmp_path):
    """An update away from the artifact and back to it asks again."""
    w = world
    tools = _tool_world(monkeypatch, tmp_path)
    await w.lapse()
    await _passes(w)
    assert w.lapsed() and len(w.telegram.posts) == 1

    for old, new in ((w.artifact, "art-2"), ("art-2", w.artifact)):
        monkeypatch.setattr(
            tools, "_plugin_update_sync",
            lambda name, new_ref, expected_revision=None, old=old, new=new: {
                "ok": True, "name": name, "targets": ["resident:assistant"],
                "artifact_id": new, "old_artifact_id": old})
        assert _ok(await tools.plugin_update.handler(
            {"name": w.plugin, "new_ref": new}))
        assert not w.lapsed()

    await _passes(w)
    assert len(w.telegram.posts) == 2


async def test_a_repoint_to_the_same_artifact_keeps_the_record(
        world, monkeypatch, tmp_path):
    w = world
    tools = _tool_world(monkeypatch, tmp_path)
    await w.lapse()
    monkeypatch.setattr(
        tools, "_plugin_update_sync",
        lambda name, new_ref, expected_revision=None: {
            "ok": True, "name": name, "targets": ["resident:assistant"],
            "artifact_id": w.artifact, "old_artifact_id": w.artifact})

    assert _ok(await tools.plugin_update.handler(
        {"name": w.plugin, "new_ref": "another-tag"}))

    assert w.lapsed()
    await _passes(w)
    assert len(w.telegram.posts) == 1


# ---------------------------------------------------------------------------
# an erasure that could not be written: the stale file suppresses nothing
# ---------------------------------------------------------------------------


async def test_a_failed_erasure_on_plugin_remove_still_lets_a_reinstall_be_asked(
        world, monkeypatch, tmp_path):
    """Pins INV-TOOL-016. Red case demonstrated: with ``lapsed`` reading the
    file whatever the last write did, the record the removal could not erase
    keeps the reinstalled plugin's card from being posted (one keyboard)."""
    w = world
    tools = _tool_world(monkeypatch, tmp_path)
    await w.lapse()
    await _passes(w)
    assert w.lapsed() and len(w.telegram.posts) == 1
    monkeypatch.setattr(
        tools, "_plugin_remove_sync",
        lambda name: {"ok": True, "name": name, "artifact_id": w.artifact,
                      "targets": ["resident:assistant"]})
    attempts, writable = _fail_lapse_writes(monkeypatch)

    assert _ok(await tools.plugin_remove.handler({"name": w.plugin}))

    assert attempts == [{}]                  # the erasure was attempted
    assert w.artifact in _on_file()          # and the file kept the record
    writable()
    await _passes(w)                         # the same download, added again
    assert len(w.telegram.posts) == 2


async def test_a_failed_erasure_on_a_tap_still_lets_a_later_pass_ask(
        world, monkeypatch):
    """Approve on a re-issued card, with the erasure failing; the approval
    is later revoked, so the consent is pending again."""
    w = world
    await w.lapse()
    await w.reprompt([])
    await steps.settle()
    assert len(w.telegram.posts) == 2
    attempts, writable = _fail_lapse_writes(monkeypatch)

    await steps.tap(0)                       # Approve

    assert w.approved()
    assert attempts and attempts[0] == {}
    assert w.artifact in _on_file()
    writable()
    w.revoke_ack()
    await _passes(w)
    assert len(w.telegram.posts) == 3


def test_a_test_that_undoes_its_monkeypatch_still_has_its_own_lapse_file(
        monkeypatch, tmp_path):
    """The conftest redirect is not this test's ``monkeypatch``: undoing
    that one must not put the ``/data`` path back."""
    monkeypatch.undo()
    assert consent_lapses.PATH == tmp_path / "consent-lapses.json"


# ---------------------------------------------------------------------------
# an erasure that could not READ the file: what it held suppresses nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure", ["read error", "inaccessible directory"])
async def test_an_erasure_on_plugin_remove_that_cannot_read_the_file_still_lets_a_reinstall_be_asked(
        world, monkeypatch, tmp_path, failure):
    """Pins INV-TOOL-016. Red case demonstrated: with a read error taken for
    an empty store, the removal erases nothing and the reinstalled plugin's
    card is not posted (one keyboard)."""
    w = world
    tools = _tool_world(monkeypatch, tmp_path)
    if failure == "inaccessible directory":
        if os.geteuid() == 0:
            pytest.skip("root reads through any directory mode")
        own = tmp_path / "lapses"
        own.mkdir()
        monkeypatch.setattr(consent_lapses, "PATH",
                            own / "consent-lapses.json")
    await w.lapse()
    await _passes(w)
    assert w.lapsed() and len(w.telegram.posts) == 1
    monkeypatch.setattr(
        tools, "_plugin_remove_sync",
        lambda name: {"ok": True, "name": name, "artifact_id": w.artifact,
                      "targets": ["resident:assistant"]})
    if failure == "read error":
        restore = _fail_lapse_reads(monkeypatch)
    else:
        own.chmod(0)

        def restore():
            own.chmod(0o700)
    try:
        assert _ok(await tools.plugin_remove.handler({"name": w.plugin}))
    finally:
        restore()

    if failure == "read error":
        # The erasure could write: the record it could not read is off the
        # file, so a Casa that restarts here asks too.
        assert w.artifact not in _on_file()
        _restart(monkeypatch)
    assert not w.lapsed()
    await _passes(w)                         # the same download, added again
    assert len(w.telegram.posts) == 2


async def test_an_erasure_on_a_tap_that_cannot_read_the_file_still_lets_a_later_pass_ask(
        world, monkeypatch):
    w = world
    await w.lapse()
    await w.reprompt([])
    await steps.settle()
    assert len(w.telegram.posts) == 2
    readable = _fail_lapse_reads(monkeypatch)

    await steps.tap(0)                       # Approve

    readable()
    assert w.approved()
    assert not w.lapsed()
    w.revoke_ack()
    await _passes(w)
    assert len(w.telegram.posts) == 3
