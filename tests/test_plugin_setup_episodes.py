"""v0.112.0 — durable post-consent setup episodes.

Round-ledger model (impl review r1): membership registered at PROMPT time,
settlement = all members decided (deny/expiry settle too — never ack
counting), approvals keyed by ack generation (re-consent mints a new
episode), single-lock settlement, unambiguous server binding, terminal-state
decay/supersession.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import plugin_setup_episodes as pse
from plugin_store import StoreError, manifest_setup_tool


# ---------------------------------------------------------------------------
# Manifest contract
# ---------------------------------------------------------------------------

def test_manifest_setup_tool_absent_is_none():
    assert manifest_setup_tool({}) is None
    assert manifest_setup_tool({"casa": {}}) is None
    assert manifest_setup_tool({"casa": "nope"}) is None


def test_manifest_setup_tool_valid():
    m = {"casa": {"setupTool": "setup_elevenlabs_voicemail"}}
    assert manifest_setup_tool(m) == "setup_elevenlabs_voicemail"


@pytest.mark.parametrize("bad", [
    "", "voicemail_setup", "setup_", "setup_Voicemail", "setup_a b",
    "setup_ünïcode", "setup_" + "x" * 65, 7, None, ["setup_x"],
])
def test_manifest_setup_tool_malformed_refuses(bad):
    with pytest.raises(StoreError) as exc:
        manifest_setup_tool({"casa": {"setupTool": bad}})
    assert exc.value.reason_code == "setup_tool_invalid"


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

@pytest.fixture
def wired(tmp_path, monkeypatch):
    """Configure the module against fakes + a tmp store."""
    monkeypatch.setattr(pse, "STORE_PATH", tmp_path / "episodes.json")
    monkeypatch.setattr(pse, "_worker_task", None)
    monkeypatch.setattr(pse, "_lock", None)
    monkeypatch.setattr(pse, "_kick", None)

    state = {
        "entry": {
            "artifact_id": "art-1",
            "targets": ["resident:assistant"],
            "granted_tools": ["mcp__plugin_elevenlabs_elevenlabs"],
            "setup_tool": "setup_elevenlabs_voicemail",
        },
        "dispatches": [],
        "dispatch_ok": True,
        "notes": [],
        "sleeps": [],
    }

    async def dispatch(role, text, context):
        state["dispatches"].append((role, text, context))
        return state["dispatch_ok"]

    async def notify(text):
        state["notes"].append(text)

    async def fake_sleep(s):
        state["sleeps"].append(s)

    pse.configure(
        dispatch=dispatch, notify_operator=notify,
        resolve_registry_entry=lambda plugin: state["entry"],
        # #928: the fresh on-disk read a removal mark's consumption needs; the
        # fake serves the same entry as the cached resolver unless a test
        # sets ``fresh`` to model the two disagreeing.
        registry_entry_fresh=lambda plugin: state.get("fresh", state["entry"]),
        sleep=fake_sleep,
    )
    return state


def wired_dispatch(state):
    async def dispatch(role, text, context):
        state["dispatches"].append((role, text, context))
        return state["dispatch_ok"]
    return dispatch


def wired_notify(state):
    async def notify(text):
        state["notes"].append(text)
    return notify


async def _drain_pending(state):
    for ep in pse.episodes("pending"):
        await pse._run_episode(ep)


def _owe(plugin="elevenlabs", artifact="art-1", consent_pending=False):
    """What the reconciler sweep does first: record that Casa owes this exact
    artifact a setup run (#451). Sealing a round without this models a plugin
    that declares no ``casa.setupTool``.

    ``consent_pending`` is what the sweep passes when it can see an UNACKED
    consent for the artifact — the input that re-arms a terminal row. The
    helpers below set it because they are about to open a member, which is
    precisely the state the reconciler would report as pending."""
    return pse.ensure_obligation(plugin=plugin, artifact_id=artifact,
                                 consent_pending=consent_pending)


def _prompt(plugin="elevenlabs", artifact="art-1", identity="id-a"):
    _owe(plugin, artifact, consent_pending=True)
    return pse.open_round(plugin=plugin, artifact_id=artifact,
                          identities=[identity]).get(identity, "")


def _open(identities, plugin="elevenlabs", artifact="art-1"):
    _owe(plugin, artifact, consent_pending=True)
    return pse.open_round(plugin=plugin, artifact_id=artifact,
                          identities=identities)


def _released(plugin="elevenlabs"):
    """The obligations the worker may now dispatch — the post-#451 shape of
    what ``episodes("pending")`` used to mean (a round that settled and minted
    an episode). An obligation still holding for a verdict is `pending` too,
    so tests that mean "setup is authorized" must say so explicitly."""
    return [e for e in pse.episodes("pending")
            if e.get("gate") == "released" and e.get("plugin") == plugin]


async def _decide(plugin="elevenlabs", artifact="art-1", identity="id-a",
                  approved=True, gen="g1", nonce=""):
    await pse.on_consent_decision(
        plugin=plugin, artifact_id=artifact, identity=identity,
        approved=approved, approval_gen=gen if approved else "",
        nonce=nonce)


# ---------------------------------------------------------------------------
# Settlement (round ledger)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_single_prompt_approve_settles(wired):
    _prompt()
    await _decide()
    eps = pse.episodes("pending")
    assert len(eps) == 1
    assert eps[0]["plugin"] == "elevenlabs"
    assert eps[0]["approved_identities"] == ["id-a#g1"]
    # round consumed
    assert pse._load()["rounds"] == {}


@pytest.mark.asyncio
async def test_round_waits_for_all_members(wired):
    _open(["id-a", "id-b"])
    await _decide(identity="id-a")
    assert _released() == []              # id-b still open — obligation holds
    await _decide(identity="id-b", gen="g2")
    eps = _released()
    assert len(eps) == 1
    assert eps[0]["approved_identities"] == ["id-a#g1", "id-b#g2"]


@pytest.mark.asyncio
async def test_mixed_round_settles_without_dispatch(wired):
    # impl r3 all-approved gate: the deny DECIDES member b (settlement still
    # comes from the round ledger, never ack counting) but a mixed round
    # must NOT run the plugin-wide setup tool — operator note instead.
    _open(["id-a", "id-b"])
    await _decide(identity="id-a", approved=True)
    assert _released() == []
    await _decide(identity="id-b", approved=False)
    assert _released() == []
    assert pse.episodes()[0]["status"] == "refused"
    assert any("was NOT run" in n for n in wired["notes"])


@pytest.mark.asyncio
async def test_deny_only_round_notes_and_skips(wired):
    _prompt()
    await _decide(approved=False)
    assert _released() == []
    assert pse.episodes()[0]["status"] == "refused"
    assert any("was NOT run" in n for n in wired["notes"])


@pytest.mark.asyncio
async def test_reprompt_reopens_member(wired):
    # expiry decided the member; the next reconcile re-prompts → the round
    # must WAIT for the fresh decision again.
    _open(["id-a", "id-b"])
    await _decide(identity="id-b", approved=False)   # expired
    _prompt(identity="id-b")                          # re-prompted (merge)
    await _decide(identity="id-a", approved=True)
    assert _released() == []                          # id-b open again
    await _decide(identity="id-b", approved=True, gen="g9")
    assert len(_released()) == 1


@pytest.mark.asyncio
async def test_stale_nonce_expiry_ignored(wired):
    # impl r3/r5: after a member is decided (expired) and RE-OPENED with a
    # fresh keyboard/nonce, a LATE callback from the FIRST keyboard (old
    # nonce) must not re-decide the member; the fresh keyboard governs.
    n1 = _prompt(identity="id-a")
    await _decide(identity="id-a", approved=False, nonce=n1)  # keyboard 1 expires
    n2 = _prompt(identity="id-a")                     # re-prompt, fresh nonce
    assert n1 and n2 and n1 != n2
    await _decide(identity="id-a", approved=False, nonce=n1)  # STALE late cb
    rounds = pse._load()["rounds"]
    assert rounds["elevenlabs"]["members"]["id-a"]["state"] == "open"
    await _decide(identity="id-a", approved=True, nonce=n2)
    assert len(pse.episodes("pending")) == 1


@pytest.mark.asyncio
async def test_sync_approval_record_plus_boot_recovery(wired, monkeypatch):
    # impl r3 crash window: ack persisted + sync approval recorded, process
    # dies before the finish hook. Boot recovery settles from the ledger.
    _prompt(identity="id-a")
    pse.record_approval_sync(plugin="elevenlabs", artifact_id="art-1",
                             identity="id-a", gen="g7")
    # "restart": fresh lock/kick, ack lookup available
    monkeypatch.setattr(pse, "_lock", None)
    monkeypatch.setattr(pse, "_kick", None)
    pse.configure(
        dispatch=lambda *a: None, notify_operator=None,
        resolve_registry_entry=lambda plugin: wired["entry"],
        ack_lookup=lambda identity: "g7")
    await pse._recover_and_settle()
    eps = pse.episodes("pending")
    assert len(eps) == 1
    assert eps[0]["approved_identities"] == ["id-a#g7"]


@pytest.mark.asyncio
async def test_boot_recovery_approves_open_member_from_ack(wired, monkeypatch):
    # crash BEFORE even the sync record: the persisted ack alone recovers.
    _prompt(identity="id-a")
    monkeypatch.setattr(pse, "_lock", None)
    monkeypatch.setattr(pse, "_kick", None)
    pse.configure(
        dispatch=lambda *a: None, notify_operator=None,
        resolve_registry_entry=lambda plugin: wired["entry"],
        ack_lookup=lambda identity: "g8")
    await pse._recover_and_settle()
    eps = pse.episodes("pending")
    assert len(eps) == 1
    assert eps[0]["approved_identities"] == ["id-a#g8"]


@pytest.mark.asyncio
async def test_reconsent_new_generation_mints_new_episode(wired):
    # impl-r1: identical tuple, NEW approval generation → new episode key.
    _prompt()
    await _decide(gen="g1")
    await _drain_pending(wired)
    assert pse.episodes()[0]["status"] == "dispatched"
    _prompt()                                         # revoke → re-prompt
    await _decide(gen="g2")                           # re-approve, new gen
    eps = pse.episodes("pending")
    assert len(eps) == 1
    assert eps[0]["approved_identities"] == ["id-a#g2"]


@pytest.mark.asyncio
async def test_round_ledger_survives_restart(wired, tmp_path, monkeypatch):
    # impl-r1: durable ACROSS the consent round — approve a, "restart"
    # (fresh module state, same store file), deny b → episode still fires.
    _open(["id-a", "id-b"])
    await _decide(identity="id-a", approved=True)
    monkeypatch.setattr(pse, "_lock", None)   # simulate process restart
    monkeypatch.setattr(pse, "_kick", None)
    pse.configure(
        dispatch=lambda *a: None, notify_operator=None,
        resolve_registry_entry=lambda plugin: wired["entry"])
    await _decide(identity="id-b", approved=True, gen="g5")
    eps = pse.episodes("pending")
    assert len(eps) == 1
    assert eps[0]["approved_identities"] == ["id-a#g1", "id-b#g5"]


@pytest.mark.asyncio
async def test_unprompted_decision_synthesizes_round(wired):
    # A decision with no registered prompt (store reset) is never dropped —
    # it synthesizes a round and is recorded. #451 r7: that round is NOT
    # authoritative, because the reconciler never sealed it and so nothing
    # established the plugin's consent position. The decision is kept; the
    # obligation holds until a pass that CAN establish the position seals a
    # verdict (see test_a_delayed_finish_cannot_resurrect_a_consumed_round).
    _owe()
    await _decide()
    assert _released() == []
    assert pse._load()["rounds"] == {}                # round consumed
    assert pse.episodes()[0]["gate"] == "awaiting_verdict"


@pytest.mark.asyncio
async def test_new_artifact_resets_round(wired):
    _prompt(artifact="art-OLD", identity="id-old")
    _prompt(artifact="art-1", identity="id-new")      # new generation
    await _decide(artifact="art-1", identity="id-new")
    eps = pse.episodes("pending")
    assert len(eps) == 1
    assert eps[0]["artifact_id"] == "art-1"
    assert eps[0]["approved_identities"] == ["id-new#g1"]


@pytest.mark.asyncio
async def test_stale_artifact_decision_ignored(wired):
    # impl r2 (both reviewers): a LATE decision from a superseded artifact
    # must never replace the current round. prompt A(art-OLD) → update →
    # prompt B(art-1) → late art-OLD decision → ignored; art-1 completes.
    _prompt(artifact="art-OLD", identity="id-old")
    _prompt(artifact="art-1", identity="id-new")      # prompt path resets
    await _decide(artifact="art-OLD", identity="id-old", approved=False)
    rounds = pse._load()["rounds"]
    assert rounds["elevenlabs"]["artifact_id"] == "art-1"   # round intact
    assert _released() == []
    await _decide(artifact="art-1", identity="id-new", approved=True)
    eps = _released()
    assert len(eps) == 1
    assert eps[0]["approved_identities"] == ["id-new#g1"]


@pytest.mark.asyncio
async def test_consumed_key_replay_never_recreates(wired):
    # impl r2 (Sol): a replayed stale generation must not recreate its
    # consumed episode and prune the current one — tombstoned keys refuse
    # the claim.
    _prompt()
    await _decide(gen="g1")
    await _drain_pending(wired)
    _prompt()
    await _decide(gen="g2")                           # supersedes g1
    eps = pse.episodes()
    assert len(eps) == 1 and eps[0]["approved_identities"] == ["id-a#g2"]
    await _decide(gen="g1")                           # stale replay
    eps = pse.episodes()
    assert len(eps) == 1
    assert eps[0]["approved_identities"] == ["id-a#g2"]   # g2 survives


@pytest.mark.asyncio
async def test_settlement_without_setup_tool_is_noop(wired):
    # #451: "no setup tool" is now expressed by the reconciler recording NO
    # obligation for the plugin (the candidate sweep skips it), so settlement
    # has nothing to release. open_round still runs — its nonces fence the
    # consent keyboards regardless of whether setup is owed.
    wired["entry"] = dict(wired["entry"], setup_tool=None)
    pse.open_round(plugin="gmail", artifact_id="art-9", identities=["id-x"])
    await _decide(plugin="gmail", artifact="art-9", identity="id-x")
    assert pse.episodes() == []


@pytest.mark.asyncio
async def test_new_episode_supersedes_old_ones(wired):
    _prompt()
    await _decide(gen="g1")
    await _drain_pending(wired)
    _prompt()
    await _decide(gen="g2")
    eps = pse.episodes()
    assert len(eps) == 1                              # old pruned
    assert eps[0]["status"] == "pending"


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_dispatch_targets_assistant_with_exact_tool(wired):
    _prompt()
    await _decide()
    await _drain_pending(wired)
    assert len(wired["dispatches"]) == 1
    role, text, ctx = wired["dispatches"][0]
    assert role == "assistant"
    assert "mcp__plugin_elevenlabs_elevenlabs__setup_elevenlabs_voicemail" in text
    assert ctx["synthetic"] == "plugin_setup"
    ep = pse.episodes()[0]
    assert ep["status"] == "dispatched"
    assert ctx["setup_episode"] == ep["id"]


@pytest.mark.asyncio
async def test_specialist_only_target_delegates_via_assistant(wired):
    wired["entry"] = dict(wired["entry"], targets=["specialist:finance"])
    _prompt()
    await _decide()
    await _drain_pending(wired)
    role, text, _ = wired["dispatches"][0]
    assert role == "assistant"
    assert "'finance'" in text and "Delegate" in text
    assert "do not substitute" in text


@pytest.mark.asyncio
async def test_ambiguous_server_binding_fails_episode(wired):
    # impl-r1: zero or several server grants → FAIL with reason, never an
    # unqualified or guessed namespaced name.
    wired["entry"] = dict(wired["entry"], granted_tools=[
        "mcp__plugin_x_a", "mcp__plugin_x_b"])
    _prompt()
    await _decide()
    await _drain_pending(wired)
    assert wired["dispatches"] == []
    ep = pse.episodes()[0]
    assert ep["status"] == "failed"
    assert "ambiguous" in ep["last_error"]


@pytest.mark.asyncio
async def test_stale_artifact_never_fires(wired):
    _prompt()
    await _decide()
    wired["entry"] = dict(wired["entry"], artifact_id="art-2")  # superseded
    await _drain_pending(wired)
    assert wired["dispatches"] == []
    assert pse.episodes()[0]["status"] == "stale"
    assert any("dropped" in n for n in wired["notes"])


@pytest.mark.asyncio
async def test_dispatch_failure_retries_then_holds(wired):
    # #451 r4 (Sol): a rejected dispatch HOLDS rather than going terminal. Bus
    # rejection is transient — most often no operator DM is reachable yet — and
    # with the hand-back gone there is no second runner to compensate, so a
    # terminal `failed` lost an ungated plugin's setup for good (nothing
    # re-arms a terminal row without a pending consent). The burst is still
    # bounded WITHIN the pass; the row stays actionable in health.
    wired["dispatch_ok"] = False
    _prompt()
    await _decide()
    await _drain_pending(wired)
    assert len(wired["dispatches"]) == 3              # bounded retries
    row = pse.episodes()[0]
    assert row["status"] == "pending" and row["gate"] == "released"
    assert "not accepted" in row["last_error"]
    assert wired["notes"] == []                       # nothing to tell yet
    # ...and it lands on a later kick once dispatch works.
    wired["dispatch_ok"] = True
    await _drain_pending(wired)
    assert pse.episodes()[0]["status"] == "dispatched"


@pytest.mark.asyncio
async def test_boot_redispatch_of_pending_episode(wired):
    _prompt()
    await _decide()
    raw = json.loads(pse.STORE_PATH.read_text())
    assert raw["episodes"][0]["status"] == "pending"
    await _drain_pending(wired)                       # boot-kicked drain
    assert pse.episodes()[0]["status"] == "dispatched"


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_health_issues_surface_and_decay(wired, monkeypatch):
    # A genuinely terminal outcome decays; a HOLD does not (a dispatch that has
    # not landed stays actionable indefinitely — see
    # test_dispatch_failure_retries_then_holds).
    _prompt()
    await _decide()
    pse._update_episode(pse.episodes()[0]["id"], status="failed",
                        last_error="ambiguous server binding")
    rows = pse.health_issues()
    assert rows and rows[0]["kind"] == "setup_episode_failed"
    # decay: age the failure past the window → no longer surfaced
    import time as _time
    far_future = _time.time() + pse._HEALTH_DECAY_S + 10.0
    monkeypatch.setattr(pse, "_now", lambda: far_future)
    assert pse.health_issues() == []


@pytest.mark.asyncio
async def test_last_error_reaches_the_rendered_notice(wired, monkeypatch,
                                                      tmp_path):
    """#554: health_issues() emits the episode's last_error as `detail` and the
    regeneration call site dropped it, so a failed setup reached the operator as
    a bare reason code while the explanation sat unread one line away. Asserted
    end-to-end on the RENDERED notice, because that is the only place the
    operator ever sees it — and the pre-fix code passes every test that stops
    at the report."""
    import plugin_health
    import plugin_registry
    import tools

    _prompt()
    await _decide()
    pse._update_episode(pse.episodes()[0]["id"], status="failed",
                        last_error="ambiguous server binding")

    health = tmp_path / "health.json"
    monkeypatch.setattr(tools, "_PLUGIN_HEALTH_PATH", health)
    for module, name, value in (
        (plugin_registry, "resolve_all",
         lambda: SimpleNamespace(issues=[], warnings=[])),
        (plugin_registry, "load_registry",
         lambda *a, **k: SimpleNamespace(valid=False, entries=[])),
    ):
        monkeypatch.setattr(module, name, value)
    for mod_name in ("trigger_reconcile", "callback_reconcile",
                     "event_reconcile"):
        monkeypatch.setattr(__import__(mod_name), "current_issues", lambda: [])

    tools._regenerate_plugin_health([])

    report = plugin_health.load_report(health)
    row = next(d for d in report["issues"]
               if d["reason_code"] == "setup_episode_failed")
    assert row["detail"] == "ambiguous server binding"
    notice = plugin_health.render_notice("assistant", path=health)
    assert notice is not None and "ambiguous server binding" in notice


@pytest.mark.asyncio
async def test_sealed_batch_never_settles_partially(wired):
    # impl r4: open_round seals BOTH members before any keyboard exists —
    # a fast approve on the first cannot settle a partial round.
    _open(["id-a", "id-b"])
    await _decide(identity="id-a", approved=True)
    assert _released() == []                           # sealed: waits for b
    await _decide(identity="id-b", approved=True, gen="g2")
    assert len(pse.episodes("pending")) == 1


@pytest.mark.asyncio
async def test_reopened_subset_keeps_earlier_decisions(wired):
    # a later batch re-prompting a subset must not erase earlier decisions.
    _open(["id-a", "id-b"])
    await _decide(identity="id-a", approved=True)
    _open(["id-b"])                                    # re-prompt subset
    await _decide(identity="id-b", approved=True, gen="g2")
    eps = pse.episodes("pending")
    assert len(eps) == 1
    assert eps[0]["approved_identities"] == ["id-a#g1", "id-b#g2"]


@pytest.mark.asyncio
async def test_route_gate_holds_dispatch_until_live(wired, monkeypatch):
    # impl r4 (Sol): a pending episode does not dispatch while the plugin's
    # routes are down; a later kick after the reconcile heals dispatches.
    live = {"v": False}
    monkeypatch.setattr(pse, "_routes_live", lambda plugin: live["v"])
    _prompt()
    await _decide()
    await _drain_pending(wired)
    assert wired["dispatches"] == []
    ep = pse.episodes()[0]
    assert ep["status"] == "pending"
    assert "waiting for live trigger route" in (ep.get("last_error") or "")
    live["v"] = True
    await _drain_pending(wired)                        # post-reconcile kick
    assert len(wired["dispatches"]) == 1
    assert pse.episodes()[0]["status"] == "dispatched"


@pytest.mark.asyncio
async def test_secrets_gate_holds_dispatch_until_ready(wired, monkeypatch):
    # #423: a pending episode does not dispatch while the plugin's required
    # env vars are unresolved — the setup tool's MCP server would spawn with
    # literal ${VAR} placeholders. A later kick after the secrets resolve
    # (plugin_env reload) dispatches.
    ready = {"v": False}
    monkeypatch.setattr(pse, "_secrets_ready", lambda plugin: ready["v"])
    _prompt()
    await _decide()
    await _drain_pending(wired)
    assert wired["dispatches"] == []
    ep = pse.episodes()[0]
    assert ep["status"] == "pending"
    assert "waiting for plugin secrets" in (ep.get("last_error") or "")
    ready["v"] = True
    await _drain_pending(wired)                        # post-reload kick
    assert len(wired["dispatches"]) == 1
    assert pse.episodes()[0]["status"] == "dispatched"


@pytest.mark.asyncio
async def test_secrets_gate_exception_holds_pending(wired, monkeypatch):
    # #423: a raising readiness check fails CLOSED — the episode stays
    # pending (retried on later kicks), never dispatches into a session
    # whose secrets state is unknown.
    def boom(plugin):
        raise RuntimeError("readiness check broke")
    monkeypatch.setattr(pse, "_secrets_ready", boom)
    _prompt()
    await _decide()
    await _drain_pending(wired)
    assert wired["dispatches"] == []
    assert pse.episodes()[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_execution_gate_holds_until_target_can_load_plugin(wired,
                                                                 monkeypatch):
    # #423 r2 (Sol 1 / Terra 1): secrets resolving is not enough — the
    # EXECUTING agent may still hold a snapshot built while the plugin was
    # withheld (env-unresolved), and a dispatch into that session consumes
    # the episode against a session without the tool. Hold until the target
    # can actually load it; the agent-reload kick retries.
    ready = {"v": False}
    monkeypatch.setattr(pse, "_execution_ready",
                        lambda role, plugin, artifact_id: ready["v"])
    _prompt()
    await _decide()
    await _drain_pending(wired)
    assert wired["dispatches"] == []
    ep = pse.episodes()[0]
    assert ep["status"] == "pending"
    assert ep["last_error"] == (
        "assistant must be reloaded to load this plugin before its setup can run")
    ready["v"] = True
    await _drain_pending(wired)                        # post-agent-reload kick
    assert len(wired["dispatches"]) == 1
    assert pse.episodes()[0]["status"] == "dispatched"


@pytest.mark.asyncio
async def test_execution_gate_checks_the_executing_role(wired, monkeypatch):
    # The gate must receive the EXECUTING role (plugin_dispatch.execution_role
    # — the specialist on the delegation branch, not the assistant courier).
    seen = []
    monkeypatch.setattr(
        pse, "_execution_ready",
        lambda role, plugin, artifact_id:
            seen.append((role, plugin, artifact_id)) or True)
    _prompt()
    await _decide()
    await _drain_pending(wired)
    assert seen == [("assistant", "elevenlabs", "art-1")]
    assert len(wired["dispatches"]) == 1


@pytest.mark.asyncio
async def test_execution_gate_skips_specialist_branch(wired, monkeypatch):
    # #423 r3 (Terra r2-1): specialists are NOT boot-registered runtime
    # agents — they build options FRESH per delegation, resolving the
    # CURRENT environment (and the specialist builder withholds
    # env-unresolved plugins). Consulting the resident-binding seam for a
    # specialist-only plugin would strand its episode forever.
    wired["entry"]["targets"] = ["specialist:finance"]
    monkeypatch.setattr(pse, "_execution_ready",
                        lambda role, plugin, artifact_id: False)
    _prompt()
    await _decide()
    await _drain_pending(wired)
    assert len(wired["dispatches"]) == 1           # NOT held by the seam
    assert pse.episodes()[0]["status"] == "dispatched"


@pytest.mark.asyncio
async def test_courier_gate_holds_until_the_assistant_declares_the_specialist(
        wired, monkeypatch):
    # #1051: a specialist-target row is sent as a courier turn asking the
    # assistant to delegate, and the delegation ACL refuses that call until
    # the assistant's live declarations name the specialist. Dispatching
    # before then spent the whole execution-retry budget (observed live:
    # three delegation_not_declared refusals, then `failed`). Hold instead;
    # the post-reload kick re-checks, and no retry is spent while holding.
    wired["entry"]["targets"] = ["specialist:finance"]
    seen = []
    declared = {"v": False}
    monkeypatch.setattr(pse, "_courier_ready",
                        lambda courier, specialist:
                            seen.append((courier, specialist)) or declared["v"])
    _prompt()
    await _decide()
    await _drain_pending(wired)
    await _drain_pending(wired)
    assert wired["dispatches"] == []
    ep = pse.episodes()[0]
    assert ep["status"] == "pending" and ep["gate"] == "released"
    assert ep.get("last_error") == (
        "waiting for the assistant to be able to delegate to 'finance'")
    assert not ep.get("execution_retries")
    assert seen[0] == ("assistant", "finance")
    declared["v"] = True
    await _drain_pending(wired)                        # post-reload kick
    assert len(wired["dispatches"]) == 1
    assert wired["dispatches"][0][0] == "assistant"
    assert pse.episodes()[0]["status"] == "dispatched"


@pytest.mark.asyncio
async def test_a_courier_hold_is_reported_as_waiting_for_the_link(
        wired, monkeypatch):
    # #1746: a row held only because the courier cannot delegate yet carries
    # that as a structured fact, and health reports it under its own kind;
    # any later update of the row that is not this hold drops the fact.
    wired["entry"]["targets"] = ["specialist:finance"]
    declared = {"v": False}
    monkeypatch.setattr(pse, "_courier_ready",
                        lambda courier, specialist: declared["v"])
    _prompt()
    await _decide()
    await _drain_pending(wired)
    ep = pse.episodes()[0]
    assert ep["status"] == "pending" and ep.get("held_for") == "link"
    assert [(r["kind"], r["detail"]) for r in pse.health_issues()] == [
        ("setup_episode_awaiting_link",
         "waiting for the assistant to be able to delegate to 'finance'")]
    # The link is made, but another gate holds the row now: an ordinary
    # pending row, announced as one.
    declared["v"] = True
    monkeypatch.setattr(pse, "_secrets_ready", lambda plugin: False)
    await _drain_pending(wired)
    ep = pse.episodes()[0]
    assert ep["status"] == "pending" and "held_for" not in ep
    assert [r["kind"] for r in pse.health_issues()] == ["setup_episode_pending"]
    monkeypatch.setattr(pse, "_secrets_ready", lambda plugin: True)
    await _drain_pending(wired)
    ep = pse.episodes()[0]
    assert ep["status"] == "dispatched" and "held_for" not in ep
    assert pse.health_issues() == []


@pytest.mark.asyncio
async def test_courier_gate_fails_closed(wired, monkeypatch):
    wired["entry"]["targets"] = ["specialist:finance"]

    def boom(courier, specialist):
        raise RuntimeError("role map unreadable")
    monkeypatch.setattr(pse, "_courier_ready", boom)
    _prompt()
    await _decide()
    await _drain_pending(wired)
    assert wired["dispatches"] == []
    assert pse.episodes()[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_courier_gate_is_not_consulted_for_a_resident_target(
        wired, monkeypatch):
    # A resident runs the tool itself; no delegation, so no courier hold.
    monkeypatch.setattr(pse, "_courier_ready",
                        lambda courier, specialist: False)
    _prompt()
    await _decide()
    await _drain_pending(wired)
    assert len(wired["dispatches"]) == 1


def test_declares_delegate_reads_the_acl_map(monkeypatch):
    # #1051: the seam casa_core wires reads the SAME map the delegation ACL
    # reads, so "ready" here is exactly "the courier's call will pass".
    import tools
    from types import SimpleNamespace as NS
    assistant = NS(delegates=[NS(agent="butler")])
    monkeypatch.setattr(tools, "_agent_role_map", {"assistant": assistant})
    assert tools.declares_delegate("assistant", "butler") is True
    assert tools.declares_delegate("assistant", "finance") is False
    assistant.delegates.append(NS(agent="finance"))
    assert tools.declares_delegate("assistant", "finance") is True
    assert tools.declares_delegate("nobody", "finance") is False


@pytest.mark.asyncio
async def test_configure_wires_secrets_ready(wired):
    # #423: the seam arrives through configure(), like routes_live; a
    # configure without the kwarg resets it (no stale gate across boots).
    pse.configure(
        dispatch=wired_dispatch(wired), notify_operator=wired_notify(wired),
        resolve_registry_entry=lambda plugin: wired["entry"],
        secrets_ready=lambda plugin: False,
    )
    _prompt()
    await _decide()
    await _drain_pending(wired)
    assert wired["dispatches"] == []
    assert pse.episodes()[0]["status"] == "pending"
    pse.configure(
        dispatch=wired_dispatch(wired), notify_operator=wired_notify(wired),
        resolve_registry_entry=lambda plugin: wired["entry"],
    )
    await _drain_pending(wired)                        # kwarg absent ⇒ no gate
    assert len(wired["dispatches"]) == 1


@pytest.mark.asyncio
async def test_blank_feed_gen_preserves_recorded_gen(wired):
    # impl r4 (Terra): a feed whose acks.get failed (gen="") must not
    # overwrite the durably-recorded generation.
    _prompt()
    pse.record_approval_sync(plugin="elevenlabs", artifact_id="art-1",
                             identity="id-a", gen="g7")
    await _decide(gen="")                              # blank async feed
    eps = pse.episodes("pending")
    assert len(eps) == 1
    assert eps[0]["approved_identities"] == ["id-a#g7"]


@pytest.mark.asyncio
async def test_open_round_preserves_open_member_nonce(wired):
    # impl r5 (Terra): a re-seal of an ALREADY-OPEN member keeps its nonce
    # (its consent keyboard is deduped and still carries the original
    # callback+nonce) — so a later deny/expiry from that keyboard is NOT
    # rejected as stale.
    n1 = _open(["id-a"])["id-a"]
    n2 = _open(["id-a"])["id-a"]      # reconcile re-fires while keyboard live
    assert n1 == n2
    # the retained keyboard's expiry (carrying n1) must decide the member
    await _decide(identity="id-a", approved=False, nonce=n1)
    assert any("was NOT run" in n for n in wired["notes"])


@pytest.mark.asyncio
async def test_open_round_fresh_nonce_after_decision(wired):
    # a member RE-OPENED after a terminal decision (old keyboard gone, fresh
    # keyboard posts) gets a FRESH nonce.
    n1 = _open(["id-a"])["id-a"]
    await _decide(identity="id-a", approved=False, nonce=n1)   # expired
    n2 = _open(["id-a"])["id-a"]                                # re-prompt
    assert n2 != n1
    assert pse._load()["rounds"]["elevenlabs"]["members"]["id-a"]["state"] \
        == "open"


@pytest.mark.asyncio
async def test_legacy_plugin_denial_is_silent(wired):
    # impl r6 (Terra): a plugin with NO casa.setupTool must settle silently
    # on the deny path too — no spurious "setup tool NOT run" note.
    # #451: expressed by the reconciler recording NO obligation for it.
    wired["entry"] = dict(wired["entry"], setup_tool=None)
    pse.open_round(plugin="gmail", artifact_id="art-1",
                   identities=["id-a", "id-b"])
    await _decide(plugin="gmail", identity="id-a", approved=True)
    await _decide(plugin="gmail", identity="id-b", approved=False)
    assert pse.episodes() == []
    assert wired["notes"] == []


@pytest.mark.asyncio
async def test_release_survives_an_unavailable_registry(wired):
    # impl r7 (Sol) pinned that a registry UNAVAILABLE at final approval must
    # not lose a declared plugin's setup. #451 makes that structural rather
    # than a retry: settlement no longer consults the registry at all, so the
    # obligation is RELEASED regardless and only the DISPATCH defers.
    pse.configure(
        dispatch=wired_dispatch(wired), notify_operator=wired_notify(wired),
        resolve_registry_entry=lambda p: None,        # unavailable
        ack_lookup=lambda i: None)
    _prompt()
    await _decide()
    assert len(_released()) == 1                       # released, not lost
    assert pse._load()["rounds"] == {}                 # round consumed
    assert wired["dispatches"] == []                   # but nothing dispatched
    # once the registry resolves, the SAME released obligation dispatches.
    pse.configure(
        dispatch=wired_dispatch(wired), notify_operator=wired_notify(wired),
        resolve_registry_entry=lambda p: wired["entry"],
        ack_lookup=lambda i: None)
    await pse._worker_pass()
    assert pse.episodes()[0]["status"] == "dispatched"


@pytest.mark.asyncio
async def test_persistently_unresolvable_obligation_dropped(wired, monkeypatch):
    # a plugin uninstalled after consent never resolves. #451 moves the bound
    # from settlement (which no longer resolves) to DISPATCH: the round is
    # consumed once, the obligation released, and the released obligation goes
    # stale after _MAX_RESOLVE_DEFERRALS rather than retrying forever.
    monkeypatch.setattr(pse, "_MAX_RESOLVE_DEFERRALS", 3)
    pse.configure(
        dispatch=wired_dispatch(wired), notify_operator=wired_notify(wired),
        resolve_registry_entry=lambda p: None, ack_lookup=lambda i: None)
    _prompt()
    await _decide()
    for _ in range(5):
        await pse._worker_pass()
    assert pse._load()["rounds"] == {}                # consumed, not retained
    assert pse.episodes()[0]["status"] == "stale"     # bounded
    assert wired["dispatches"] == []


@pytest.mark.asyncio
async def test_run_episode_unavailable_resolution_retries_not_stale(wired):
    # impl r8 (Sol+Terra): a durably-settled episode whose DISPATCH-time
    # resolution is transiently unavailable must NOT be marked stale — it
    # stays pending and dispatches on a later kick once resolution recovers.
    _prompt()
    await _decide()                                   # episode created (art-1)
    calls = {"n": 0}

    def flaky(plugin):
        calls["n"] += 1
        return None if calls["n"] == 1 else wired["entry"]

    pse.configure(
        dispatch=wired_dispatch(wired), notify_operator=wired_notify(wired),
        resolve_registry_entry=flaky)
    await _drain_pending(wired)                        # 1st resolve → None
    assert wired["dispatches"] == []
    ep = pse.episodes()[0]
    assert ep["status"] == "pending"                  # NOT stale
    assert ep["resolve_deferrals"] == 1
    await _drain_pending(wired)                        # 2nd resolve → entry
    assert len(wired["dispatches"]) == 1
    assert pse.episodes()[0]["status"] == "dispatched"


@pytest.mark.asyncio
async def test_run_episode_persistent_unresolve_goes_stale_bounded(wired, monkeypatch):
    monkeypatch.setattr(pse, "_MAX_RESOLVE_DEFERRALS", 3)
    _prompt()
    await _decide()
    pse.configure(
        dispatch=wired_dispatch(wired), notify_operator=wired_notify(wired),
        resolve_registry_entry=lambda p: None)
    for _ in range(5):
        await _drain_pending(wired)
    assert pse.episodes()[0]["status"] == "stale"
    assert wired["dispatches"] == []


@pytest.mark.asyncio
async def test_worker_pass_signals_retry_on_unavailable(wired):
    # impl r9 (Terra): a pass that DEFERS on transient unavailability returns
    # True so the worker schedules a delayed self-kick — recovery is not left
    # to a coalesced reconcile kick.
    _prompt()
    await _decide()
    pse.configure(
        dispatch=wired_dispatch(wired), notify_operator=wired_notify(wired),
        resolve_registry_entry=lambda p: None)     # always unavailable
    assert await pse._worker_pass() is True
    # a successful resolve dispatches and does NOT ask for retry
    pse.configure(
        dispatch=wired_dispatch(wired), notify_operator=wired_notify(wired),
        resolve_registry_entry=lambda p: wired["entry"])
    assert await pse._worker_pass() is False
    assert len(wired["dispatches"]) == 1


@pytest.mark.asyncio
async def test_schedule_retry_kicks_after_delay(wired, monkeypatch):
    # the delayed self-kick fires the Event after the (injected) backoff, so
    # the worker wakes without any external kick.
    import asyncio
    monkeypatch.setattr(pse, "_lock", None)
    monkeypatch.setattr(pse, "_kick", None)
    monkeypatch.setattr(pse, "_retry_task", None)
    slept = {"d": None}

    async def fake_sleep(d):
        slept["d"] = d

    pse.configure(
        dispatch=wired_dispatch(wired), notify_operator=wired_notify(wired),
        resolve_registry_entry=lambda p: wired["entry"], sleep=fake_sleep)
    assert not pse._kick.is_set()
    pse._schedule_retry(5.0)
    await asyncio.sleep(0)              # let the retry task run
    await asyncio.sleep(0)
    assert slept["d"] == 5.0
    assert pse._kick.is_set()          # woken with no external kick


@pytest.mark.asyncio
async def test_settlement_never_defers_on_an_unavailable_registry(wired):
    # #451: impl r10 added a settlement-path retry because settlement resolved
    # the registry and could defer with no pending episode to drive recovery.
    # Settlement no longer resolves anything, so there is nothing to defer —
    # the round is consumed exactly once and the obligation released.
    pse.configure(
        dispatch=wired_dispatch(wired), notify_operator=wired_notify(wired),
        resolve_registry_entry=lambda p: None,        # stays unavailable
        ack_lookup=lambda i: None)
    _prompt()
    await _decide()
    assert pse._load()["rounds"] == {}
    assert "settle_deferrals" not in json.dumps(pse._load())
    assert len(_released()) == 1


# ---------------------------------------------------------------------------
# #521 — execution-outcome correlation
# ---------------------------------------------------------------------------

_NS = "mcp__plugin_elevenlabs_elevenlabs__setup_elevenlabs_voicemail"


async def _dispatched(wired):
    """Settle + dispatch one resident-target episode; return its row."""
    _prompt()
    await _decide()
    await _drain_pending(wired)
    ep = pse.episodes()[0]
    assert ep["status"] == "dispatched"
    return ep


@pytest.mark.asyncio
async def test_dispatched_write_clears_last_error_and_binds_expected_tool(
        wired):
    # Issue #521 ask 2: the row used to carry a stale gate-hold message
    # ("waiting for live trigger route") into its terminal dispatched state.
    _prompt()
    await _decide()
    ep = _released()[0]
    pse._update_episode(ep["id"], last_error="waiting for live trigger route")
    await _drain_pending(wired)
    row = pse.episodes()[0]
    assert row["status"] == "dispatched"
    assert row["last_error"] == ""
    # Resident execution target: the dispatched session itself must carry
    # this exact namespaced tool — recorded for the outcome correlation.
    assert row["expected_tool"] == _NS


_COURIER = "mcp__casa-framework__delegate_to_agent"


@pytest.mark.asyncio
async def test_dispatch_stamps_the_role_the_obligation_is_for(wired):
    # #1015: the dispatch context carries `plugin_setup_target` beside the
    # marker — the resident for a resident row, the specialist for a courier
    # row — so the grant identity binds to the executing role it names.
    await _dispatched(wired)
    _role, _text, context = wired["dispatches"][-1]
    assert (context["synthetic"], context["plugin_setup_target"]) == (
        "plugin_setup", "assistant")
    wired["entry"]["targets"] = ["specialist:finance"]
    pse._save({"episodes": []})
    await _dispatched(wired)
    role, text, context = wired["dispatches"][-1]
    assert role == "assistant" and "finance" in text
    assert context["plugin_setup_target"] == "finance"


@pytest.mark.asyncio
async def test_specialist_dispatch_binds_no_expected_tool(wired):
    # The assistant is only a delegation COURIER for a specialist target;
    # its own session never carries the tool, so no availability claim can
    # be made about the SETUP tool in the dispatched session. #1010: what the
    # courier session DOES carry is the delegation tool, recorded on its own
    # key so the outcome report can tell "delegated" from "could not".
    wired["entry"]["targets"] = ["specialist:finance"]
    await _dispatched(wired)
    row = pse.episodes()[0]
    assert row["expected_tool"] == ""
    assert row["courier_tool"] == _COURIER
    assert row["courier_target"] == "finance"


@pytest.mark.asyncio
async def test_courier_row_never_enters_the_evidence_watch(wired):
    # The delegation tool must never become a name an ordinary turn's tool
    # result can settle a row through (INV-PLUG-023 excludes specialist
    # targets): the watch is keyed on expected_tool alone.
    wired["entry"]["targets"] = ["specialist:finance"]
    await _dispatched(wired)
    row = pse.episodes()[0]
    assert row["courier_tool"] == _COURIER          # precondition: recorded
    assert _COURIER not in pse._watch_from(pse._load())
    pse.settle_from_tool_evidence(
        role="assistant", tool=_COURIER, invoked_at=row["released_ts"] + 1,
        binding={"elevenlabs": "art-1"})
    assert "settled_by" not in pse.episodes()[0]
    # Reach control (diff r1, Astra S2): the same name DOES drive the courier
    # outcome path — an errored delegation flips the row — so a deleted
    # correlation cannot pass this test by no-op.
    pse.report_dispatch_outcome(
        row["id"], tools_used_ok=set(), tools_attempted={_COURIER},
        available_tools={_COURIER})
    assert pse.episodes()[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_report_tool_ran_keeps_episode_consumed(wired):
    ep = await _dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok={_NS}, tools_attempted={_NS},
        available_tools={_NS})
    assert pse.episodes()[0]["status"] == "dispatched"


@pytest.mark.asyncio
async def test_report_tool_available_unattempted_marks_retryable(wired):
    # #1012: a tool the init listed that the turn never called evidences
    # nothing. The report runs before the reply is admitted or delivered, so
    # "the agent's reply told the operator" was never a fact it could see.
    ep = await _dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted=set(),
        available_tools={_NS, "Read"})
    row = pse.episodes()[0]
    assert row["status"] == "pending"
    assert row["gate"] == "released"
    assert row["execution_retries"] == 1
    assert "dispatch_outcome" not in row


@pytest.mark.asyncio
async def test_report_tool_absent_marks_retryable(wired):
    # The observed live failure (#521): cold-connect session after agent
    # reconstruction, plugin MCP server absent — the turn ends with zero
    # tool uses and an init list without the tool.
    ep = await _dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted=set(),
        available_tools={"Read"})
    row = pse.episodes()[0]
    assert row["status"] == "pending"
    assert row["gate"] == "released"        # verdict already earned — kept
    assert row["execution_retries"] == 1
    assert row["attempts"] == 0             # bus-retry budget restored
    assert "setup tool" in row["last_error"]


@pytest.mark.asyncio
async def test_report_all_errors_overrides_availability(wired):
    # Sol design r1: a tool the init LISTS can still be categorically
    # uncallable in the turn (denied / erroring server). An attempted call
    # whose every observed result is an error outranks the availability
    # listing — the turn did not run the tool.
    ep = await _dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted={_NS},
        available_tools={_NS})
    assert pse.episodes()[0]["status"] == "pending"
    assert pse.episodes()[0]["execution_retries"] == 1


@pytest.mark.asyncio
async def test_report_unknown_availability_unattempted_marks_retryable(wired):
    # Warm-reuse session: no init replay, no attempt — availability UNKNOWN.
    # Fail toward the invariant (bounded), never toward silent consumption.
    ep = await _dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted=set(),
        available_tools=None)
    assert pse.episodes()[0]["status"] == "pending"


async def _courier_dispatched(wired):
    wired["entry"]["targets"] = ["specialist:finance"]
    return await _dispatched(wired)


@pytest.mark.asyncio
async def test_report_courier_delegation_errored_marks_retryable(wired):
    # #1010, the observed production shape: the courier's delegate_to_agent
    # call was refused (delegation_not_declared) — attempted, every result an
    # error. The row used to rest consumed for good; it returns to pending
    # with its verdict kept, exactly as a resident row does.
    ep = await _courier_dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted={_COURIER},
        available_tools={_COURIER, "Read"})
    row = pse.episodes()[0]
    assert row["status"] == "pending"
    assert row["gate"] == "released"
    assert row["execution_retries"] == 1
    assert row["attempts"] == 0
    assert "finance" in row["last_error"]


@pytest.mark.asyncio
async def test_report_courier_delegation_absent_marks_retryable(wired):
    # The delegation tool missing from the courier session's init list, or
    # availability unknown (warm reuse): not evidenced, bounded retry.
    ep = await _courier_dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted=set(),
        available_tools={"Read"})
    assert pse.episodes()[0]["status"] == "pending"
    await _drain_pending(wired)
    assert pse.episodes()[0]["status"] == "dispatched"
    pse.report_dispatch_outcome(
        pse.episodes()[0]["id"], tools_used_ok=set(), tools_attempted=set(),
        available_tools=None)
    assert pse.episodes()[0]["status"] == "pending"
    assert pse.episodes()[0]["execution_retries"] == 2


@pytest.mark.asyncio
async def test_report_courier_delegation_ran_keeps_episode_consumed(wired):
    # A non-error delegation result: the specialist's own reply reports the
    # setup result (delivery-only semantics, disclosed).
    ep = await _courier_dispatched(wired)
    # Negative control first (diff r1, Astra S2): an errored delegation
    # flips this very row, so the success below is a decision, not a no-op.
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted={_COURIER},
        available_tools={_COURIER})
    assert pse.episodes()[0]["status"] == "pending"
    await _drain_pending(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok={_COURIER}, tools_attempted={_COURIER},
        available_tools={_COURIER}, delegated_ok_targets={"finance"})
    assert pse.episodes()[0]["status"] == "dispatched"
    assert pse.episodes()[0]["execution_retries"] == 1


@pytest.mark.asyncio
async def test_untracked_dispatched_row_is_retired_visibly_not_redispatched(
        wired):
    # Diff r4, Terra S1: a row dispatched by a version that recorded no
    # outcome key (a pre-courier-keys specialist row) can never be settled
    # or reported on. Leaving it was a silent spend; re-arming it would be an
    # evidence-free second run against an external service. It is retired:
    # failed with a reason naming the manual run, in health, told once.
    ep = await _courier_dispatched(wired)
    # Strip the keys the older dispatch never wrote — the row exactly as a
    # v0.316.0 store holds it.
    data = pse._load()
    legacy = pse._row_by_id(data, ep["id"])
    del legacy["courier_tool"], legacy["courier_target"]
    pse._save(data)
    assert "courier_tool" not in pse.episodes()[0]
    before = len(wired["dispatches"])
    await pse._worker_pass()
    row = pse.episodes()[0]
    assert row["status"] == "failed"
    assert "outcome could be tracked" in row["last_error"]
    assert len(wired["dispatches"]) == before             # never re-dispatched
    assert sum("outcome could be tracked" in n for n in wired["notes"]) == 1
    assert [i["episode"] for i in pse.health_issues()] == [row["id"]]
    await pse._worker_pass()                               # idempotent
    assert sum("outcome could be tracked" in n for n in wired["notes"]) == 1
    # A successful target-matched report can no longer touch it either.
    pse.report_dispatch_outcome(
        row["id"], tools_used_ok={_COURIER}, tools_attempted={_COURIER},
        available_tools={_COURIER}, delegated_ok_targets={"finance"})
    assert pse.episodes()[0]["status"] == "failed"


@pytest.mark.asyncio
async def test_tracked_and_settled_dispatched_rows_are_not_retired(wired):
    # A keyed courier row and a resident row with its expected tool are
    # tracked; a settled row is authoritative. None is touched by the sweep.
    ep = await _courier_dispatched(wired)
    await pse._worker_pass()
    assert pse.episodes()[0]["status"] == "dispatched"
    pse._update_episode(ep["id"], courier_tool="", expected_tool="",
                        settled_by="turn_evidence")
    await pse._worker_pass()
    assert pse.episodes()[0]["status"] == "dispatched"
    assert wired["notes"] == []


@pytest.mark.asyncio
async def test_report_courier_delegation_to_another_agent_marks_retryable(
        wired):
    # Diff r3, Astra S1: the intended specialist refused, a later delegation
    # to some other agent succeeded, the courier replied with silence. A
    # non-error delegation result by TOOL NAME used to consume the row; only
    # one to the row's own target may.
    ep = await _courier_dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok={_COURIER}, tools_attempted={_COURIER},
        available_tools={_COURIER}, delegated_ok_targets={"weather"})
    row = pse.episodes()[0]
    assert row["status"] == "pending"
    assert row["execution_retries"] == 1
    # And with no target evidence at all (a caller that passes none).
    await _drain_pending(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok={_COURIER}, tools_attempted={_COURIER},
        available_tools={_COURIER})
    assert pse.episodes()[0]["status"] == "pending"
    assert pse.episodes()[0]["execution_retries"] == 2


@pytest.mark.asyncio
async def test_listed_uncalled_resident_retries_to_exhaustion(wired):
    # #1012: a listed-but-uncalled resident setup tool evidences nothing. The
    # report runs from the turn's `finally`, before the reply is admitted or
    # delivered, so a silent, empty, undelivered and delivered reply all hand
    # it these same inputs: the row returns to pending under the bounded
    # budget, a later worker pass re-dispatches, exhaustion stops it.
    import asyncio
    ep = await _dispatched(wired)
    expected = [
        # retries, pending, failed, dispatches, notes, dispatches after pass
        (1, 1, 0, 1, 0, 2),
        (2, 1, 0, 2, 0, 3),
        (3, 0, 1, 3, 1, 3),
    ]
    for retries, pending, failed, sent, notes, sent_after in expected:
        pse.report_dispatch_outcome(
            ep["id"], tools_used_ok=set(), tools_attempted=set(),
            available_tools={_NS, "Read"})
        await asyncio.sleep(0)  # let a scheduled exhaustion note run
        rows = pse.episodes()
        assert int(rows[0].get("execution_retries") or 0) == retries
        assert len(pse.episodes("pending")) == pending
        assert sum(r.get("gate") == "released" for r in rows) == 1
        assert len(pse.episodes("failed")) == failed
        assert len(wired["dispatches"]) == sent
        assert len(wired["notes"]) == notes
        await pse._worker_pass()
        assert len(wired["dispatches"]) == sent_after


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["resident", "courier"])
async def test_consumed_dispatch_sentence(wired, arm):
    # #1183: a consumed obligation must stop reading as in flight. Only the
    # resident arm evidenced a setup-tool result; the courier arm evidenced a
    # delegation to its own target, never the specialist's run.
    from tools import _episode_sentence
    if arm == "resident":
        ep = await _dispatched(wired)
        inputs = dict(tools_used_ok={_NS}, tools_attempted={_NS},
                      available_tools={_NS}, delegated_ok_targets=set())
    else:
        ep = await _courier_dispatched(wired)
        inputs = dict(tools_used_ok={_COURIER}, tools_attempted={_COURIER},
                      available_tools={_COURIER},
                      delegated_ok_targets={"finance"})
    assert _episode_sentence(pse.episodes()[0]).count(
        "setup is running") == 1
    pse.report_dispatch_outcome(ep["id"], **inputs)
    line = _episode_sentence(pse.episodes()[0])
    assert line.count("setup is running") == 0
    assert line.count("setup ran") == (1 if arm == "resident" else 0)
    assert line.count("setup was handed to 'finance'") == (
        0 if arm == "resident" else 1)
    await pse._worker_pass()
    assert len(wired["dispatches"]) == 1
    assert int(pse.episodes()[0].get("execution_retries") or 0) == 0
    assert len(wired["notes"]) == 0
    pse._update_episode(ep["id"], settled_by="turn_evidence",
                        settled_role="finance")
    line = _episode_sentence(pse.episodes()[0])
    assert line.count("setup ran ('finance' ran the setup tool itself)") == 1


@pytest.mark.asyncio
async def test_report_courier_tool_available_unattempted_marks_retryable(wired):
    # Diff rounds 1 and 2 (Astra S1 twice, same shape): the resident rule
    # "listed but uncalled ⇒ consumed" leaked a silent spend through a
    # cancelled turn, then through a silent or undelivered reply. For a
    # courier the rule is CUT: a delegation tool the assistant did not call
    # evidences nothing (and, since #1012, for a resident tool too).
    ep = await _courier_dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted=set(),
        available_tools={_COURIER, "Read"})
    row = pse.episodes()[0]
    assert row["status"] == "pending"
    assert row["execution_retries"] == 1
    await _drain_pending(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted=set(),
        available_tools={_COURIER, "Read"})
    assert pse.episodes()[0]["status"] == "pending"
    assert pse.episodes()[0]["execution_retries"] == 2
    # Positive control: the one thing that consumes a courier row.
    await _drain_pending(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok={_COURIER}, tools_attempted={_COURIER},
        available_tools={_COURIER}, delegated_ok_targets={"finance"})
    assert pse.episodes()[0]["status"] == "dispatched"


@pytest.mark.asyncio
async def test_report_uncompleted_turn_with_a_result_keeps_consumed(wired):
    # A positive result collected before a cancel or raise still counts (the
    # tool DID run): the caller reports whatever evidence it holds from its
    # `finally`, and the store needs no completion fact to consume on it.
    ep = await _dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok={_NS}, tools_attempted={_NS},
        available_tools={_NS})
    row = pse.episodes()[0]
    assert row["status"] == "dispatched"
    assert row["dispatch_outcome"] == "tool_ran"


@pytest.mark.asyncio
async def test_dispatch_outcome_mark_is_status_only(wired):
    # #1183: the consuming mark is read by the status tool alone. A marked row
    # stays owed to a re-delivered dispatched turn, stays in the evidence
    # watch, is not retired as untracked, and keeps losing to turn evidence.
    ep = await _dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok={_NS}, tools_attempted={_NS},
        available_tools={_NS})
    row = pse.episodes()[0]
    assert row["dispatch_outcome"] == "tool_ran"
    assert "settled_by" not in row
    assert pse.dispatch_still_owed(ep["id"]) is True
    assert _NS in pse._watch_from(pse._load())
    await pse._worker_pass()
    assert pse.episodes()[0]["status"] == "dispatched"
    assert len(wired["dispatches"]) == 1 and wired["notes"] == []


@pytest.mark.asyncio
async def test_dispatch_outcome_mark_is_dropped_when_a_report_reopens(wired):
    # A later non-evidenced report on the same id (a re-delivered dispatched
    # turn that ran nothing) returns the row to pending; it must not keep a
    # mark claiming an earlier consumption, nor carry it once failed.
    from tools import _episode_sentence
    ep = await _dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok={_NS}, tools_attempted={_NS},
        available_tools={_NS})
    assert pse.episodes()[0]["dispatch_outcome"] == "tool_ran"
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted={_NS},
        available_tools={_NS})
    row = pse.episodes()[0]
    assert row["status"] == "pending" and "dispatch_outcome" not in row
    await _drain_pending(wired)
    pse._update_episode(ep["id"], dispatch_outcome="tool_ran",
                        execution_retries=2)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted=set(),
        available_tools=None)
    row = pse.episodes()[0]
    assert row["status"] == "failed" and "dispatch_outcome" not in row
    assert "setup ran" not in _episode_sentence(row)


@pytest.mark.asyncio
async def test_courier_retryable_row_redispatches_and_keeps_counter(wired):
    ep = await _courier_dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted={_COURIER},
        available_tools={_COURIER})
    await _drain_pending(wired)
    row = pse.episodes()[0]
    assert row["status"] == "dispatched"
    assert row["id"] == ep["id"]
    assert row["execution_retries"] == 1
    assert row["courier_tool"] == _COURIER
    assert len(wired["dispatches"]) == 2
    assert wired["dispatches"][1][0] == "assistant"


@pytest.mark.asyncio
async def test_courier_execution_retries_exhaust_to_failed_with_note(wired):
    import asyncio
    ep = await _courier_dispatched(wired)
    for i in range(1, 3):
        pse.report_dispatch_outcome(
            ep["id"], tools_used_ok=set(), tools_attempted={_COURIER},
            available_tools={_COURIER})
        assert pse.episodes()[0]["execution_retries"] == i
        await _drain_pending(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted={_COURIER},
        available_tools={_COURIER})
    row = pse.episodes()[0]
    assert row["status"] == "failed"
    assert row["execution_retries"] == 3
    await asyncio.sleep(0)
    # The note names the delegation that could not be made, not a tool the
    # assistant's session never carried.
    assert sum("finance" in n and "delegate" in n for n in wired["notes"]) == 1


@pytest.mark.asyncio
async def test_report_non_dispatched_row_is_noop(wired):
    # Sol diff r1 hardening: give the pending row an expected_tool so this
    # pins the STATUS guard specifically — without it, dropping the guard
    # would still no-op on the (dispatch-only) expected_tool being absent.
    _prompt()
    await _decide()
    ep = _released()[0]
    pse._update_episode(ep["id"], expected_tool=_NS)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted=set(),
        available_tools=set())
    assert pse.episodes()[0]["status"] == "pending"
    assert "execution_retries" not in pse.episodes()[0]


@pytest.mark.asyncio
async def test_report_unknown_episode_is_noop(wired):
    await _dispatched(wired)
    pse.report_dispatch_outcome(
        "no-such-id", tools_used_ok=set(), tools_attempted=set(),
        available_tools=set())
    assert pse.episodes()[0]["status"] == "dispatched"


@pytest.mark.asyncio
async def test_retryable_row_redispatches_and_keeps_counter(wired):
    ep = await _dispatched(wired)
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted=set(),
        available_tools=set())
    assert pse.episodes()[0]["execution_retries"] == 1
    await _drain_pending(wired)             # the next kick re-dispatches
    row = pse.episodes()[0]
    assert row["status"] == "dispatched"
    assert row["id"] == ep["id"]            # same obligation, not a re-arm
    assert row["execution_retries"] == 1    # dispatch write must not reset it
    assert len(wired["dispatches"]) == 2


@pytest.mark.asyncio
async def test_execution_retries_exhaust_to_failed_with_note(wired):
    import asyncio
    ep = await _dispatched(wired)
    for i in range(1, 3):
        pse.report_dispatch_outcome(
            ep["id"], tools_used_ok=set(), tools_attempted=set(),
            available_tools=set())
        assert pse.episodes()[0]["status"] == "pending"
        assert pse.episodes()[0]["execution_retries"] == i
        await _drain_pending(wired)
        assert pse.episodes()[0]["status"] == "dispatched"
    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted=set(),
        available_tools=set())
    row = pse.episodes()[0]
    assert row["status"] == "failed"
    assert row["execution_retries"] == 3
    await asyncio.sleep(0)                  # note is scheduled, not awaited
    assert any("manually" in n for n in wired["notes"])


# --- #653: a removed plugin's setup history is not a standing health issue --

def _regen_into(monkeypatch, health, *, registered, extras=(), artifact="art-1"):
    """Run the real ``tools._regenerate_plugin_health`` against *health*, with
    a registry that lists exactly *registered* (None ⇒ an INVALID registry).

    Only the inputs this station does not own are faked: the resolver, the
    registry, and the three reconciler recomputations. The setup-episode merge
    under test is the production one, reading the real durable store.
    """
    import plugin_registry
    import tools

    monkeypatch.setattr(tools, "_PLUGIN_HEALTH_PATH", health)
    monkeypatch.setattr(plugin_registry, "resolve_all",
                        lambda: SimpleNamespace(issues=[], warnings=[]))
    monkeypatch.setattr(
        plugin_registry, "load_registry",
        lambda *a, **k: SimpleNamespace(
            raw={"schema_version": 1, "plugins": []},
            valid=registered is not None,
            entries=[{"name": n, "targets": [], "artifact_id": artifact}
                     for n in (registered or [])]))
    for mod_name in ("trigger_reconcile", "callback_reconcile",
                     "event_reconcile"):
        monkeypatch.setattr(__import__(mod_name), "current_issues", lambda: [])
    # A registered plugin is also graded by the runtime verify lane; keep it
    # ready so the counts below describe the setup lane alone.
    monkeypatch.setattr(tools, "_tool_verify_plugin_state",
                        lambda **k: {"ready": True, "targets": []})
    tools._regenerate_plugin_health(list(extras))
    import plugin_health
    return plugin_health.load_report(health)


def _setup_rows(report, plugin="elevenlabs"):
    return [d for d in report["issues"]
            if d["stage"] == "setup" and d["name"] == plugin]


@pytest.mark.asyncio
async def test_removed_plugin_setup_failure_stops_standing_and_can_recur(
        wired, monkeypatch, tmp_path):
    """#653: the setup-episode merge appended every ``health_issues()`` row with
    no registration filter, so a plugin the operator REMOVED kept a standing
    health issue — and its notification — until the 72h decay.

    The whole sequence is asserted on counts, because the interesting failure is
    a row that lingers and a fingerprint that outlives it: removal must clear
    the row AND its mark, so that a reinstall which fails again is announceable
    exactly once more.
    """
    import plugin_health
    health = tmp_path / "health.json"

    _prompt()
    await _decide()
    pse._update_episode(pse.episodes()[0]["id"], status="failed",
                        last_error="ambiguous server binding")

    # Registered and failed: it stands, and it is announceable.
    r1 = _regen_into(monkeypatch, health, registered=["elevenlabs"])
    assert len(_setup_rows(r1)) == 1
    fp = _setup_rows(r1)[0]["fingerprint"]
    assert len(plugin_health.new_fingerprints(r1)) == 1
    plugin_health.mark_notified([fp], path=health,
                                generation=r1["generation"])
    assert len(plugin_health.load_report(health)["notified_fingerprints"]) == 1

    # Removed from a VALID registry: the row goes, and so does its mark.
    r2 = _regen_into(monkeypatch, health, registered=[])
    assert len(_setup_rows(r2)) == 0
    assert len(r2["notified_fingerprints"]) == 0
    # The durable episode itself is untouched — only the health projection.
    assert len(pse.episodes()) == 1

    # Reinstalled and failing again: exactly one new announcement, not zero.
    r3 = _regen_into(monkeypatch, health, registered=["elevenlabs"])
    assert len(_setup_rows(r3)) == 1
    assert len(plugin_health.new_fingerprints(r3)) == 1


@pytest.mark.asyncio
async def test_an_invalid_registry_erases_no_setup_row(wired, monkeypatch,
                                                       tmp_path):
    """The filter must FAIL OPEN. A torn or unreadable registry read yields an
    empty registered-name set, and a filter that consulted it anyway would erase
    every setup row in the report — the #653 defect, relocated and worse. The
    guard is that the filter runs only under the same ``reg.valid`` that builds
    the name map at all.
    """
    health = tmp_path / "health.json"
    _prompt()
    await _decide()
    pse._update_episode(pse.episodes()[0]["id"], status="failed",
                        last_error="ambiguous server binding")

    report = _regen_into(monkeypatch, health, registered=None)   # invalid
    assert len(_setup_rows(report)) == 1


@pytest.mark.asyncio
async def test_the_filter_touches_only_the_setup_merge(wired, monkeypatch,
                                                       tmp_path):
    """Rows from every OTHER lane survive a valid registry that lists none of
    them: a carried-forward extra for an unregistered plugin is exactly the
    shape the D2/B3 carry-forward rule exists to preserve.
    """
    from plugin_registry import PluginIssue
    health = tmp_path / "health.json"
    _prompt()
    await _decide()
    pse._update_episode(pse.episodes()[0]["id"], status="failed",
                        last_error="ambiguous server binding")

    extra = PluginIssue(name="gone-plugin", target=None, stage="reload",
                        reason_code="reload_required")
    report = _regen_into(monkeypatch, health, registered=["elevenlabs"],
                         extras=[extra])
    assert len(_setup_rows(report)) == 1
    assert len([d for d in report["issues"]
                if d["name"] == "gone-plugin"]) == 1


@pytest.mark.asyncio
async def test_a_reinstall_at_a_new_artifact_does_not_resurrect_the_old_failure(
        wired, monkeypatch, tmp_path):
    """Review r1 S2, and a defect the #653 filter introduced on its own: a
    terminal `failed` episode is never superseded (supersession only restages a
    pending or dispatched one) and `retire_for_removed` leaves it alone, so it
    outlives both its artifact and the installation.

    Removing the plugin correctly clears the row AND prunes its notification
    mark. Reinstalling at a NEW artifact inside the 72h decay window then
    matched on name alone, so the OLD artifact's failure re-entered health —
    and, its mark having been pruned, announced afresh as though the new
    install had failed. Name is not enough; the obligation must be this
    artifact's.

    #928 (r5): the SAME artifact reinstalled is no longer a failure that
    merely stands — the first sweep that resolves it re-arms the obligation,
    and the projection then shows setup as owed, not as failed.
    """
    import plugin_health
    health = tmp_path / "health.json"

    _prompt()
    await _decide()
    pse._update_episode(pse.episodes()[0]["id"], status="failed",
                        last_error="ambiguous server binding")

    r1 = _regen_into(monkeypatch, health, registered=["elevenlabs"],
                     artifact="art-1")
    assert len(_setup_rows(r1)) == 1
    plugin_health.mark_notified([_setup_rows(r1)[0]["fingerprint"]],
                                path=health, generation=r1["generation"])

    pse.retire_for_removed("elevenlabs")     # what plugin_remove does (#928)
    r2 = _regen_into(monkeypatch, health, registered=[])          # removed
    assert len(_setup_rows(r2)) == 0
    assert len(r2["notified_fingerprints"]) == 0

    # Reinstalled at a DIFFERENT artifact: the old obligation is not this
    # installation's, so it neither stands nor announces.
    r3 = _regen_into(monkeypatch, health, registered=["elevenlabs"],
                     artifact="art-2")
    assert len(_setup_rows(r3)) == 0
    assert len(plugin_health.new_fingerprints(r3)) == 0

    # The SAME artifact reinstalled, projected BEFORE any sweep has run: the
    # row still stands, as the failed row it is — the projection alone re-arms
    # nothing, which is what keeps the filter from being a mute. (The sweep
    # below is what changes it; #928.)
    r4 = _regen_into(monkeypatch, health, registered=["elevenlabs"],
                     artifact="art-1")
    assert len(_setup_rows(r4)) == 1
    assert len(plugin_health.new_fingerprints(r4)) == 1

    # r5 (#928): the first sweep that resolves the same artifact re-arms the
    # obligation, and health now says setup is OWED — one pending row, no
    # failed row, one newly announceable fingerprint.
    assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                 consent_pending=False) is True
    r5 = _regen_into(monkeypatch, health, registered=["elevenlabs"],
                     artifact="art-1")
    rows = _setup_rows(r5)
    assert len(rows) == 1
    assert len([d for d in rows
                if d["reason_code"] == "setup_episode_pending"]) == 1
    assert len(plugin_health.new_fingerprints(r5)) == 1


@pytest.mark.asyncio
async def test_an_unattributable_artifact_fails_open_on_either_side(
        wired, monkeypatch, tmp_path):
    """Fail open, both directions: a row or a registry entry carrying no
    artifact_id cannot be judged stale, so it stands rather than being erased
    on a guess."""
    health = tmp_path / "health.json"
    _prompt()
    await _decide()
    ep = pse.episodes()[0]
    pse._update_episode(ep["id"], status="failed", last_error="x")

    # Entry has no artifact_id.
    assert len(_setup_rows(_regen_into(monkeypatch, health,
                                       registered=["elevenlabs"],
                                       artifact=None))) == 1
    # Row has no artifact_id.
    data = pse._load()
    data["episodes"][0]["artifact_id"] = None
    pse._save(data)
    assert len(_setup_rows(_regen_into(monkeypatch, health,
                                       registered=["elevenlabs"],
                                       artifact="art-9"))) == 1


# ---------------------------------------------------------------------------
# #747 / INV-PLUG-015 — a damaged store is DISCLOSED, live, after a writer has
# replaced it, and until the disclosure decays. Real files, real STORE_PATH,
# the real status tool; never the ``episodes`` double the status-tool suite
# installs (it is why the defect shipped).
# ---------------------------------------------------------------------------

_T0 = 1_700_000_000.0


def _valid_row(plugin, *, artifact="art-1", updated=_T0 - 30):
    return {"id": f"e-{plugin}", "plugin": plugin, "artifact_id": artifact,
            "gen": 1, "status": "failed", "gate": "released", "attempts": 1,
            "execution_retries": 0, "resolve_deferrals": 0,
            "approved_identities": [], "created_ts": updated - 60,
            "updated_ts": updated, "last_error": f"{plugin} boom"}


def _write_store(path, episodes, **extra):
    doc = {"schema_version": 4, "rounds": {}, "episodes": episodes, **extra}
    path.write_text(json.dumps(doc), encoding="utf-8")


def _global_rows(report):
    return [d for d in report["issues"] if d["name"] == "*"]


@pytest.mark.asyncio
async def test_damaged_setup_history_is_disclosed_live_after_reset_and_until_decay(
        tmp_path, monkeypatch):
    """The store is read by eleven sites and reset to empty on ANY failure; the
    status tool and the standing report then see a successful read of zero rows
    and cannot tell damage from a box where no setup ever ran. Every writer
    then overwrites the damaged file with a valid empty one, so the damage is
    also erased before anything reports it. Pins: live damage is disclosed on
    both surfaces; a real writer carries the fact of the reset into the
    replacement store; the disclosure persists for the health decay window and
    then clears; readable rows survive a partial read; a directory reads as
    unreadable, not malformed; a reset record that is not well-formed is
    ignored and pruned."""
    import agent as agent_mod
    import plugin_health
    import tools

    store = tmp_path / "plugin-setup-episodes.json"
    health = tmp_path / "plugin-health.json"
    monkeypatch.setattr(pse, "STORE_PATH", store)
    monkeypatch.setattr(tools, "_PLUGIN_HEALTH_PATH", str(health))
    monkeypatch.setattr(agent_mod, "active_runtime", None, raising=False)
    clock = {"t": _T0}
    monkeypatch.setattr(pse, "_now", lambda: clock["t"])
    health.write_text(json.dumps({"schema_version": 1, "issues": [],
                                  "warnings": [], "notified_fingerprints": []}),
                      encoding="utf-8")

    async def _status():
        out = await tools.plugin_status.handler({})
        return json.loads(out["content"][0]["text"])

    # 1. Absent: ordinary, silent, exactly three keys.
    assert not store.exists()
    assert await _status() == {"ok": True, "standing": [], "history": []}
    assert pse.health_issues() == []

    # 2. Live malformed store: the status assertion comes FIRST so the base
    #    fails behaviourally (it answers the healthy-empty envelope).
    store.write_bytes(b'{"schema_version":4,')
    status = await _status()
    assert status["ok"] is True
    assert status["history"] == []
    assert status["history_unavailable"] == (
        "the plugin setup history could not be read (malformed), "
        "so the entries below are not the full record")
    assert store.read_bytes() == b'{"schema_version":4,'   # read-only tool
    read = pse.read_episodes()
    assert read.rows == []
    assert read.damage == "malformed"
    assert read.reset == {"damage": "malformed", "ts": _T0}
    assert pse.health_issues() == [{
        "kind": "setup_history_unavailable", "plugin": "*",
        "artifact_id": None, "episode": None,
        "detail": ("the plugin setup history could not be read; "
                   "entries recorded before the damage are lost")}]
    r_live = _regen_into(monkeypatch, health, registered=[])
    assert len(r_live["issues"]) == 1
    live_row = r_live["issues"][0]
    assert (live_row["name"], live_row["target"], live_row["stage"],
            live_row["reason_code"], live_row["artifact_id"]) == (
        "*", None, "setup", "setup_history_unavailable", None)

    # 3. A REAL writer replaces the damaged file and carries the reset with it.
    assert pse.open_round(plugin="writer", artifact_id="a", identities=[]) == {}
    disk = json.loads(store.read_text(encoding="utf-8"))
    assert disk["schema_version"] == 4
    assert disk["reset"] == {"damage": "malformed", "ts": _T0}
    read = pse.read_episodes()
    assert read.damage == "reset"
    assert read.reset == {"damage": "malformed", "ts": _T0}
    status = await _status()
    assert status["history"] == []
    assert status["history_unavailable"] == (
        "the plugin setup history was reset after malformed damage at "
        "2023-11-14T22:13:20+00:00, so entries recorded before then are lost, "
        "so the entries below are not the full record")
    r_reset = _regen_into(monkeypatch, health, registered=[])
    assert len(r_reset["issues"]) == 1
    assert r_reset["issues"][0]["fingerprint"] == live_row["fingerprint"]
    assert r_reset["issues"][0]["detail"] == live_row["detail"]

    # 4. Partial read: readable rows survive, the loss is disclosed ONCE.
    partial = tmp_path / "partial.json"
    monkeypatch.setattr(pse, "STORE_PATH", partial)
    a, b = _valid_row("a"), _valid_row("b")
    _write_store(partial, [a, "junk", b])
    read = pse.read_episodes()
    assert read.rows == [a, b]
    assert read.damage == "incomplete"
    assert read.reset["damage"] == "incomplete"
    assert pse.open_round(plugin="writer", artifact_id="a", identities=[]) == {}
    disk = json.loads(partial.read_text(encoding="utf-8"))
    assert disk["episodes"] == [a, b]
    assert disk["reset"] == {"damage": "incomplete", "ts": _T0}
    status = await _status()
    assert len(status["history"]) == 2
    assert "history_unavailable" in status
    r_partial = _regen_into(monkeypatch, health, registered=["a", "b"])
    assert len(_global_rows(r_partial)) == 1
    assert len([d for d in r_partial["issues"] if d["stage"] == "setup"]) == 3

    # 5. A directory is UNREADABLE, never relabelled malformed.
    as_dir = tmp_path / "store-is-a-dir"
    as_dir.mkdir()
    monkeypatch.setattr(pse, "STORE_PATH", as_dir)
    assert pse.read_episodes().damage == "unreadable"
    assert "history_unavailable" in await _status()
    assert [r["kind"] for r in pse.health_issues()] == [
        "setup_history_unavailable"]

    # 6. Decay: the persisted reset stops being reported after the health
    #    window, and the next writer prunes the record.
    monkeypatch.setattr(pse, "STORE_PATH", store)
    clock["t"] = _T0 + pse._HEALTH_DECAY_S + 1
    assert pse.read_episodes().damage is None
    assert pse.health_issues() == []
    r_decayed = _regen_into(monkeypatch, health, registered=[])
    assert r_decayed["issues"] == []
    assert await _status() == {"ok": True, "standing": [], "history": []}
    assert pse.open_round(plugin="writer", artifact_id="a", identities=[]) == {}
    assert "reset" not in json.loads(store.read_text(encoding="utf-8"))

    # 7. A reset record that is not well-formed is ignored and pruned.
    clock["t"] = _T0
    bad = tmp_path / "bad-reset.json"
    monkeypatch.setattr(pse, "STORE_PATH", bad)
    for record in ({"damage": "weird", "ts": _T0},
                   {"damage": "malformed", "ts": True},
                   {"damage": "malformed", "ts": float("nan")},
                   {"damage": "malformed", "ts": float("inf")},
                   {"damage": "malformed", "ts": float("-inf")},
                   {"damage": "malformed", "ts": 1e18},
                   "not-a-mapping"):
        _write_store(bad, [], reset=record)
        read = pse.read_episodes()
        assert read.damage is None, record
        assert read.reset is None, record
        assert pse.open_round(plugin="w", artifact_id="a", identities=[]) == {}
        assert "reset" not in json.loads(bad.read_text(encoding="utf-8")), record
    assert clock["t"] == _T0
    assert plugin_health.load_report(health) is not None


@pytest.mark.asyncio
async def test_undecodable_store_bytes_are_malformed_never_a_raise(
        tmp_path, monkeypatch):
    """Review round 1 (sol): `UnicodeDecodeError` is a `ValueError`, not an
    `OSError`, so a decode outside the malformed guard let bytes that are not
    UTF-8 RAISE out of `_load()` — which the base never did — and the health
    merge's own guard then swallowed the raise, publishing no global row while
    the writer left the damaged file in place. Pins both surfaces and the
    writer's replacement for that exact byte shape."""
    import agent as agent_mod
    import tools

    store = tmp_path / "plugin-setup-episodes.json"
    health = tmp_path / "plugin-health.json"
    monkeypatch.setattr(pse, "STORE_PATH", store)
    monkeypatch.setattr(tools, "_PLUGIN_HEALTH_PATH", str(health))
    monkeypatch.setattr(agent_mod, "active_runtime", None, raising=False)
    monkeypatch.setattr(pse, "_now", lambda: _T0)
    health.write_text(json.dumps({"schema_version": 1, "issues": [],
                                  "warnings": [], "notified_fingerprints": []}),
                      encoding="utf-8")
    store.write_bytes(b"\xff\xfe{\"schema_version\": 4}")

    assert pse._load() == {"schema_version": 4, "rounds": {}, "episodes": [],
                           "reset": {"damage": "malformed", "ts": _T0}}
    read = pse.read_episodes()
    assert (read.rows, read.damage) == ([], "malformed")
    assert [r["kind"] for r in pse.health_issues()] == [
        "setup_history_unavailable"]
    out = await tools.plugin_status.handler({})
    status = json.loads(out["content"][0]["text"])
    assert status["history_unavailable"] == (
        "the plugin setup history could not be read (malformed), "
        "so the entries below are not the full record")
    report = _regen_into(monkeypatch, health, registered=[])
    assert [d["reason_code"] for d in report["issues"]] == [
        "setup_history_unavailable"]
    assert pse.open_round(plugin="w", artifact_id="a", identities=[]) == {}
    disk = json.loads(store.read_text(encoding="utf-8"))
    assert disk["reset"] == {"damage": "malformed", "ts": _T0}
    assert disk["episodes"] == []


@pytest.mark.asyncio
async def test_a_malformed_timestamp_on_one_row_hides_no_other_row(
        tmp_path, monkeypatch):
    """Gate review (sol): a mapping-shaped row whose `updated_ts` is not a
    number raised inside `health_issues()`, the health merge swallowed it, and
    the report carried NO setup row — the valid pending obligation beside it
    vanished from the standing surface. Now the bad stamp reads as oldest (the
    status tool's own rule): the terminal row decays, the pending row stands,
    nothing raises, and the store is not misreported as damaged (its rows are
    all readable mappings)."""
    import agent as agent_mod
    import tools

    store = tmp_path / "plugin-setup-episodes.json"
    health = tmp_path / "plugin-health.json"
    monkeypatch.setattr(pse, "STORE_PATH", store)
    monkeypatch.setattr(tools, "_PLUGIN_HEALTH_PATH", str(health))
    monkeypatch.setattr(agent_mod, "active_runtime", None, raising=False)
    monkeypatch.setattr(pse, "_now", lambda: _T0)
    bad = _valid_row("bad")
    bad["updated_ts"] = "not-a-number"
    pending = _valid_row("good")
    pending["status"] = "pending"
    _write_store(store, [bad, pending])

    read = pse.read_episodes()
    assert (len(read.rows), read.damage, read.reset) == (2, None, None)
    rows = pse.health_issues()
    assert [(r["kind"], r["plugin"]) for r in rows] == [
        ("setup_episode_pending", "good")]
    report = _regen_into(monkeypatch, health, registered=["bad", "good"])
    assert [(d["name"], d["reason_code"]) for d in report["issues"]] == [
        ("good", "setup_episode_pending")]
    out = await tools.plugin_status.handler({})
    status = json.loads(out["content"][0]["text"])
    assert len(status["history"]) == 2
    assert "history_unavailable" not in status


@pytest.mark.parametrize("stamp", [10 ** 400, float("inf"), float("-inf"),
                                   float("nan"), [1], {"t": 1}])
def test_any_unconvertible_or_non_finite_timestamp_reads_as_oldest(
        tmp_path, monkeypatch, stamp):
    """Gate review round 2 (sol): an int too large for a float raises
    OverflowError — not ValueError — so a class-list catch was the wrong
    shape, and infinities compared fine but never decayed. The rule is now
    total: any conversion failure and any non-finite value is the OLDEST time,
    so the terminal row decays and the pending row beside it still stands,
    with no raise reaching the health merge."""
    store = tmp_path / "plugin-setup-episodes.json"
    monkeypatch.setattr(pse, "STORE_PATH", store)
    monkeypatch.setattr(pse, "_now", lambda: _T0)
    bad = _valid_row("bad")
    bad["updated_ts"] = stamp
    pending = _valid_row("good")
    pending["status"] = "pending"
    store.write_text(json.dumps({"schema_version": 4, "rounds": {},
                                 "episodes": [bad, pending]}),
                     encoding="utf-8")
    assert pse._stamp(stamp) == 0.0
    assert [(r["kind"], r["plugin"]) for r in pse.health_issues()] == [
        ("setup_episode_pending", "good")]
    import tools
    assert tools._status_sort_key({"updated_ts": stamp}) == 0.0


@pytest.mark.parametrize("stamp", [10 ** 400, float("inf"), float("nan"),
                                   True, "1700000000", [1]])
def test_a_reset_record_with_an_unconvertible_timestamp_is_ignored_not_raised(
        tmp_path, monkeypatch, stamp):
    """Gate review round 3 (sol): `math.isfinite(10**400)` itself raises
    OverflowError, so a hand-edited reset record escaped the never-raising
    reader, `read_episodes()`/`health_issues()` raised, the merge published no
    setup row, and `ensure_obligation()` returned False — disclosure AND
    recovery disabled by one bad number. Every number read from the store now
    passes through one total conversion: the record is ignored and pruned,
    the rows stand, and the writer keeps working."""
    store = tmp_path / "plugin-setup-episodes.json"
    monkeypatch.setattr(pse, "STORE_PATH", store)
    monkeypatch.setattr(pse, "_now", lambda: _T0)
    pending = _valid_row("good")
    pending["status"] = "pending"
    _write_store(store, [pending], reset={"damage": "malformed", "ts": stamp})
    read = pse.read_episodes()
    assert (read.rows, read.damage, read.reset) == ([pending], None, None)
    assert [(r["kind"], r["plugin"]) for r in pse.health_issues()] == [
        ("setup_episode_pending", "good")]
    assert pse.ensure_obligation(plugin="good", artifact_id="art-1") is True
    # ensure_obligation returns early for an already-pending row and saves
    # nothing; a writer that always saves is what prunes the record.
    assert pse.open_round(plugin="good", artifact_id="art-1", identities=[]) == {}
    disk = json.loads(store.read_text(encoding="utf-8"))
    assert "reset" not in disk
    assert disk["episodes"] == [pending]
    assert pse._finite(stamp) is None


# ---------------------------------------------------------------------------
# Candidate review finding (sol, S2): a MAPPING-shaped row that is not an
# episode. `_normalize` dropped only rows that were not mappings, so `{}` — or
# any mapping without the fields the code needs to identify, classify or write
# back to a row — was kept as a readable episode: `dropped` stayed zero, the
# read was not `incomplete`, both reporting surfaces were silent, and the next
# writer persisted the row as if it were history. Structurally unusable rows
# are damage; tolerable field damage stays tolerated (the gate-review ruling on
# a malformed timestamp).
# ---------------------------------------------------------------------------

def _without(row, key):
    return {k: v for k, v in row.items() if k != key}


def _both_surfaces(tmp_path, monkeypatch):
    """A real store at ``tmp_path``, the clock pinned, and a caller for the
    status tool. Returns ``(store, health, status)``."""
    import agent as agent_mod
    import tools

    store = tmp_path / "plugin-setup-episodes.json"
    health = tmp_path / "plugin-health.json"
    monkeypatch.setattr(pse, "STORE_PATH", store)
    monkeypatch.setattr(tools, "_PLUGIN_HEALTH_PATH", str(health))
    monkeypatch.setattr(agent_mod, "active_runtime", None, raising=False)
    monkeypatch.setattr(pse, "_now", lambda: _T0)
    health.write_text(json.dumps({"schema_version": 1, "issues": [],
                                  "warnings": [], "notified_fingerprints": []}),
                      encoding="utf-8")

    async def status():
        out = await tools.plugin_status.handler({})
        return json.loads(out["content"][0]["text"])

    return store, health, status


_UNUSABLE_ROWS = [
    pytest.param({}, id="empty-mapping"),
    pytest.param({"note": "hand edit", "when": _T0}, id="only-unknown-keys"),
    pytest.param(_without(_valid_row("x"), "plugin"), id="no-identity"),
    pytest.param(_without(_valid_row("x"), "status"), id="no-state"),
    pytest.param(_without(_valid_row("x"), "id"), id="no-handle"),
    pytest.param(dict(_valid_row("x"), plugin=["x"]),
                 id="identity-not-a-string"),
    pytest.param(dict(_valid_row("x"), plugin=""), id="identity-empty"),
    pytest.param(dict(_valid_row("x"), status="bogus"), id="state-unknown"),
    pytest.param(dict(_valid_row("x"), status=7), id="state-not-a-string"),
    pytest.param(dict(_valid_row("x"), id=""), id="handle-empty"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("unusable", _UNUSABLE_ROWS)
async def test_a_mapping_row_that_is_not_an_episode_is_dropped_and_disclosed(
        tmp_path, monkeypatch, unusable):
    """A mapping lacking the row's identity (`plugin`), state (`status`) or
    handle (`id`) cannot be matched, classified or written back to by any
    consumer, so it is not an episode: it is dropped like a non-mapping, the
    read is `incomplete`, and the existing incomplete paths carry it — the
    status tool's arm, the standing report's registry-global row, and the
    writer's reset record — with the valid row beside it kept."""
    store, health, status = _both_surfaces(tmp_path, monkeypatch)
    good = _valid_row("good")
    good["status"] = "pending"
    _write_store(store, [unusable, good])

    read = pse.read_episodes()
    assert read.damage == "incomplete"
    assert read.rows == [good]
    assert read.reset == {"damage": "incomplete", "ts": _T0}
    # A read is read-only: the damaged bytes are still on disk.
    assert json.loads(store.read_text(encoding="utf-8"))["episodes"] == [
        unusable, good]

    # Standing surface: the valid pending row AND exactly one global row.
    assert [(r["kind"], r["plugin"]) for r in pse.health_issues()] == [
        ("setup_episode_pending", "good"),
        ("setup_history_unavailable", "*")]
    report = _regen_into(monkeypatch, health, registered=["good"])
    assert len(_global_rows(report)) == 1
    assert sorted((d["name"], d["reason_code"]) for d in report["issues"]) == [
        ("*", "setup_history_unavailable"), ("good", "setup_episode_pending")]

    # Status tool: the incomplete arm, exactly as any other incomplete read.
    out = await status()
    assert len(out["history"]) == 1 and out["history"][0].startswith("good:")
    assert out["history_unavailable"] == (
        "the plugin setup history could not be read (incomplete), "
        "so the entries below are not the full record")

    # The writer's path: the unusable row is NOT persisted, the reset IS, and
    # the disclosure stands on both surfaces after the replacement.
    assert pse.open_round(plugin="w", artifact_id="a", identities=[]) == {}
    disk = json.loads(store.read_text(encoding="utf-8"))
    assert disk["episodes"] == [good]
    assert disk["reset"] == {"damage": "incomplete", "ts": _T0}
    assert pse.read_episodes().damage == "reset"
    assert [r["kind"] for r in pse.health_issues()] == [
        "setup_episode_pending", "setup_history_unavailable"]
    assert "history_unavailable" in await status()


def test_dropping_an_unusable_row_loses_no_obligation(tmp_path, monkeypatch):
    """The gate review kept a row whose only defect was its timestamp because
    dropping it would lose a valid pending obligation. Dropping a row the
    worker cannot write back to loses nothing: a released pending row with no
    `id` would raise on every kick and could never be repaired, whereas once
    dropped the reconciler's level-triggered `ensure_obligation` re-creates
    the obligation with a handle — and the loss is disclosed."""
    store = tmp_path / "plugin-setup-episodes.json"
    monkeypatch.setattr(pse, "STORE_PATH", store)
    monkeypatch.setattr(pse, "_now", lambda: _T0)
    headless = _without(_valid_row("x"), "id")
    headless.update({"status": "pending", "gate": "released"})
    _write_store(store, [headless])

    assert pse.read_episodes().damage == "incomplete"
    assert pse.episodes("pending") == []
    assert pse.ensure_obligation(plugin="x", artifact_id="art-1") is True
    rows = pse.episodes()
    assert len(rows) == 1
    assert rows[0]["plugin"] == "x" and rows[0]["status"] == "pending"
    assert isinstance(rows[0]["id"], str) and rows[0]["id"]
    disk = json.loads(store.read_text(encoding="utf-8"))
    assert [e["id"] for e in disk["episodes"]] == [rows[0]["id"]]
    assert disk["reset"] == {"damage": "incomplete", "ts": _T0}
    assert pse.read_episodes().damage == "reset"


_TOLERABLE_ROWS = [
    pytest.param(dict(_valid_row("t"), updated_ts="not-a-number"),
                 id="garbage-timestamp"),
    pytest.param(dict(_valid_row("t"), updated_ts=10 ** 400),
                 id="overflowing-timestamp"),
    pytest.param({"id": "e-t", "plugin": "t", "status": "pending"},
                 id="only-the-essential-fields"),
    pytest.param(dict(_valid_row("t"), unexpected={"nested": [1, 2]}),
                 id="extra-unknown-field"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("tolerable", _TOLERABLE_ROWS)
async def test_tolerable_field_damage_on_a_row_is_kept_and_not_disclosed(
        tmp_path, monkeypatch, tolerable):
    """The guard against over-tightening: a row with a valid identity, state
    and handle is an episode whatever else it carries or lacks. It is kept,
    the read is undamaged, neither surface discloses anything, and the writer
    persists it unchanged with no reset record."""
    store, health, status = _both_surfaces(tmp_path, monkeypatch)
    good = _valid_row("good")
    good["status"] = "pending"
    _write_store(store, [tolerable, good])

    read = pse.read_episodes()
    assert (read.rows, read.damage, read.reset) == ([tolerable, good], None,
                                                    None)
    assert [r for r in pse.health_issues() if r["plugin"] == "*"] == []
    report = _regen_into(monkeypatch, health, registered=["t", "good"])
    assert _global_rows(report) == []
    out = await status()
    assert len(out["history"]) == 2
    assert "history_unavailable" not in out
    assert pse.open_round(plugin="w", artifact_id="a", identities=[]) == {}
    disk = json.loads(store.read_text(encoding="utf-8"))
    assert disk["episodes"] == [tolerable, good]
    assert "reset" not in disk


# --- #928: a removed-after-failure plugin reinstalled from the same download --

def _wire_fresh_registry(state):
    """Point the on-disk registry hook (INV-PLUG-020's second resolution) at the
    same fake entry the cached resolver serves. ``configure`` grows the
    ``registry_entry_fresh`` keyword with the fix; at the base it does not have
    it, and the red case must still reach its first count rather than die on a
    TypeError, so the hook is wired only when ``configure`` accepts it."""
    import inspect
    if "registry_entry_fresh" not in inspect.signature(pse.configure).parameters:
        return
    pse.configure(
        dispatch=wired_dispatch(state), notify_operator=wired_notify(state),
        resolve_registry_entry=lambda plugin: state["entry"],
        registry_entry_fresh=lambda plugin: state["entry"],
        sleep=pse._sleep)


async def _exhaust_consent_free(state):
    """A consent-free obligation, sealed by an authoritative zero-member round,
    dispatched three times with no evidence of the tool: ``failed`` with one
    exhaustion note. Returns the failed row."""
    import asyncio
    assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                 consent_pending=False) is True
    pse.open_round(plugin="elevenlabs", artifact_id="art-1", identities=[],
                   verdict=True)
    for n in (1, 2, 3):
        await pse._worker_pass()
        assert len(state["dispatches"]) == n
        ep = pse.episodes("dispatched")[0]
        pse.report_dispatch_outcome(ep["id"], tools_used_ok=set(),
                                    tools_attempted=set(),
                                    available_tools=set())
    await asyncio.sleep(0)                  # the exhaustion note is scheduled
    assert len(pse.episodes("failed")) == 1
    assert len(pse.episodes("pending")) == 0
    assert len(state["notes"]) == 1
    return pse.episodes("failed")[0]


@pytest.mark.asyncio
async def test_removed_failed_same_artifact_rearms_with_fresh_budget(wired):
    """INV-PLUG-020 (#928): a plugin whose setup exhausted its execution budget,
    was removed, and was reinstalled from the SAME download (same artifact id)
    is owed setup again by the first sweep that resolves it — as a fresh
    attempt with its own budget, still holding for the sweep's positive seal,
    with the earlier failure carried readably. At the base the retained
    ``failed`` row is read as settled and nothing ever retries.
    """
    _wire_fresh_registry(wired)
    old = await _exhaust_consent_free(wired)

    # Removed: the registry no longer resolves it, the obligation is retired.
    entry, wired["entry"] = wired["entry"], None
    pse.retire_for_removed("elevenlabs")
    assert len(pse.episodes("pending")) == 0
    assert len(wired["dispatches"]) == 3
    assert len(wired["notes"]) == 1

    # Reinstalled from the same download: the sweep resolves the same artifact
    # and reports no pending consent (a consent-free plugin never has one).
    wired["entry"] = entry
    owed = pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                 consent_pending=False)
    assert len(pse.episodes("pending")) == 1      # base-red: 0, settled
    assert owed is True

    rows = pse.episodes()
    assert len(rows) == 1
    fresh = rows[0]
    assert fresh["id"] != old["id"]
    assert fresh["gen"] == old["gen"] + 1
    assert fresh["gate"] == "awaiting_verdict"
    assert int(fresh.get("attempts") or 0) == 0
    assert int(fresh.get("execution_retries") or 0) == 0
    assert "removed_ts" not in fresh
    assert fresh["previous_failure"]["last_error"] == old["last_error"]

    # Re-armed is not released: a pass before the seal dispatches nothing.
    await pse._worker_pass()
    assert len(wired["dispatches"]) == 3
    pse.open_round(plugin="elevenlabs", artifact_id="art-1", identities=[],
                   verdict=True)
    await pse._worker_pass()
    assert len(wired["dispatches"]) == 4
    # A fresh budget: one non-evidenced outcome returns it to pending and the
    # next pass re-dispatches, where the exhausted row would have stayed put.
    ep = pse.episodes("dispatched")[0]
    pse.report_dispatch_outcome(ep["id"], tools_used_ok=set(),
                                tools_attempted=set(), available_tools=set())
    await pse._worker_pass()
    assert len(wired["dispatches"]) == 5


@pytest.mark.asyncio
async def test_a_removal_mark_is_consumed_only_when_both_resolutions_agree(wired):
    """A marked row re-arms only when the plugin resolves at the same artifact
    BOTH from the cached snapshot and from a fresh read of the registry file
    (seam round, astra): the snapshot lags a removal by one await, so a sweep
    overlapping the removal would otherwise consume the mark for a plugin
    that is gone — armed with no reinstall. Every disagreement leaves the
    row exactly as it was, mark included; agreement re-arms once."""
    old = await _exhaust_consent_free(wired)
    pse.retire_for_removed("elevenlabs")
    entry = wired["entry"]
    for cached, fresh in ((entry, None),                      # snapshot lags
                          (None, entry),                      # file lags
                          (entry, dict(entry, artifact_id="art-9")),
                          (dict(entry, artifact_id="art-9"), entry)):
        wired["entry"], wired["fresh"] = cached, fresh
        assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                     consent_pending=False) is False
        rows = pse.episodes()
        assert len(rows) == 1
        assert rows[0]["id"] == old["id"]
        assert rows[0]["status"] == "failed"
        assert pse._removal_mark(rows[0]) is not None
    assert len(wired["dispatches"]) == 3

    wired["entry"], wired["fresh"] = entry, entry
    assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                 consent_pending=False) is True
    assert len(pse.episodes("pending")) == 1
    # Idempotent across passes: the same row, not another generation.
    first = pse.episodes("pending")[0]["id"]
    assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                 consent_pending=False) is True
    assert [r["id"] for r in pse.episodes()] == [first]


@pytest.mark.asyncio
async def test_a_failed_row_that_was_never_removed_is_not_re_armed(wired):
    """The budget is not defeated: without a removal the exhausted row is
    settled, and two more sweeps at the same artifact add no dispatch."""
    await _exhaust_consent_free(wired)
    for _ in range(2):
        assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                     consent_pending=False) is False
        pse.open_round(plugin="elevenlabs", artifact_id="art-1",
                       identities=[], verdict=True)
        await pse._worker_pass()
    assert len(pse.episodes("pending")) == 0
    assert len(wired["dispatches"]) == 3


@pytest.mark.asyncio
async def test_retire_stamps_a_failed_row_once_and_leaves_a_refused_row_alone(
        wired):
    """The stamp is written once (a repeated removal is not a newer one) and
    never on a ``refused`` row, whose way back is the consent the removal
    revoked: a same-artifact sweep with no pending consent re-arms nothing."""
    old = await _exhaust_consent_free(wired)
    assert "removed_ts" not in old
    pse.retire_for_removed("elevenlabs")
    stamp = pse._removal_mark(pse.episodes()[0])
    assert stamp is not None
    pse.retire_for_removed("elevenlabs")
    row = pse.episodes()[0]
    assert pse._removal_mark(row) == stamp
    # Nothing else on the row moved: the history is what it was.
    assert (row["status"], row["last_error"], row["execution_retries"],
            row["updated_ts"]) == (old["status"], old["last_error"],
                                   old["execution_retries"], old["updated_ts"])

    # A FRESH refused row (not the stamped one above, which would hide a
    # stamp written on refusal): removal leaves it unstamped, so the consent
    # path re-arms it exactly as before this change — even while the fresh
    # registry read lags, which a stamp would have made the sweep wait for.
    data = pse._load()
    data["episodes"] = []
    pse._save(data)
    assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                 consent_pending=True) is True
    pse._update_episode(pse.episodes()[0]["id"], status="refused")
    pse.retire_for_removed("elevenlabs")
    refused = pse.episodes()[0]
    assert refused["status"] == "refused"
    assert pse._removal_mark(refused) is None
    assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                 consent_pending=False) is False
    assert len(pse.episodes("pending")) == 0
    wired["fresh"] = None
    assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                 consent_pending=True) is True
    assert len(pse.episodes("pending")) == 1
    assert pse.episodes("pending")[0]["gen"] == refused["gen"] + 1


@pytest.mark.asyncio
async def test_a_second_removal_before_the_retry_settles_keeps_the_history(
        wired):
    """Seam round (terra): F0 failed → removed → P1 re-armed carrying F0 →
    removed again before it settles (P1 goes stale, stamped) → reinstalled →
    P2. P2 must still carry F0's error, not lose it with P1."""
    f0 = await _exhaust_consent_free(wired)
    pse.retire_for_removed("elevenlabs")
    assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                 consent_pending=False) is True
    p1 = pse.episodes("pending")[0]
    assert p1["previous_failure"]["last_error"] == f0["last_error"]

    pse.retire_for_removed("elevenlabs")
    assert len(pse.episodes("stale")) == 1
    assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                 consent_pending=False) is True
    rows = pse.episodes()
    assert len(rows) == 1
    p2 = rows[0]
    assert p2["gen"] == p1["gen"] + 1
    assert p2["previous_failure"]["last_error"] == f0["last_error"]
    assert p2["previous_failure"]["episode"] == f0["id"]
    assert "removed_ts" not in p2


@pytest.mark.asyncio
async def test_a_malformed_removal_mark_grants_no_retry(wired):
    """Only a number `retire_for_removed` wrote is a mark; a hand-edited
    value is read as no mark, and a same-artifact sweep leaves the row."""
    old = await _exhaust_consent_free(wired)
    for bad in ("yes", True, None, [1], float("inf"), {"ts": 1.0}):
        pse._update_episode(old["id"], removed_ts=bad)
        assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                     consent_pending=False) is False
        assert len(pse.episodes("pending")) == 0
    assert len(pse.episodes("failed")) == 1


@pytest.mark.asyncio
async def test_both_removal_fields_survive_the_store_on_disk(wired):
    """The mark and the snapshot are read back from the bytes on disk by the
    same reader every consumer uses — a restart between removal and reinstall
    loses neither."""
    import json
    f0 = await _exhaust_consent_free(wired)
    pse.retire_for_removed("elevenlabs")
    on_disk = json.loads(pse.STORE_PATH.read_text())
    assert len([r for r in on_disk["episodes"]
                if pse._finite(r.get("removed_ts")) is not None]) == 1
    assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                 consent_pending=False) is True
    on_disk = json.loads(pse.STORE_PATH.read_text())
    assert len([r for r in on_disk["episodes"]
                if r.get("previous_failure", {}).get("last_error")
                == f0["last_error"]]) == 1
    assert len(pse.read_episodes("pending").rows) == 1
    assert pse.read_episodes().damage is None


@pytest.mark.asyncio
async def test_status_sentence_names_the_removal_and_the_earlier_failure(wired):
    """`plugin_status` keeps the original error readable through both shapes:
    the removed installation's failed row, and the re-armed row that
    replaced it. A malformed snapshot says nothing rather than something."""
    import tools
    f0 = await _exhaust_consent_free(wired)
    assert tools._episode_sentence(f0).count("removed") == 0
    pse.retire_for_removed("elevenlabs")
    marked = pse.episodes()[0]
    line = tools._episode_sentence(marked)
    assert line.count("setup failed") == 1
    assert line.count(f0["last_error"]) == 1
    assert line.count("the plugin was removed since") == 1

    assert pse.ensure_obligation(plugin="elevenlabs", artifact_id="art-1",
                                 consent_pending=False) is True
    fresh = pse.episodes()[0]
    line = tools._episode_sentence(fresh)
    assert line.count("setup has not run yet") == 1
    assert line.count("the plugin was removed since") == 0
    assert line.count("before the plugin was removed and reinstalled") == 1
    assert line.count(f0["last_error"]) == 1

    pse._update_episode(fresh["id"], previous_failure="not a mapping")
    line = tools._episode_sentence(pse.episodes()[0])
    assert line.count("before the plugin was removed and reinstalled") == 0
    assert line.count(f0["last_error"]) == 0


# ---------------------------------------------------------------------------
# #1014 — a setup-worker operator note the channel could not take yet is
# retained and delivered exactly once when it can, through the REAL seam
# (`channels.ChannelManager` + `casa_core.operator_notify`).
# ---------------------------------------------------------------------------

class _SeamChannel:
    """A telegram channel the test drives: not ready until ``start()``;
    every ``send_response`` entry is counted, and one may be held open."""
    name = "telegram"
    chat_id = None

    def __init__(self) -> None:
        self.is_ready = False
        self.entries: list[str] = []
        self.delivered: list[str] = []
        self.hold_for: str | None = None
        self.entered = None
        self.release = None

    async def start(self) -> None:
        self.is_ready = True

    async def stop(self) -> None:
        pass

    async def send_response(self, message, context):
        text = getattr(message, "text", message)
        self.entries.append(text)
        if self.hold_for is not None and self.hold_for in text:
            self.hold_for = None
            self.entered.set()
            await self.release.wait()
        self.delivered.append(text)

    def count(self, needle: str) -> int:
        return sum(needle in t for t in self.delivered)


def _real_seam(monkeypatch):
    """Wire the module's notifier to the real operator_notify over a real
    ChannelManager; every raise the seam produces is recorded, re-raised."""
    import casa_core
    from _fixture_d import as_endpoint, endpoint_manager

    # Casa's endpoint behind the Telegram transport, as casa_core registers it.
    ch = as_endpoint(_SeamChannel())
    mgr = endpoint_manager(ch)
    raised: list[BaseException] = []

    async def notify(text):
        try:
            await casa_core.operator_notify(mgr, text)
        except BaseException as exc:
            raised.append(exc)
            raise

    monkeypatch.setattr(pse, "_notify_operator", notify)
    return mgr, ch, raised


def _strip_courier_keys(episode_id: str) -> dict:
    """The untracked row exactly as a v0.316.0 store holds it (see
    test_untracked_dispatched_row_is_retired_visibly_not_redispatched)."""
    data = pse._load()
    legacy = pse._row_by_id(data, episode_id)
    del legacy["courier_tool"], legacy["courier_target"]
    pse._save(data)
    return dict(legacy)


_RETIRED = "outcome could be tracked"


@pytest.mark.asyncio
async def test_untracked_note_delivered_once_after_channel_start(
        wired, monkeypatch):
    ep = await _courier_dispatched(wired)
    _strip_courier_keys(ep["id"])
    mgr, ch, _ = _real_seam(monkeypatch)
    before = len(wired["dispatches"])

    await pse._worker_pass()                     # the boot pass: not started
    assert len(pse.episodes("failed")) == 1
    assert ch.count(_RETIRED) == 0
    assert len(wired["dispatches"]) == before

    await mgr.start_all()
    await pse._worker_pass()                     # what the post-start kick runs
    assert ch.count(_RETIRED) == 1
    assert len(wired["dispatches"]) == before

    await pse._worker_pass()
    assert ch.count(_RETIRED) == 1
    assert len(wired["dispatches"]) == before


def test_main_kicks_setup_worker_after_channel_start():
    """By source order, as an executable call (comments do not count): the
    setup worker's first pass runs before the channels start, so main must
    wake it once they have."""
    import ast
    import inspect
    import textwrap

    import casa_core

    tree = ast.parse(textwrap.dedent(inspect.getsource(casa_core.main)))
    starts, kicks = [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
            f = node.value.func
            if (isinstance(f, ast.Attribute) and f.attr == "start_all"
                    and isinstance(f.value, ast.Name)
                    and f.value.id == "channel_manager"):
                starts.append(node.lineno)
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Attribute) and f.attr == "kick"
                    and isinstance(f.value, ast.Name) and f.value.id == "_pse"):
                kicks.append(node.lineno)
    assert len(starts) == 1
    assert len(kicks) == 1
    assert sum(k > starts[0] for k in kicks) == 1


@pytest.mark.asyncio
async def test_retirement_note_appended_during_delivery_is_preserved(
        wired, monkeypatch):
    import asyncio

    ep = await _courier_dispatched(wired)
    legacy = _strip_courier_keys(ep["id"])
    mgr, ch, raised = _real_seam(monkeypatch)
    before = len(wired["dispatches"])
    a_note = "Plugin elevenlabs: automatic setup"
    b_note = "Plugin bplugin: automatic setup"

    await pse._worker_pass()                     # A retired, not delivered
    assert len(pse.episodes("failed")) == 1
    assert ch.count(a_note) == 0

    await mgr.start_all()
    ch.hold_for = a_note
    ch.entered, ch.release = asyncio.Event(), asyncio.Event()
    first = asyncio.ensure_future(pse._worker_pass())
    entered = asyncio.ensure_future(ch.entered.wait())
    await asyncio.wait({first, entered}, timeout=5.0,
                       return_when=asyncio.FIRST_COMPLETED)
    entered.cancel()
    try:
        assert sum(a_note in t for t in ch.entries) == 1
        # While A's re-send is held inside the channel, the channel goes
        # unready and a second untracked row is retired: its note fails.
        ch.is_ready = False
        data = pse._load()
        b_row = dict(legacy, id="b-row-1", plugin="bplugin",
                     status="dispatched")
        data["episodes"].append(b_row)
        pse._save(data)
        raised.clear()
        await pse._worker_pass()
        assert len(pse.episodes("failed")) == 2
        assert ch.count(b_note) == 0
        assert len(raised) == 1 and isinstance(raised[0], RuntimeError)
    finally:
        ch.is_ready = True
        ch.release.set()
        await first
    await pse._worker_pass()
    assert ch.count(a_note) == 1
    assert ch.count(b_note) == 1
    assert len(wired["dispatches"]) == before
    await pse._worker_pass()
    assert ch.count(a_note) == 1
    assert ch.count(b_note) == 1


def _note_records(caplog):
    return [r for r in caplog.records
            if r.name == pse.__name__ and "operator note" in r.getMessage()]


@pytest.mark.asyncio
async def test_setup_note_before_start_logs_info_without_traceback(
        wired, monkeypatch, caplog):
    import logging

    ep = await _courier_dispatched(wired)
    _strip_courier_keys(ep["id"])
    _real_seam(monkeypatch)
    caplog.set_level(logging.INFO, logger=pse.__name__)
    await pse._worker_pass()
    recs = _note_records(caplog)
    assert sum(r.levelno == logging.INFO for r in recs) == 1
    assert sum(r.levelno >= logging.ERROR for r in recs) == 0
    assert sum(bool(r.exc_info) for r in recs) == 0


@pytest.mark.asyncio
async def test_setup_note_after_start_not_ready_logs_error_with_traceback(
        wired, monkeypatch, caplog):
    import logging

    ep = await _courier_dispatched(wired)
    _strip_courier_keys(ep["id"])
    mgr, ch, _ = _real_seam(monkeypatch)
    await mgr.start_all()
    ch.is_ready = False
    caplog.set_level(logging.INFO, logger=pse.__name__)
    await pse._worker_pass()
    recs = _note_records(caplog)
    assert sum(r.levelno >= logging.ERROR for r in recs) == 1
    assert sum(r.levelno == logging.INFO for r in recs) == 0
    assert sum(bool(r.exc_info) for r in recs) == 1
    ch.is_ready = True                           # release the retained note
    await pse._worker_pass()


@pytest.mark.asyncio
async def test_execution_exhaustion_note_recovers_without_worker_pass(
        wired, monkeypatch):
    import asyncio

    ep = await _dispatched(wired)
    for _ in range(2):
        pse.report_dispatch_outcome(
            ep["id"], tools_used_ok=set(), tools_attempted=set(),
            available_tools={_NS, "Read"})
        await _drain_pending(wired)
    assert len(wired["dispatches"]) == 3
    assert pse.episodes()[0]["execution_retries"] == 2

    mgr, ch, raised = _real_seam(monkeypatch)
    await mgr.start_all()
    ch.is_ready = False
    calls = {"pass": 0, "kick": 0}
    real_pass, real_kick = pse._worker_pass, pse.kick

    async def counted_pass():
        calls["pass"] += 1
        return await real_pass()

    def counted_kick():
        calls["kick"] += 1
        real_kick()

    monkeypatch.setattr(pse, "_worker_pass", counted_pass)
    monkeypatch.setattr(pse, "kick", counted_kick)

    pse.report_dispatch_outcome(
        ep["id"], tools_used_ok=set(), tools_attempted=set(),
        available_tools={_NS, "Read"})
    for _ in range(50):
        if raised:
            break
        await asyncio.sleep(0)
    assert len(pse.episodes("failed")) == 1
    assert pse.episodes()[0]["execution_retries"] == 3
    assert len(raised) == 1 and type(raised[0]) is RuntimeError
    assert ch.entries == []

    ch.is_ready = True
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 6.0
    while not ch.delivered and loop.time() < deadline:
        await asyncio.sleep(0.05)
    assert len(ch.delivered) == 1
    assert calls == {"pass": 0, "kick": 0}
    assert len(wired["dispatches"]) == 3
    await asyncio.sleep(5.2)
    assert len(ch.delivered) == 1


@pytest.mark.asyncio
async def test_rearmed_row_drops_old_retirement_note(wired, monkeypatch):
    # Regression (green at base, which never re-sends): a same-artifact
    # re-arm mints a new row; the retained note about the old one is
    # obsolete and is never sent.
    ep = await _courier_dispatched(wired)
    _strip_courier_keys(ep["id"])
    mgr, ch, _ = _real_seam(monkeypatch)
    await pse._worker_pass()
    assert len(pse.episodes("failed")) == 1
    _owe(consent_pending=True)
    rows = pse.episodes()
    assert sum(r["id"] == ep["id"] for r in rows) == 0
    assert len(rows) == 1
    before = len(wired["dispatches"])
    await mgr.start_all()
    await pse._worker_pass()
    await pse._worker_pass()
    assert ch.count(_RETIRED) == 0
    assert len(wired["dispatches"]) == before


@pytest.mark.asyncio
async def test_transport_failure_note_is_not_retried(wired, monkeypatch):
    # Regression (green at base): a transport error may follow a message
    # Telegram accepted (channels/telegram.py, `_send_one`), so the note is
    # spent, never re-sent.
    import asyncio

    class _Timeout(Exception):
        pass

    ep = await _courier_dispatched(wired)
    _strip_courier_keys(ep["id"])
    mgr, ch, _ = _real_seam(monkeypatch)
    await mgr.start_all()
    accepted: list[str] = []

    async def accept_then_raise(message, context):
        ch.entries.append(message.text)
        accepted.append(message.text)
        raise _Timeout("ack lost")

    monkeypatch.setattr(ch, "send_response", accept_then_raise)
    before = len(wired["dispatches"])
    await pse._worker_pass()
    await pse._worker_pass()
    await asyncio.sleep(5.2)
    await pse._worker_pass()
    assert len(ch.entries) == 1
    assert len(accepted) == 1
    assert len(wired["dispatches"]) == before


@pytest.mark.asyncio
async def test_note_restored_after_the_pump_exited_is_still_retried(
        wired, monkeypatch):
    # Regression (seam round 2): a worker pass holds an owed note in its
    # re-send while the pump wakes on the emptied list and exits; the re-send
    # fails not-ready and the note is put back — with no pump left unless
    # putting it back starts one. Nothing else (no kick, no pass) follows.
    import asyncio
    import casa_core

    ep = await _courier_dispatched(wired)
    _strip_courier_keys(ep["id"])
    mgr, ch, _ = _real_seam(monkeypatch)
    gate = asyncio.Event()

    async def gated_sleep(_s):
        await gate.wait()
        await asyncio.sleep(0.01)

    monkeypatch.setattr(pse, "_note_sleep", gated_sleep)
    held, release = asyncio.Event(), asyncio.Event()
    hold = {"on": False}

    async def notify(text):
        if hold["on"]:
            hold["on"] = False
            held.set()
            await release.wait()
        await casa_core.operator_notify(mgr, text)

    monkeypatch.setattr(pse, "_notify_operator", notify)
    await pse._worker_pass()                     # owed, pump sleeping
    pump = pse._note_pump_task
    assert pump is not None and not pump.done()

    await mgr.start_all()
    hold["on"] = True
    first = asyncio.ensure_future(pse._worker_pass())
    await asyncio.wait_for(held.wait(), 5.0)     # the pass holds the note
    gate.set()
    await asyncio.wait_for(pump, 5.0)            # pump saw nothing owed
    ch.is_ready = False
    release.set()
    await first                                  # re-send failed: put back
    ch.is_ready = True
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while not ch.delivered and loop.time() < deadline:
        await asyncio.sleep(0.02)
    assert ch.count(_RETIRED) == 1


@pytest.mark.asyncio
async def test_owed_note_kept_across_an_unreadable_store_read(
        wired, monkeypatch):
    # Regression (seam round 3): an unreadable read cannot say whether the
    # row stands, so the owed note is kept — not sent, not dropped — and the
    # next readable pass delivers it.
    ep = await _courier_dispatched(wired)
    _strip_courier_keys(ep["id"])
    mgr, ch, _ = _real_seam(monkeypatch)
    await pse._worker_pass()                     # owed before start
    await mgr.start_all()
    real = pse._read_store_bytes
    shots = {"left": 1}

    def flaky():
        if shots["left"]:
            shots["left"] -= 1
            rec = pse._reset_record("unreadable")
            return pse.StoreRead(pse._empty(rec), "unreadable", rec)
        return real()

    monkeypatch.setattr(pse, "_read_store_bytes", flaky)
    await pse._drain_owed_notes()
    assert shots["left"] == 0
    assert ch.count(_RETIRED) == 0
    assert len(pse.episodes("failed")) == 1
    await pse._worker_pass()
    assert ch.count(_RETIRED) == 1


def test_the_setup_courier_turn_tells_the_resident_the_outcome():
    """A specialist's setup outcome comes back to the resident through the
    courier delegation; the resident tells the operator that outcome herself,
    in one short line, and no relay tool is named on either branch."""
    entry = {"granted_tools": ["mcp__plugin_x_srv"], "targets": ["specialist:browser"]}
    role, text = pse._compose({"id": "ep1", "plugin": "x"}, entry, "setup")
    assert role == "assistant"
    assert text.endswith("Then tell the operator its outcome yourself, in one short line.")
    assert "relay_answer" not in text
    entry["targets"] = ["resident:assistant"]
    _, text = pse._compose({"id": "ep1", "plugin": "x"}, entry, "setup")
    assert "relay_answer" not in text
