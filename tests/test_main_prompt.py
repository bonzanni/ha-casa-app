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
import session_gate
import test_main_session_options as options_world
import tools as tools_mod
from config import DelegateEntry
from plugin_fixtures import mk_registry
from plugin_registry import reload_snapshot
from sdk_client_pool import ManagedSdkClient, interrupt_turns
from sdk_stream import (
    StreamClient, echo, init, result, settle, started, text, tool_result, tool_use,
)
from session_registry import build_scoped_session_key
from test_main_session_options import FINANCE_BOT, _built, _typed
from test_main_turns import (  # noqa: F401 — the household fixtures
    W1, WAIT, _config, his, his_turn, home, household, notes_of, until,
)

# Literals on purpose: a test that read them from the constants it pins would
# pass with the constants emptied.
FIRST_RULE = "You are the one {name} the person talks to."
DELEGATE_WITH_LIST = (
    "- Use delegate_to_agent only for a role in the <delegates> list above, or when an "
    "instruction from Casa in this turn names it. A colleague in the list below is asked by "
    "message.")
DELEGATE_WITHOUT_LIST = (
    "- Use delegate_to_agent only when an instruction from Casa in this turn names it. A "
    "colleague in the list below is asked by message.")
POST_ON_PURPOSE = (
    "- When a turn of yours is only about one of your helpers (it wrote to you, or it finished) "
    "or about a colleague's message, the person does not see what you write. To tell them "
    "something then, call send_message with it and do not write it out again. If there is nothing "
    "they need to know, do not call it.")
REPEATED = (
    "- If you are told a message was not delivered because it repeated your previous one, do "
    "not send it again as it was: if it still matters, put it, in other words, into your next "
    "message to that colleague; if the person is waiting on it, tell them.")
DELEGATE_RULE = "Use delegate_to_agent"
HELPERS = (
    "- For work that is yours and that a helper could do with its tools: what takes a step or two, "
    "do yourself. Anything longer, hand to a helper: start {role}-worker in the background, tell "
    "the person in a line that you are on it when they are waiting for an answer, and end your "
    "turn. You are told when it finishes; the person is not: giving them the result is up to you.",
    "- A helper does not see this chat. Say what is wanted, what done looks like, what you already "
    "know, the person's own words where the wording matters, and what to give back.",
    "- When a helper asks for something, or its result falls short, do not start another: message "
    "that helper by its id, also after it has finished. It still has its history. You can stop "
    "one too.",
)
HELPERS_OWN = "- A request from one of your own helpers is yours: act on it."
WORKER_RULES = (
    "You are doing one piece of {name}'s work in the background. You have the task you were given "
    "and nothing of the conversation.\n"
    "- The text above is {name}'s own prompt. Its scope and rules still bind you, but you do not "
    "talk to the person. Where it or the task needs the person's answer, another agent, or a tool "
    "you do not have, say exactly what you need as your result and end: {name} sees to it and "
    "continues you, and you still have your history.\n"
    "- Do the task with your tools. Report the answer first, then what you checked, then what you "
    "could not do. Say what you showed the person, if a tool of yours showed them anything.")
HELPER_LAST = ("then what you could not do. Say what you showed the person, if a tool of yours "
               "showed them anything.")
HELPER_CONTINUED = "{name} sees to it and continues you, and you still have your history."
MEMORY_LINE = "- Of Casa's own tools, you can read memory ({reads})."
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


def _rules(prompt: str, name: str) -> list[str]:
    """The lines of the rules in a main's *prompt*: from their first line to
    the blank line before ``<colleagues>`` (or to the end)."""
    tail = prompt[prompt.index(FIRST_RULE.format(name=name)):]
    return tail.split("\n\n<colleagues>")[0].splitlines()


async def test_a_main_is_told_its_rules_after_its_own_prompt(wired):
    """The rules close a main's prompt, then its colleagues, for a resident
    (after its delegates) and a specialist (after its channel)."""
    for role, name in (("assistant", "Ellen"), ("finance", "Alex")):
        prompt = (await _main(wired, role)).system_prompt
        rules = _rules(prompt, name)
        assert prompt.count(FIRST_RULE.format(name=name)) == 1
        assert rules[1:5] == [*(rule.format(role=role) for rule in HELPERS), HELPERS_OWN]
        assert REPEATED in rules and "say it in other words" not in prompt
        assert prompt.endswith("\n".join(rules) + "\n\n" + _block(prompt, "colleagues"))
        assert prompt.index("</channel_context>") < prompt.index(rules[0])


# The last rule, in its three forms: the tool and a <delegates> list above it;
# the tool and no list (every delegate is a colleague); no tool.

async def test_a_main_with_delegates_is_told_when_to_use_them(wired, monkeypatch):
    _with_butler(monkeypatch)
    _lists(wired, monkeypatch, assistant=[MONEY, DEVICES])
    prompt = (await _main(wired, "assistant")).system_prompt
    rules = _rules(prompt, "Ellen")
    assert rules[-2:] == [POST_ON_PURPOSE, DELEGATE_WITH_LIST]
    assert prompt.index("</delegates>") < prompt.index(DELEGATE_WITH_LIST)
    assert prompt.index(DELEGATE_WITH_LIST) < prompt.index("<colleagues>")


async def test_a_main_whose_delegates_are_all_colleagues_is_not_told_of_a_list(wired):
    prompt = (await _main(wired, "assistant")).system_prompt
    assert "<delegates>" not in prompt
    assert _rules(prompt, "Ellen")[-2:] == [POST_ON_PURPOSE, DELEGATE_WITHOUT_LIST]


def test_the_last_rule_has_two_forms_keyed_by_a_delegates_list():
    assert role_tree.DELEGATE_RULE == {True: DELEGATE_WITH_LIST, False: DELEGATE_WITHOUT_LIST}


async def test_a_main_without_the_tool_is_not_told_of_it(wired, monkeypatch):
    _with_butler(monkeypatch)
    _lists(wired, monkeypatch, finance=[DEVICES])
    prompt = (await _main(wired, "finance")).system_prompt
    assert _rules(prompt, "Alex")[-1] == POST_ON_PURPOSE
    assert "delegate_to_agent" not in prompt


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
        # no casa-framework server in this household: no line about memory
        assert helper == f"{own.rstrip()}\n\n" + WORKER_RULES.format(name=name)
        assert helper.endswith(HELPER_LAST)
        assert HELPER_CONTINUED.format(name=name) in helper
        assert "Of Casa's own tools" not in helper
        assert f"one piece of {name}'s work in the background" in helper
        assert "Say what you showed the person, if a tool of yours showed them anything." in helper
        # the main has the memory view, the helper has none, and nothing of
        # the chat or of what only the main is told
        assert "SECRET-FACT" in opts.system_prompt
        for only_the_mains in ("SECRET-FACT", "<channel_context>", "<colleagues>", "<delegates>",
                               FIRST_RULE.format(name=name), DELEGATE_RULE):
            assert only_the_mains not in helper


def _casa_server(world, monkeypatch) -> None:
    """Serve the casa-framework server as Casa does, from each build's
    grants, to both builders of a main."""
    from mcp_registry import McpServerRegistry
    registry = McpServerRegistry()
    registry.register_sdk_factory(
        "casa-framework", lambda _role, grants: tools_mod.create_casa_tools(grants))
    monkeypatch.setattr(tools_mod, "_mcp_registry", registry, raising=False)
    for role in ("assistant", "finance"):
        monkeypatch.setattr(getattr(world, role), "_mcp_registry", registry)


def _tools(agent, *, allowed=None, disallowed=None) -> None:
    tools = agent.config.tools
    agent.config = dataclasses.replace(agent.config, tools=dataclasses.replace(
        tools,
        allowed=list(tools.allowed if allowed is None else allowed),
        disallowed=list(tools.disallowed if disallowed is None else disallowed)))


_READS = ("search_memory", "browse_memory_day", "open_memory")


async def test_a_helper_is_told_the_memory_reads_it_can_call(wired, monkeypatch):
    _casa_server(wired, monkeypatch)
    ellen = wired.assistant

    async def _line(role: str, name: str) -> str | None:
        helper = (await _main(wired, role)).agents[f"{role}-worker"].prompt
        rules = WORKER_RULES.format(name=name)
        assert rules in helper
        tail = helper[helper.index(rules) + len(rules):]
        return tail.removeprefix("\n") or None

    # The assistant's own grants: all three reads, and the line names them.
    assert all(f"mcp__casa-framework__{t}" in ellen.config.tools.allowed for t in _READS)
    assert await _line("assistant", "Ellen") == MEMORY_LINE.format(
        reads="search_memory, browse_memory_day, open_memory")

    # One read denied by the role: the line names the other two.
    _tools(ellen, disallowed=[*ellen.config.tools.disallowed, "mcp__casa-framework__open_memory"])
    assert await _line("assistant", "Ellen") == MEMORY_LINE.format(
        reads="search_memory, browse_memory_day")

    # None granted: no line at all.
    _tools(ellen, allowed=[t for t in ellen.config.tools.allowed
                           if not t.endswith(_READS)], disallowed=[])
    assert await _line("assistant", "Ellen") is None

    # A specialist granted the whole server with one read denied: the reads
    # it can call, and none of the server's other tools.
    alex = wired.finance
    assert await _line("finance", "Alex") is None
    _tools(alex, allowed=[*alex.config.tools.allowed, "mcp__casa-framework"],
           disallowed=[*alex.config.tools.disallowed, "mcp__casa-framework__browse_memory_day"])
    assert await _line("finance", "Alex") == MEMORY_LINE.format(
        reads="search_memory, open_memory")


PAD_HALF = ("you have a scratchpad of your own, kept for a day after you last use it: on long "
            "work keep your list and progress there; its run is also your calculator")


async def test_a_helper_is_told_of_its_pad_only_when_its_session_has_one(wired, monkeypatch):
    import scratchpad
    monkeypatch.setattr(scratchpad, "PADS", scratchpad.PadStore())
    alex = wired.finance

    async def _line(built) -> str | None:
        helper = (await built(alex, _typed("finance", bot=FINANCE_BOT))).agents[
            "finance-worker"].prompt
        rules = WORKER_RULES.format(name="Alex")
        assert rules in helper
        return helper[helper.index(rules) + len(rules):].removeprefix("\n") or None

    with_pad = options_world._built_with_pad
    # A turn of Alex's conversation has the pad; this household serves no
    # casa-framework server, so the line is about the pad alone.
    assert await _line(with_pad) == f"- Of Casa's own tools, {PAD_HALF}."
    # Built with no pad (nothing decided the session's extras): no line.
    assert await _line(_built) is None
    # With memory reads it can call: one line, the reads and the pad.
    _casa_server(wired, monkeypatch)
    granted = list(alex.config.tools.allowed)
    _tools(alex, allowed=[*granted, "mcp__casa-framework__search_memory",
                          "mcp__casa-framework__open_memory"])
    assert await _line(with_pad) == (
        "- Of Casa's own tools, you can read memory (search_memory, open_memory) and "
        f"{PAD_HALF}.")
    assert await _line(_built) == MEMORY_LINE.format(reads="search_memory, open_memory")
    # A role that disallows the pad has none, and its helper is told of none.
    for denied in (scratchpad.GRANT, f"mcp__{scratchpad.SERVER}"):
        _tools(alex, disallowed=[denied])
        assert await _line(with_pad) == MEMORY_LINE.format(
            reads="search_memory, open_memory")
    # The main is told of its own pad as it always was, and nothing new.
    _tools(alex, disallowed=[])
    main = (await with_pad(alex, _typed("finance", bot=FINANCE_BOT))).system_prompt
    assert main.count(scratchpad.PROMPT_LINE) == 1 and "scratchpad of your own" not in main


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

    helpers = [rule.format(role=role) for rule in HELPERS]
    for mains_only in (FIRST_RULE.format(name=name), DELEGATE_RULE, "<colleagues>",
                       f"{role}-worker", "-42 (", HELPER_LAST, HELPER_CONTINUED.format(name=name),
                       *helpers,
                       "A helper does not see this chat", "Of Casa's own tools"):
        assert mains_only not in prompt

    # What the main is told comes from these three; changed, they change the
    # main's prompt and nothing of this session's.
    main_before = (await _main(wired, role)).system_prompt
    assert all(main_before.count(rule) == 1 for rule in helpers)
    monkeypatch.setattr(role_tree, "MAIN_RULES", "OTHER RULES {name} {role}")
    monkeypatch.setattr(role_tree, "WORKER_RULES", "OTHER HELPER RULES {name}")
    monkeypatch.setattr(role_tree, "colleagues_block", lambda identity, role_map: "OTHER LIST")
    assert (await _main(wired, role)).system_prompt != main_before
    assert await _other(wired, role, session) == prompt


async def _armed_build(agent, identity, *, main):
    """Arm the surface of *identity*'s turn, as the turn does, and build that
    session's options as the main (*main*) or as the per-turn path does when
    it stands in for the main's pool; the options and the digest the turn
    registers."""
    token = agent_mod.origin_var.set(
        {"_origin_route": "telegram", "_origin_clearance": "private"})
    try:
        async with agent._armed_prompt_surface("telegram", identity):
            opts = await agent._build_options(
                channel="telegram", channel_key=identity.channel_key, resume_sid=None,
                main=identity if main else None)
            return opts, agent_mod._armed_surface_digest()
    finally:
        agent_mod.origin_var.reset(token)


@pytest.mark.parametrize("role", ["assistant", "finance"])
async def test_a_mains_turn_on_the_per_turn_path_carries_what_its_record_describes(
        wired, role):
    """A main's turn whose pool cannot take it is built as no main's, and
    registered with the main's digest. Its conversation, if it starts one,
    is resumed by the main's later turns and keeps the prompt it was created
    with: so that prompt is the main's, rules and colleagues included. Its
    options stay those of a session that is not a main."""
    agent = getattr(wired, role)
    identity = agent._main_identity(_typed(role, bot=_bot(role)), use_pool=True)
    name = "Alex" if role == "finance" else "Ellen"

    pooled, pooled_digest = await _armed_build(agent, identity, main=True)
    fallback, fallback_digest = await _armed_build(agent, identity, main=False)

    assert fallback_digest == pooled_digest
    assert fallback.system_prompt == pooled.system_prompt
    assert FIRST_RULE.format(name=name) in fallback.system_prompt
    assert _block(fallback.system_prompt, "colleagues") is not None
    options_world._assert_clamped(fallback)
    assert "Agent" not in fallback.tools and "SendMessage" not in fallback.tools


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
        make_client=StreamClient)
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
    await home.bus.send(msg)
    u = await ellen.sdk.wrote()
    ellen.sdk.feed(init(), echo(u), text("Looking"))
    await ellen.sdk.read()
    stop_key = msg.context["_turn_scope"].stop_key      # what his reply's draft carries
    home.alex.agent.config = dataclasses.replace(home.alex.agent.config, delegates=[PAPERWORK])
    reload_mod._refresh_role_map(_runtime(home), context="test")
    closing = list(reload_mod._PROMPT_REFRESH_TASKS)
    await settle()

    # The close waits for his turn: Stop still finds it, as often as asked.
    assert ellen.entry() is main and main.state == "in_turn"
    assert await interrupt_turns(stop_key) == 1
    await settle()
    assert await interrupt_turns(stop_key) == 1
    assert ellen.sdk.last.disconnects == 0

    ellen.sdk.feed(result())
    await ellen.finished()
    for task in closing:
        await asyncio.wait_for(task, WAIT)
    assert await interrupt_turns(stop_key) == 0
    assert ellen.key not in ellen.agent._pool._entries
    assert main.state == "closed" and ellen.sdk.last.disconnects == 1


async def test_the_close_after_a_change_leaves_a_main_built_since(home):
    """The close is for the client that was there when the wiring changed. A
    message of his that waited behind the reply under way runs before it: it
    starts the session on the changed prompt and may start a helper there."""
    ellen = home.ellen
    _unwire(home)
    await his_turn(home, ellen, "hello")
    before = ellen.entry()

    # A reply is under way and his next message waits for the session when
    # Alex starts to list Ellen.
    await home.bus.send(his("and the invoices?", ellen))
    u = await ellen.sdk.wrote()
    ellen.sdk.feed(init(), echo(u), text("Looking"))
    await ellen.sdk.read()
    await home.bus.send(his("and the rent?", ellen))
    await until(lambda: session_gate._SESSION_GATES[ellen.key][1] == 2)
    home.alex.agent.config = dataclasses.replace(home.alex.agent.config, delegates=[PAPERWORK])
    reload_mod._refresh_role_map(_runtime(home), context="test")
    closing = list(reload_mod._PROMPT_REFRESH_TASKS)
    assert closing
    await settle()

    # The reply ends. His next message finds the prompt changed: a new
    # session, in which the agent starts a helper.
    ellen.sdk.feed(result())
    await ellen.finished()
    u = await ellen.sdk.wrote()
    since = ellen.entry()
    assert since is not before and before.state == "closed"
    assert len(ellen.sdk.clients) == 2
    ellen.sdk.feed(init(), echo(u), tool_use("Agent"), started(W1), tool_result(),
                   text("On it."), result())
    await ellen.finished()
    for task in closing:
        await asyncio.wait_for(task, WAIT)
    await settle()

    assert ellen.entry() is since and since.state == "warm"
    assert ellen.sdk.last.disconnects == 0
    assert since.helpers_alive() == ["a job"]
    assert notes_of(ellen) == []                    # nothing was lost: no line to carry on


async def test_which_client_a_close_is_for_is_decided_when_it_is_asked(home):
    ellen = home.ellen
    await his_turn(home, ellen, "hello")
    asked_for = ellen.entry()
    closing = ellen.agent.close_main()              # asked now; it has not run yet
    await ellen.agent._pool.close_key(ellen.key)
    await his_turn(home, ellen, "hello again")      # another client, under the same key
    since = ellen.entry()
    assert since is not asked_for

    await asyncio.wait_for(closing, WAIT)

    assert ellen.entry() is since and since.state == "warm"
    assert ellen.sdk.last.disconnects == 0


async def test_a_change_with_no_main_there_schedules_no_close(home):
    _unwire(home)
    assert home.ellen.key not in home.ellen.agent._pool._entries

    home.alex.agent.config = dataclasses.replace(home.alex.agent.config, delegates=[PAPERWORK])
    actions = await _refresh(home)

    assert not any(action.startswith("close_mains_") for action in actions)
    # the main his next message starts is not closed by that change
    await his_turn(home, home.ellen, "hello")
    await settle()
    assert home.ellen.entry().state == "warm"


async def _two_mains(home, *, ellen_lists=(), alex_lists=()):
    """Both agents with the lists given and a warm main each; the two mains."""
    ellen, alex = home.ellen, home.alex
    ellen.agent.config = dataclasses.replace(ellen.agent.config, delegates=list(ellen_lists))
    alex.agent.config = dataclasses.replace(alex.agent.config, delegates=list(alex_lists))
    tools_mod.sync_agent_role_map(_runtime(home))
    await his_turn(home, ellen, "hello")
    await his_turn(home, alex, "hello")
    return ellen.entry(), alex.entry()


def _still_open(side, main) -> bool:
    return side.agent._pool._entries.get(side.key) is main and main.state == "warm"


async def test_a_colleague_renamed_closes_the_main_that_does_not_list_it(home):
    """Only Ellen lists Alex. Ellen's new name is in Alex's list of colleagues
    and in nothing of hers: Alex's main is closed, hers is not."""
    ellen, alex = home.ellen, home.alex
    ellen_main, alex_main = await _two_mains(home, ellen_lists=[MONEY])

    ellen.agent.config = dataclasses.replace(
        ellen.agent.config,
        character=dataclasses.replace(ellen.agent.config.character, name="Elena"))
    await _refresh(home)

    assert tools_mod.agent_display_names()["assistant"] == "Elena"
    assert _still_open(ellen, ellen_main)
    assert not _still_open(alex, alex_main) and alex_main.state == "closed"


async def test_a_link_that_changes_direction_closes_both_mains(home):
    """The same purpose, listed first by Alex, then by Ellen instead: each
    side's colleague is the same role for the same thing, but which way the
    link runs is not."""
    ellen, alex = home.ellen, home.alex
    same = DelegateEntry(agent="finance", purpose=PAPERWORK.purpose, when=PAPERWORK.when)
    ellen_main, alex_main = await _two_mains(home, alex_lists=[PAPERWORK])

    ellen.agent.config = dataclasses.replace(ellen.agent.config, delegates=[same])
    alex.agent.config = dataclasses.replace(alex.agent.config, delegates=[])
    await _refresh(home)

    assert ellen_main.state == "closed" and alex_main.state == "closed"
    assert ellen.key not in ellen.agent._pool._entries
    assert alex.key not in alex.agent._pool._entries


async def test_a_change_the_colleagues_do_not_show_closes_nothing(home):
    """When to ask is not in the list of colleagues: changing it closes no
    main."""
    ellen, alex = home.ellen, home.alex
    ellen_main, alex_main = await _two_mains(home, ellen_lists=[MONEY])

    ellen.agent.config = dataclasses.replace(ellen.agent.config, delegates=[
        dataclasses.replace(MONEY, when="whenever money comes up")])
    await _refresh(home)

    assert _still_open(ellen, ellen_main) and _still_open(alex, alex_main)
