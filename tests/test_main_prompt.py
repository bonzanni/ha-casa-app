"""What a main and its helpers are told.

A main, an agent's chat with the configured operator, is told after its own
prompt how to work with helpers and colleagues, and is given the list of the
colleagues it may write to (``<colleagues>``). Its ``<delegates>`` block keeps
only the roles it cannot write to, and only for an agent that holds the tool
the block tells it to use. Its helper gets the role's own prompt as a run for
another agent's task gets it, then the helper's own rules. No other session of
the same agent is given any of this.

A change of wiring changes the list at both ends: the main of every agent
whose colleagues changed is closed, and nothing else of that agent is.

The prompt tests build real options through the production builders for the
household of the main-session option tests (the assistant loaded from the
shipped defaults, Ellen; finance, Alex, a specialist with a chat of its own;
the operator is 42). The wiring tests drive the household of the main-session
turn tests (real agents, real pools, each session's stream fed by hand).
"""
from __future__ import annotations

import asyncio
import dataclasses
import re
from types import SimpleNamespace

import pytest

import agent as agent_mod
import reload as reload_mod
import role_tree
import test_main_session_options as options_world
import tools as tools_mod
from config import DelegateEntry
from plugin_fixtures import mk_registry
from plugin_registry import reload_snapshot
from sdk_client_pool import ManagedSdkClient, interrupt_turns
from sdk_stream import StreamClient, echo, init, result, settle, text
from session_registry import build_scoped_session_key
from test_main_session_options import FINANCE_BOT, _built, _typed
from test_main_turns import (  # noqa: F401 — the household fixtures
    WAIT, _config, his, his_turn, home, household,
)

# Literals on purpose: a test that read them from the constants it pins would
# pass with the constants emptied.
FIRST_RULE = "You are the one {name} the person talks to."
LAST_RULE = "- Use delegate_to_agent only when an instruction from Casa in this turn names it."
HELPER_LAST = "say exactly what you need as your result and end: you will be resumed with the answer."
MONEY = DelegateEntry(agent="finance", purpose="household money", when="when it is about money")
PAPERWORK = DelegateEntry(agent="assistant", purpose="the household's paperwork",
                          when="when it is paperwork")
DEVICES = DelegateEntry(agent="butler", purpose="house devices", when="when it is the house")


# --- the household of the option tests ----------------------------------------------------------

@pytest.fixture
def wired(tmp_path, monkeypatch):
    """The household of the option tests; afterwards no plugin is installed."""
    yield options_world._household(tmp_path, monkeypatch)
    empty = tmp_path / "no-plugins"
    empty.mkdir()
    reload_snapshot(registry_path=mk_registry(empty, []), store_root=tmp_path / "store")


def _lists(world, monkeypatch, **lists) -> None:
    """Give each named role of *world* the list of colleagues it is given,
    in its agent's configuration and in the live role map."""
    role_map = dict(tools_mod._agent_role_map)
    for role, delegates in lists.items():
        agent = getattr(world, role)
        agent.config = dataclasses.replace(agent.config, delegates=list(delegates))
        role_map[role] = agent.config
    monkeypatch.setattr(tools_mod, "_agent_role_map", role_map)


def _with_butler(monkeypatch) -> None:
    """A resident with no chat of its own (voice only) in the live role map."""
    butler = _config("butler", "Tina", kind="resident", channels=["voice"])
    monkeypatch.setattr(tools_mod, "_agent_role_map",
                        {**tools_mod._agent_role_map, "butler": butler})


def _block(prompt: str, tag: str) -> str | None:
    """The ``<tag>`` block of *prompt*, tags included; ``None`` when absent."""
    found = re.search(rf"<{tag}>\n.*?\n</{tag}>", prompt, re.S)
    return found.group(0) if found else None


async def _main(world, role: str):
    """The options of *role*'s main: a message the operator typed to it."""
    bot = FINANCE_BOT if role == "finance" else options_world.CASA_BOT
    return await _built(getattr(world, role), _typed(role, bot=bot))


# --- the colleagues ------------------------------------------------------------------------------

async def test_a_colleague_is_listed_once(wired, monkeypatch):
    # Only Ellen's list names Alex: Ellen asks Alex for household money, and
    # Alex is told that Ellen may ask him about it, not that she is about it.
    ellen, alex = await _main(wired, "assistant"), await _main(wired, "finance")
    assert _block(ellen.system_prompt, "colleagues") == (
        "<colleagues>\n- finance-42 (Alex): household money\n</colleagues>")
    assert _block(alex.system_prompt, "colleagues") == (
        "<colleagues>\n- assistant-42 (Ellen): may ask you about household money\n"
        "</colleagues>")

    # Each lists the other: one line at each end, by what each asks the other.
    _lists(wired, monkeypatch, finance=[PAPERWORK])
    ellen, alex = await _main(wired, "assistant"), await _main(wired, "finance")
    assert _block(ellen.system_prompt, "colleagues") == (
        "<colleagues>\n- finance-42 (Alex): household money\n</colleagues>")
    assert _block(alex.system_prompt, "colleagues") == (
        "<colleagues>\n- assistant-42 (Ellen): the household's paperwork\n</colleagues>")
    assert ellen.system_prompt.count("finance-42") == 1
    assert alex.system_prompt.count("assistant-42") == 1

    # Only Alex's list names Ellen: the other way round.
    _lists(wired, monkeypatch, assistant=[], finance=[PAPERWORK])
    ellen, alex = await _main(wired, "assistant"), await _main(wired, "finance")
    assert _block(ellen.system_prompt, "colleagues") == (
        "<colleagues>\n- finance-42 (Alex): may ask you about the household's paperwork\n"
        "</colleagues>")
    assert _block(alex.system_prompt, "colleagues") == (
        "<colleagues>\n- assistant-42 (Ellen): the household's paperwork\n</colleagues>")

    # Nobody: no block at all.
    _lists(wired, monkeypatch, assistant=[], finance=[])
    for opts in (await _main(wired, "assistant"), await _main(wired, "finance")):
        assert "<colleagues>" not in opts.system_prompt


async def test_a_main_is_told_its_rules_after_its_own_prompt(wired):
    """The rules close a main's prompt, then its colleagues, for a resident
    (after its delegates and jobs) and a specialist (after its channel)."""
    for role, name in (("assistant", "Ellen"), ("finance", "Alex")):
        prompt = (await _main(wired, role)).system_prompt
        rules = role_tree.MAIN_RULES.format(name=name, role=role)
        assert rules.startswith(FIRST_RULE.format(name=name))
        assert rules.splitlines()[-1] == LAST_RULE
        assert f"start {role}-worker in the background" in rules
        assert prompt.count(rules) == 1
        tail = prompt[prompt.index(rules):]
        assert tail == f"{rules}\n\n{_block(prompt, 'colleagues')}"
        assert prompt.index("</channel_context>") < prompt.index(rules)


async def test_a_role_with_no_chat_stays_a_delegate(wired, monkeypatch):
    _with_butler(monkeypatch)
    _lists(wired, monkeypatch, assistant=[MONEY, DEVICES], finance=[DEVICES])

    ellen = (await _main(wired, "assistant")).system_prompt
    # The role it can write to is a colleague, the one it cannot stays a
    # delegate: each once, in one block.
    assert _block(ellen, "delegates") == (
        "<delegates>\n- butler (Tina) — house devices\n  Delegate when: when it is the house\n"
        "</delegates>")
    assert _block(ellen, "colleagues") == (
        "<colleagues>\n- finance-42 (Alex): household money\n</colleagues>")
    # Every other session of hers keeps today's block, both roles in it.
    voice = (await _built(wired.assistant, options_world._voice())).system_prompt
    assert "- finance (Alex) — household money" in _block(voice, "delegates")
    assert "- butler (Tina) — house devices" in _block(voice, "delegates")

    # A specialist holds no tool to delegate with: its main is never told to.
    alex = (await _main(wired, "finance")).system_prompt
    assert "mcp__casa-framework__delegate_to_agent" not in wired.finance.config.tools.allowed
    assert "<delegates>" not in alex and "Delegate when" not in alex
    assert "butler" not in alex

    # Nor is a resident's main that does not hold it.
    tools = dataclasses.replace(wired.assistant.config.tools, allowed=[
        t for t in wired.assistant.config.tools.allowed
        if t != "mcp__casa-framework__delegate_to_agent"])
    wired.assistant.config = dataclasses.replace(wired.assistant.config, tools=tools)
    ellen = (await _main(wired, "assistant")).system_prompt
    assert "<delegates>" not in ellen
    assert "- finance-42 (Alex): household money" in ellen


# --- the helper ----------------------------------------------------------------------------------

async def test_the_worker_gets_the_roles_own_prompt_and_no_memory(wired, monkeypatch):
    for role, name in (("assistant", "Ellen"), ("finance", "Alex")):
        agent = getattr(wired, role)
        agent.config = dataclasses.replace(
            agent.config, memory=dataclasses.replace(agent.config.memory, token_budget=1000))

        async def _view(*, channel, channel_key, resume_sid, resume_only=False):
            return SimpleNamespace(text="<memory>\nSECRET-FACT\n</memory>"), resume_sid
        monkeypatch.setattr(agent, "_serve_memory_view", _view)

        opts = await _main(wired, role)
        helper = opts.agents[f"{role}-worker"].prompt
        # the role's own prompt as its runs for another agent's task get it
        own = tools_mod._build_specialist_options(agent.config).system_prompt
        assert helper == f"{own.rstrip()}\n\n" + role_tree.WORKER_RULES.format(name=name)
        assert helper.endswith(HELPER_LAST)
        assert f"one piece of {name}'s work in the background" in helper
        assert "Say what you showed the person, if a tool of yours showed them anything." in helper
        # the main has the memory view, the helper has none, and nothing of
        # the chat or of what only the main is told
        assert "SECRET-FACT" in opts.system_prompt
        for only_the_mains in ("SECRET-FACT", "<channel_context>", "<colleagues>", "<delegates>",
                               "<jobs>", FIRST_RULE.format(name=name), LAST_RULE):
            assert only_the_mains not in helper


# --- every other session -------------------------------------------------------------------------

_OTHERS = {
    **options_world._OTHER_TURNS,
    "a group chat": lambda role: _typed(role, bot=_bot(role), chat=options_world.GROUP),
    "someone else's chat": lambda role: _typed(role, bot=_bot(role), chat=77, sender=77),
}
_DELEGATED = "a delegated run"
_FALLBACK = "the operator's chat built as no main's"


def _bot(role: str) -> int:
    return FINANCE_BOT if role == "finance" else options_world.CASA_BOT


async def _other(world, role: str, session: str) -> str:
    agent = getattr(world, role)
    if session == _DELEGATED:
        return tools_mod._build_specialist_options(agent.config).system_prompt
    if session == _FALLBACK:
        # The per-turn path builds the operator's chat as no main's.
        return (await agent._build_options(
            channel="telegram", resume_sid=None,
            channel_key=build_scoped_session_key("telegram", role, options_world.OPERATOR),
        )).system_prompt
    return (await _built(agent, _OTHERS[session](role))).system_prompt


@pytest.mark.parametrize("role", ["assistant", "finance"])
@pytest.mark.parametrize("session", [*sorted(_OTHERS), _DELEGATED, _FALLBACK])
async def test_no_other_session_is_given_these_rules(wired, monkeypatch, role, session):
    _lists(wired, monkeypatch, finance=[PAPERWORK])
    name = "Alex" if role == "finance" else "Ellen"
    prompt = await _other(wired, role, session)

    for mains_only in (FIRST_RULE.format(name=name), LAST_RULE, "<colleagues>",
                       f"{role}-worker", "-42 (", HELPER_LAST):
        assert mains_only not in prompt

    # What the main is told comes from these three; changed, they change the
    # main's prompt and nothing of this session's.
    main_before = (await _main(wired, role)).system_prompt
    monkeypatch.setattr(role_tree, "MAIN_RULES", "OTHER RULES {name} {role}")
    monkeypatch.setattr(role_tree, "WORKER_RULES", "OTHER HELPER RULES {name}")
    monkeypatch.setattr(role_tree, "colleagues_block", lambda identity, role_map: "OTHER LIST")
    assert (await _main(wired, role)).system_prompt != main_before
    assert await _other(wired, role, session) == prompt


# --- a change of wiring --------------------------------------------------------------------------

def _runtime(home) -> SimpleNamespace:
    """What the refresh after a role-map change reads of the runtime: the
    agents it runs and the configurations the role map is built from."""
    ellen, alex = home.ellen.agent, home.alex.agent
    return SimpleNamespace(
        agents={"assistant": ellen, "finance": alex},
        role_configs={"assistant": ellen.config},
        specialist_registry=SimpleNamespace(all_configs=lambda: {"finance": alex.config}),
        agent_registry=None, refresh_personality_maps=lambda: None)


def _unwire(home) -> None:
    """Neither agent lists the other."""
    for side in (home.ellen, home.alex):
        side.agent.config = dataclasses.replace(side.agent.config, delegates=[])
    tools_mod.sync_agent_role_map(_runtime(home))


async def _refresh(home) -> list[str]:
    actions = reload_mod._refresh_role_map(_runtime(home), context="test")
    for task in list(reload_mod._PROMPT_REFRESH_TASKS):
        await asyncio.wait_for(task, WAIT)
    return actions


async def _warm_voice(agent) -> tuple[str, ManagedSdkClient]:
    """A warm voice session of *agent*'s, in its pool."""
    key = build_scoped_session_key("voice", agent.config.role, "kitchen")
    client = ManagedSdkClient(
        None, origin_ctxvar=agent_mod.origin_var, cid_ctxvar=agent_mod.cid_var,
        engagement_ctxvar=agent._engagement_var, make_client=StreamClient)
    await client.open()
    agent._pool._entries[key] = client
    return key, client


async def test_a_change_to_ones_list_closes_the_main_at_the_other_end_and_nothing_else(home):
    ellen, alex = home.ellen, home.alex
    _unwire(home)
    await his_turn(home, ellen, "hello")
    await his_turn(home, alex, "hello")
    voice_key, voice = await _warm_voice(ellen.agent)
    ellen_main, alex_main = ellen.entry(), alex.entry()
    names = tools_mod.agent_display_names()

    # A refresh that changes nobody's colleagues closes nothing.
    await _refresh(home)
    assert ellen.entry() is ellen_main and alex.entry() is alex_main

    # Alex now lists Ellen. No name changed; both ends' colleagues did.
    alex.agent.config = dataclasses.replace(alex.agent.config, delegates=[PAPERWORK])
    await _refresh(home)

    assert tools_mod.agent_display_names() == names
    for side, main in ((ellen, ellen_main), (alex, alex_main)):
        assert side.key not in side.agent._pool._entries
        assert main.state == "closed" and side.sdk.last.disconnects == 1
    # Ellen's voice session is not her main: still connected, as it was.
    assert ellen.agent._pool._entries[voice_key] is voice
    assert voice.state == "warm" and voice._client.disconnects == 0


async def test_stop_still_reaches_a_reply_that_was_under_way_when_the_wiring_changed(home):
    ellen = home.ellen
    _unwire(home)
    await his_turn(home, ellen, "hello")
    main = ellen.entry()

    # His next message is being answered when Alex starts to list Ellen.
    msg = his("and the invoices?", ellen)
    cid = msg.context["cid"]
    await home.bus.send(msg)
    u = await ellen.sdk.wrote()
    ellen.sdk.feed(init(), echo(u), text("Looking"))
    await ellen.sdk.read()
    home.alex.agent.config = dataclasses.replace(home.alex.agent.config, delegates=[PAPERWORK])
    reload_mod._refresh_role_map(_runtime(home), context="test")
    closing = list(reload_mod._PROMPT_REFRESH_TASKS)
    await settle()

    # The close waits for his turn: Stop still finds it, as often as asked.
    assert ellen.entry() is main and main.state == "in_turn"
    assert await interrupt_turns(cid) == 1
    await settle()
    assert await interrupt_turns(cid) == 1
    assert ellen.sdk.last.disconnects == 0

    ellen.sdk.feed(result())
    await ellen.finished()
    for task in closing:
        await asyncio.wait_for(task, WAIT)
    assert await interrupt_turns(cid) == 0
    assert ellen.key not in ellen.agent._pool._entries
    assert main.state == "closed" and ellen.sdk.last.disconnects == 1
