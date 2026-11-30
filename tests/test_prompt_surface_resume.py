"""#1029: a resumed SDK session keeps the system prompt it was created with.

The CLI pins a session's system prompt at creation. Casa re-renders a current
prompt on every cold connect and hands it to a resumed session, which does not
take it — so a plugin that declares a new background job never reaches a
conversation that was already open, for the life of that session, silently.

The gate here is the sibling of the existing ``binding_digest`` gate: a session
whose STRUCTURAL prompt surface (``<delegates>``/``<jobs>``) no
longer matches what Casa would render is not resumed; a fresh one is started and
the old conversation is retained.

Design round 1 (Astra + Terra, both SHIP WITH FIXES) reproduced the one way this
can go wrong: the surface is read at the resume decision and again, after an
await, in ``_build_options`` — a reload landing between them makes the stored
digest describe a prompt the session never had. So the surface is rendered ONCE
per turn and carried; ``test_surface_is_rendered_once_and_carried`` is the pin
for that, and it is the test that must survive a mutation of the carry.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

import agent as agent_mod
from agent import _resume_decision

pytestmark = [pytest.mark.unit]

DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
BINDING = "sha256:" + "1" * 64


def _stored_entry(**overrides) -> dict:
    base = {
        "agent": "resident:assistant", "sdk_session_id": "sid-1",
        "last_active": datetime.now(timezone.utc).isoformat(),
        "binding_digest": BINDING,
        "prompt_surface_digest": DIGEST_A,
        "speaker_provenance": {
            "speaker_kind": "resident", "role_id": "resident:assistant",
            "persona_id": "casa/ellen", "persona_version": "0.1.0",
            "display_name": "Ellen", "binding_digest": BINDING,
            "user_peer": None, "user_id": None,
        },
        "user_provenance": {
            "speaker_kind": "user", "role_id": None, "persona_id": None,
            "persona_version": None, "display_name": None,
            "binding_digest": None, "user_peer": "telegram_1", "user_id": "1",
        },
    }
    base.update(overrides)
    return base


def _decide(entry, digest):
    return _resume_decision(
        "telegram", entry, datetime.now(timezone.utc),
        role_id="resident:assistant", binding_digest=BINDING,
        prompt_surface_digest=digest,
    )


def test_matching_surface_still_resumes() -> None:
    """The gate must not cost continuity when nothing structural changed."""
    decision = _decide(_stored_entry(), DIGEST_A)
    assert decision.action == "resume"
    assert decision.resume_sid == "sid-1"
    assert decision.reason == "fresh"


def test_changed_surface_starts_a_fresh_session_and_retains_the_old() -> None:
    """A newly declared job changes the surface: the pinned session must go."""
    decision = _decide(_stored_entry(), DIGEST_B)
    assert decision.action == "new"
    assert decision.resume_sid is None
    assert decision.reason == "prompt_surface_changed"
    # Retained, not dropped — the operator's prior conversation is saved.
    assert decision.old is not None
    assert decision.old.sdk_session_id == "sid-1"


def test_entry_written_before_this_gate_is_a_mismatch_not_consent() -> None:
    """Absence is not consent. An entry with no stored digest predates the
    gate and may be carrying exactly the stale prompt this fixes, so it is
    retired once — which is what makes an already-stuck conversation recover
    on deploy rather than needing a hand-edited session file."""
    entry = _stored_entry()
    del entry["prompt_surface_digest"]
    decision = _decide(entry, DIGEST_A)
    assert decision.action == "new"
    assert decision.reason == "prompt_surface_changed"


def test_binding_gate_is_checked_before_the_surface_gate() -> None:
    """Ordering pin: a binding mismatch must keep reporting itself, so the
    new reason cannot mask an identity change in the logs."""
    decision = _resume_decision(
        "telegram", _stored_entry(), datetime.now(timezone.utc),
        role_id="resident:assistant", binding_digest="sha256:" + "9" * 64,
        prompt_surface_digest=DIGEST_B,
    )
    assert decision.reason == "binding_mismatch"


class _Delegate:
    def __init__(self, agent_name: str) -> None:
        self.agent = agent_name
        self.purpose = "money"
        self.when = "ask about money"


def test_digest_moves_when_a_declared_job_appears(monkeypatch) -> None:
    """The digest must actually track the thing that broke: a job declaration
    appearing for a delegate that was already present under the same name."""
    delegates = [_Delegate("finance")]
    names = {"finance": "Alex"}
    allowed = ["mcp__casa-framework__start_job"]

    # NB: ``_render_jobs_block`` imports ``startable_jobs`` from
    # ``background_jobs`` inside the function, so the patch has to land on that
    # module — patching it on ``agent`` reaches nothing and leaves the jobs
    # block empty in BOTH renders, which would pin nothing at all.
    import background_jobs

    monkeypatch.setattr(agent_mod, "_live_agent_directory", lambda: names)
    monkeypatch.setattr(background_jobs, "startable_jobs", lambda role, roles: [])

    before = agent_mod._render_prompt_surface(
        "assistant", delegates, None, live_names=names, allowed_tools=allowed,
    )

    class _Decl:
        qualified_name = "tx-classifier:classify-transactions"
        title = "Classify transactions"
        summary = "Tag untagged transactions in batches"

    monkeypatch.setattr(
        background_jobs, "startable_jobs",
        lambda role, roles: [
            background_jobs.JobHost("specialist", "finance", _Decl(), None)],
    )
    after = agent_mod._render_prompt_surface(
        "assistant", delegates, None, live_names=names, allowed_tools=allowed,
    )

    assert before.digest != after.digest, (
        "a new job declaration must move the digest, or the gate never fires"
    )
    assert "classify-transactions" in after.jobs
    assert "classify-transactions" not in before.jobs
    # Stable for identical inputs — otherwise every turn retires the session.
    again = agent_mod._render_prompt_surface(
        "assistant", delegates, None, live_names=names, allowed_tools=allowed,
    )
    assert again.digest == after.digest


@pytest.mark.asyncio
async def test_build_options_splices_the_armed_surface_without_re_rendering(
    tmp_path,
) -> None:
    """The design-round finding, pinned at the PRODUCTION call site.

    ``_build_options`` must splice the surface the turn already rendered — the
    one the resume decision gated on and the one the registration stores — and
    must NOT render a second time. A second render is reachable: it happens
    after the awaited memory load, and both design reviewers reproduced a
    reload landing in that window and changing the result, which would store a
    digest describing a prompt the session never had.

    Pinning "the blocks came out the other side" alone is not enough — a
    re-render of an unchanged surface produces identical text and would pass.
    So this also asserts the render count, which is what a broken carry moves.
    """
    from agent import Agent
    from agent_registry import AgentRegistry
    from channels import ChannelManager
    from config import (
        AgentConfig, CharacterConfig, MemoryConfig, ToolsConfig,
    )
    from mcp_registry import McpServerRegistry
    from session_registry import SessionRegistry

    try:
        from tests.role_artifact_stub import STUB_ROLE_ARTIFACT
    except ImportError:
        from role_artifact_stub import STUB_ROLE_ARTIFACT
    try:
        from tests.session_reg_helpers import RESIDENT_DIGEST, resident_prov
        from tests.session_reg_helpers import resident_role_id
    except ImportError:
        from session_reg_helpers import RESIDENT_DIGEST, resident_prov
        from session_reg_helpers import resident_role_id

    cfg = AgentConfig(
        role_artifact=STUB_ROLE_ARTIFACT, role="assistant",
        model="claude-sonnet-4-6", system_prompt="You are helpful.",
        character=CharacterConfig(name="Test"),
        tools=ToolsConfig(allowed=["Read"], permission_mode="acceptEdits"),
        memory=MemoryConfig(token_budget=1000),
        role_id=resident_role_id("assistant"), kind="resident",
        binding_digest=RESIDENT_DIGEST,
        speaker_provenance=resident_prov("assistant"),
    )
    agent = Agent(
        config=cfg,
        session_registry=SessionRegistry(str(tmp_path / "sessions.json")),
        mcp_registry=McpServerRegistry(),
        channel_manager=ChannelManager(),
    )

    sentinel = agent_mod.PromptSurface(
        delegates="<delegates>\n- SENTINEL-DELEGATE\n</delegates>",
        jobs="<jobs>\n- SENTINEL-JOB\n</jobs>",
        digest="sha256:" + "c" * 64,
    )

    renders = {"n": 0}
    real = agent_mod._render_prompt_surface

    def _counting(*args, **kwargs):
        renders["n"] += 1
        return real(*args, **kwargs)

    monkeypatch_token = agent_mod._prompt_surface_var.set(sentinel)
    original = agent_mod._render_prompt_surface
    agent_mod._render_prompt_surface = _counting
    try:
        opts = await agent._build_options(
            channel="telegram", channel_key="k",
            resume_sid=None,
        )
    finally:
        agent_mod._render_prompt_surface = original
        agent_mod._prompt_surface_var.reset(monkeypatch_token)

    prompt = opts.system_prompt or ""
    assert "SENTINEL-DELEGATE" in prompt
    assert "SENTINEL-JOB" in prompt
    assert renders["n"] == 0, (
        "_build_options re-rendered the surface instead of splicing the armed "
        "one — the drift both design reviewers reproduced is back"
    )


@pytest.mark.asyncio
async def test_carrier_falls_back_to_a_fresh_render_when_unarmed() -> None:
    """A direct call with no carrier armed renders once, consistently."""
    renders = {"n": 0}
    real = agent_mod._render_prompt_surface

    def _counting(*args, **kwargs):
        renders["n"] += 1
        return real(*args, **kwargs)

    original = agent_mod._render_prompt_surface
    agent_mod._render_prompt_surface = _counting
    try:
        fresh = agent_mod._carried_prompt_surface(
            "assistant", [], None, live_names={}, allowed_tools=[],
        )
    finally:
        agent_mod._render_prompt_surface = original
    assert renders["n"] == 1
    assert fresh.digest == real("assistant", [], None, live_names={}, allowed_tools=[]).digest


async def _armed_digest(agent, channel: str, main=None) -> str:
    """The surface digest a turn of *agent*'s on *channel* is armed with, as
    the main *main* when given."""
    async with agent._armed_prompt_surface(channel, main=main):
        return agent_mod._armed_surface_digest()


async def test_a_change_of_wiring_changes_the_surface_digest(tmp_path, monkeypatch) -> None:
    """A main's list of colleagues is part of its surface: a change of wiring
    starts its conversation afresh at the next turn Casa runs there. Only a
    change that reaches the list does, and no other session's digest moves."""
    import dataclasses

    import test_main_session_options as world_mod
    import tools as tools_mod
    from config import DelegateEntry
    from plugin_fixtures import mk_registry
    from plugin_registry import reload_snapshot

    world = world_mod._household(tmp_path, monkeypatch)
    try:
        ellen, alex = world.assistant, world.finance
        ellen_main = ellen._main_identity(world_mod._typed(), use_pool=True)
        alex_main = alex._main_identity(
            world_mod._typed("finance", bot=world_mod.FINANCE_BOT), use_pool=True)
        before = {
            "ellen": await _armed_digest(ellen, "telegram", ellen_main),
            "alex": await _armed_digest(alex, "telegram", alex_main),
            "ellen voice": await _armed_digest(ellen, "voice"),
        }
        # Stable while nothing changes, and a main's differs from the same
        # agent's other sessions.
        assert await _armed_digest(ellen, "telegram", ellen_main) == before["ellen"]
        assert await _armed_digest(ellen, "telegram") != before["ellen"]

        # Alex now lists Ellen: his line for her changes; hers for him does
        # not (she reads her own entry), and nor does her voice session's.
        alex.config = dataclasses.replace(alex.config, delegates=[DelegateEntry(
            agent="assistant", purpose="the household's paperwork", when="paperwork")])
        monkeypatch.setattr(tools_mod, "_agent_role_map",
                            {**tools_mod._agent_role_map, "finance": alex.config})
        assert await _armed_digest(alex, "telegram", alex_main) != before["alex"]
        assert await _armed_digest(ellen, "telegram", ellen_main) == before["ellen"]
        assert await _armed_digest(ellen, "voice") == before["ellen voice"]

        # Ellen's list loses Alex: her list changes too.
        ellen.config = dataclasses.replace(ellen.config, delegates=[])
        monkeypatch.setattr(tools_mod, "_agent_role_map",
                            {**tools_mod._agent_role_map, "assistant": ellen.config})
        assert await _armed_digest(ellen, "telegram", ellen_main) != before["ellen"]
    finally:
        empty = tmp_path / "no-plugins"
        empty.mkdir()
        reload_snapshot(registry_path=mk_registry(empty, []), store_root=tmp_path / "store")
