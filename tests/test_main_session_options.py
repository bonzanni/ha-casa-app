"""A main's session options, and every other session's.

An agent's pooled Telegram conversation with the operator Casa is configured
with is built as the role's main. It is offered the tools that start a helper,
write to a colleague and stop a helper, and is not denied them; it accepts
messages from other sessions; it has a name, one helper definition, the mark
its plugins read, and the hook that checks whom it writes to and what a helper
calls. Every other session Casa builds keeps its three limits: no tool that
starts a sub-agent, no message to another session, none accepted from one.

Every test builds options through the production builders, for the session a
real message belongs to. Bot 111 is Casa's (the assistant, loaded from the
shipped defaults, whose role file denies ``Agent`` and ``Task``); bot 222 is a
specialist's that declares its own chat (``finance``); the operator is 42.
"""
from __future__ import annotations

import ast
import contextlib
import dataclasses
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent as agent_mod
import agent_loader
import casa_core
import claude_runtime
import hooks as hooks_mod
import role_tree
import test_own_chat_manifest as manifest
import tools as tools_mod
from agent import Agent
from agent_registry import AgentRegistry
from bus import BusMessage, MessageType
from config import DelegateEntry
from guest_run import GUEST_CHANNEL
from mcp_registry import McpServerRegistry
from plugin_fixtures import entry, mk_artifact, mk_registry
from plugin_registry import reload_snapshot
from policies import load_policies
from role_tree import MainIdentity, TreeBinding, TreeState, tree_var
from session_registry import SessionRegistry, build_scoped_session_key
from two_endpoints import CASA_BOT, FINANCE_BOT, FakeEndpoint, build_two_endpoints

APP_ROOT = Path(__file__).resolve().parents[1] / "casa" / "rootfs" / "opt" / "casa"
_DEFAULTS = APP_ROOT / "defaults"

OPERATOR = 42
GROUP = -1001234567890

# Literals on purpose: a test that read these names from the constants it is
# pinning would pass with the constants emptied.
RELAXED = {"SendMessage", "Agent", "Task"}
STILL_DENIED = {"ListAgents", "PushNotification", "ScheduleWakeup", "CronCreate"}
MAIN_TOOLS = ["Agent", "SendMessage", "TaskStop"]
WINDOW = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"


# --- the household ---------------------------------------------------------------------------

def _household(tmp_path, monkeypatch, *, operator=OPERATOR) -> SimpleNamespace:
    """The assistant and finance, each loading one plugin, over the two-bot
    transport serving *operator* (``""``: no operator is configured)."""
    eps = build_two_endpoints(
        casa=FakeEndpoint("assistant", bot_id=CASA_BOT, is_casa=True, operator=operator),
        finance=FakeEndpoint("finance", bot_id=FINANCE_BOT, operator=operator))
    monkeypatch.setattr(tools_mod, "_channel_manager", eps.manager, raising=False)

    store = tmp_path / "store"
    plugin = entry("probe", ["resident:assistant", "specialist:finance"])
    mk_artifact(store, "probe", plugin["artifact_id"], mcp_servers={"api": {}})
    reload_snapshot(registry_path=mk_registry(tmp_path, [plugin]), store_root=store)

    policies = load_policies(str(_DEFAULTS / "policies" / "disclosure.yaml"))
    assistant = agent_loader.load_agent_from_dir(
        str(_DEFAULTS / "agents" / "assistant"), policies=policies)
    assistant = dataclasses.replace(
        assistant, memory=dataclasses.replace(assistant.memory, token_budget=0),
        delegates=[DelegateEntry(agent="finance", purpose="household money",
                                 when="when it is about money")])
    finance = manifest._load(tmp_path / "finance", manifest._role(own_chat=manifest.OWN_CHAT))
    finance = dataclasses.replace(
        finance, memory=dataclasses.replace(finance.memory, token_budget=0))

    known = AgentRegistry.build(residents={"assistant": assistant},
                                specialists={"finance": finance})
    monkeypatch.setattr(tools_mod, "_agent_registry", known, raising=False)
    monkeypatch.setattr(tools_mod, "_agent_role_map",
                        {"assistant": assistant, "finance": finance}, raising=False)
    monkeypatch.setattr(tools_mod, "_mcp_registry", None, raising=False)
    registry = SessionRegistry(str(tmp_path / "sessions.json"))

    def _agent(cfg):
        cfg.cwd = str(tmp_path / "home" / cfg.role)
        return Agent(config=cfg, session_registry=registry,
                     mcp_registry=McpServerRegistry(),
                     channel_manager=eps.manager, agent_registry=known)

    return SimpleNamespace(assistant=_agent(assistant), finance=_agent(finance),
                           transport=eps.transport)


@pytest.fixture
def household(tmp_path, monkeypatch):
    """Builds the household; afterwards no plugin is installed any more."""
    yield lambda **kw: _household(tmp_path, monkeypatch, **kw)
    empty = tmp_path / "no-plugins"
    empty.mkdir()
    reload_snapshot(registry_path=mk_registry(empty, []), store_root=tmp_path / "store")


@pytest.fixture
def home(household):
    return household()


def _typed(role="assistant", *, bot=CASA_BOT, chat=OPERATOR, sender=OPERATOR,
           **context) -> BusMessage:
    """A message someone typed to the bot *bot* in the chat *chat*, as that
    bot's endpoint puts it on the bus for its agent *role*."""
    return BusMessage(
        type=MessageType.CHANNEL_IN, source="telegram", target=role, content="hello",
        channel="telegram",
        context={"chat_id": str(chat), "user_id": sender, "message_id": "7",
                 "_origin_route": "telegram", "_origin_clearance": "private",
                 "_tg_bot": bot, **context})


def _main_of(agent: Agent, msg: BusMessage):
    """The main *msg*'s turn belongs to, as its turn decides it: asked with
    whether the turn takes a pooled client (a scheduled turn does not; no
    message built here is a webhook's one-shot)."""
    return agent._main_identity(msg, use_pool=msg.type != MessageType.SCHEDULED)


async def _built(agent: Agent, msg: BusMessage):
    """The options *agent* builds for the session *msg* belongs to: under the
    key its turn gives that session, as the main its message makes the turn
    (``None`` for every turn that is not a main's), with the turn's record of
    where it came from."""
    key = build_scoped_session_key(msg.channel, agent.config.role, msg.context.get("chat_id"))
    token = agent_mod.origin_var.set(
        {k: msg.context[k] for k in ("_origin_route", "_origin_clearance")
         if k in msg.context})
    try:
        return await agent._build_options(
            channel=msg.channel, channel_key=key, resume_sid=None,
            main=_main_of(agent, msg))
    finally:
        agent_mod.origin_var.reset(token)


def _argv(opts) -> list[str]:
    """The argv the pinned SDK transport hands the CLI for *opts*."""
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
    return SubprocessCLITransport(prompt="x", options=opts)._build_command()


def _tree_matchers(opts) -> list:
    """The PreToolUse matchers of *opts* that see every call. In this
    household (no protected plugin tool, no pinned run) only the tree hook's
    matcher does."""
    return [m for m in (opts.hooks or {}).get("PreToolUse", []) if m.matcher is None]


def _assert_main(opts, *, name: str, role: str, display: str) -> None:
    denied = set(opts.disallowed_tools)
    assert not denied & RELAXED
    assert STILL_DENIED <= denied
    assert opts.tools[-3:] == MAIN_TOOLS
    assert json.loads(opts.settings)["crossSessionInbound"] == "accept"
    assert json.loads(opts.settings)["disableBundledSkills"] is True
    assert opts.extra_args == {"name": name, "replay-user-messages": None}
    assert list(opts.agents) == [f"{role}-worker"]
    helper = opts.agents[f"{role}-worker"]
    assert helper.background is True
    assert helper.tools is None and helper.skills is None
    assert helper.description == (
        f"{display}'s helper: one piece of {display}'s work, done in the background.")
    assert helper.prompt.strip()
    assert opts.env["CASA_SESSION_KIND"] == "main"
    assert len(_tree_matchers(opts)) == 1
    # What the CLI is started with: the name, the echo of what Casa writes,
    # and a deny list without the three.
    argv = _argv(opts)
    assert argv[argv.index("--name") + 1] == name
    assert "--replay-user-messages" in argv
    assert not set(argv[argv.index("--disallowedTools") + 1].split(",")) & RELAXED
    assert set(MAIN_TOOLS) <= set(argv[argv.index("--tools") + 1].split(","))


def _assert_clamped(opts) -> None:
    """The three limits, and nothing of a main's."""
    assert RELAXED <= set(opts.disallowed_tools)
    assert STILL_DENIED <= set(opts.disallowed_tools)
    assert not set(opts.tools) & set(MAIN_TOOLS)
    assert json.loads(opts.settings)["crossSessionInbound"] == "refuse"
    assert not opts.agents
    assert "name" not in (opts.extra_args or {})
    assert "CASA_SESSION_KIND" not in (opts.env or {})
    assert _tree_matchers(opts) == []
    argv = _argv(opts)
    assert "--name" not in argv
    assert RELAXED <= set(argv[argv.index("--disallowedTools") + 1].split(","))
    assert json.loads(argv[argv.index("--settings") + 1])["crossSessionInbound"] == "refuse"


# --- a main ----------------------------------------------------------------------------------

def test_the_main_variants_relax_exactly_three_denials_and_the_inbound_refusal():
    """The helpers a main's options are made with, against literal values."""
    assert claude_runtime.main_session_disallowed(
        ["Bash", "Agent", "Task", "SendMessage"]) == [
            "Bash", "ListAgents", "PushNotification", "ScheduleWakeup", "CronCreate",
            "CronDelete", "CronList", "Monitor", "RemoteTrigger", "ShareOnboardingGuide"]
    assert json.loads(claude_runtime.main_session_settings()) == {
        "disableBundledSkills": True, "crossSessionInbound": "accept"}
    # A caller's own value changes neither key.
    assert json.loads(claude_runtime.main_session_settings(
        {"crossSessionInbound": "refuse", "disableBundledSkills": False, "x": 1})) == {
            "disableBundledSkills": True, "crossSessionInbound": "accept", "x": 1}
    assert claude_runtime.main_extra_args("assistant-42") == {
        "name": "assistant-42", "replay-user-messages": None}
    assert claude_runtime.builtin_tools(["WebSearch"], skills=True, main=True) == [
        "Read", "Write", "Edit", "Glob", "Grep", "Skill", "ToolSearch", "WebSearch",
        "Agent", "SendMessage", "TaskStop"]
    # A grant that already names one of them does not name it twice.
    assert claude_runtime.builtin_tools(["Agent"], skills=False, main=True) == [
        "Read", "Write", "Edit", "Glob", "Grep", "ToolSearch", "Agent", "SendMessage",
        "TaskStop"]
    # Every other session: unchanged.
    assert claude_runtime.builtin_tools(["WebSearch"], skills=True) == [
        "Read", "Write", "Edit", "Glob", "Grep", "Skill", "ToolSearch", "WebSearch"]
    assert json.loads(claude_runtime.cli_session_settings())["crossSessionInbound"] == "refuse"


async def test_a_main_may_send_and_start_helpers(home):
    """The assistant's chat with the operator. Its role file denies ``Agent``
    and ``Task``; a main's options drop both from the denials all the same,
    because the CLI reads either name as a denial of both."""
    assert {"Agent", "Task"} <= set(home.assistant.config.tools.disallowed)

    opts = await _built(home.assistant, _typed())

    _assert_main(opts, name="assistant-42", role="assistant", display="Ellen")
    # What the role file denies beyond those two is still denied.
    assert "Bash" in opts.disallowed_tools

    # Against the same agent's session for a scheduled turn, a main differs
    # in the three denials and the three tools, and in nothing it is granted.
    other = await _built(home.assistant, _scheduled())
    assert set(other.disallowed_tools) - set(opts.disallowed_tools) == RELAXED
    assert set(opts.disallowed_tools) <= set(other.disallowed_tools)
    assert opts.tools == [*other.tools, *MAIN_TOOLS]
    assert opts.allowed_tools == other.allowed_tools
    assert {k: v for k, v in opts.env.items()
            if k not in ("CASA_SESSION_KIND", "CASA_BROKER_CLIENT", WINDOW)} == {
                k: v for k, v in other.env.items() if k != "CASA_BROKER_CLIENT"}
    # One hook more on calls about to be made, one after a compaction, and
    # no other.
    assert {event: len(ms) for event, ms in opts.hooks.items()} == {
        **{event: len(ms) + (event == "PreToolUse") for event, ms in other.hooks.items()},
        "SessionStart": 1}


async def test_a_specialists_main_too(home):
    opts = await _built(home.finance, _typed("finance", bot=FINANCE_BOT))

    _assert_main(opts, name="finance-42", role="finance", display="Alex")

    # The same specialist run for someone else's task keeps the limits, and
    # is granted what its main is but posting in its own chat.
    task = tools_mod._build_specialist_options(home.finance.config)
    _assert_clamped(task)
    assert set(task.disallowed_tools) - set(opts.disallowed_tools) == RELAXED
    assert opts.tools == [*task.tools, *MAIN_TOOLS]
    assert opts.allowed_tools == [*task.allowed_tools, "mcp__casa-framework__send_message"]


# --- what a main's helper runs on and is offered ------------------------------------------------

def _helper(opts, role: str):
    return opts.agents[f"{role}-worker"]


async def test_a_helper_runs_on_its_mains_model_and_effort(home):
    """Set on the definition, never left to the CLI's default for an unset
    field: a full model id and the effort Casa passes for it."""
    for agent, msg, model, effort in (
            (home.assistant, _typed(), "claude-opus-5-5", "medium"),
            (home.finance, _typed("finance", bot=FINANCE_BOT), "claude-sonnet-5-5", "medium")):
        opts = await _built(agent, msg)
        helper = _helper(opts, agent.config.role)
        assert (helper.model, helper.effort) == (model, effort)
        assert (opts.model, opts.effort) == (model, effort)


async def test_a_role_may_name_its_helpers_model(home):
    """``session.helper_model``: the helper runs on that model, at the effort
    Casa passes for it; the main keeps its own."""
    cfg = home.assistant.config
    cfg.session = dataclasses.replace(cfg.session, helper_model="claude-haiku-5-5")

    opts = await _built(home.assistant, _typed())

    helper = _helper(opts, "assistant")
    assert (helper.model, helper.effort) == ("claude-haiku-5-5", "low")
    assert (opts.model, opts.effort) == ("claude-opus-5-5", "medium")


def _offered_casa_tools(opts) -> list[str]:
    """Casa's framework tools the session's server is built with, by full name."""
    return [f"mcp__casa-framework__{t.name}"
            for t in tools_mod.select_casa_tools(frozenset(opts.allowed_tools))]


async def test_a_helper_is_not_offered_the_casa_tools_it_would_be_refused(home):
    opts = await _built(home.assistant, _typed())

    hidden = _helper(opts, "assistant").disallowedTools
    offered = _offered_casa_tools(opts)
    assert hidden == [n for n in offered if role_tree.worker_call_refusal(n) is not None]
    assert {"mcp__casa-framework__ask_user", "mcp__casa-framework__delegate_to_agent",
            "mcp__casa-framework__set_reminder"} <= set(hidden)
    assert "mcp__casa-framework__search_memory" in offered
    assert "mcp__casa-framework__search_memory" not in hidden
    assert not [n for n in hidden if not n.startswith("mcp__casa-")]
    # the main itself is denied none of them
    assert not set(hidden) & set(opts.disallowed_tools)


async def _built_with_pad(agent: Agent, msg: BusMessage):
    """As :func:`_built`, inside a turn of a specialist's conversation: the
    turn's session extras (its pad among them) are decided, as its turn
    decides them."""
    import specialist_session
    key = build_scoped_session_key(msg.channel, agent.config.role, msg.context.get("chat_id"))
    token = agent_mod._session_extras_var.set(
        specialist_session.session_env_and_pad(agent.config, {}, run_id=key))
    try:
        return await _built(agent, msg)
    finally:
        agent_mod._session_extras_var.reset(token)


_PAD = "mcp__casa-pad__scratchpad"
_UNCHECKED = "This call could not be checked, so it was not made. Try it again."


async def _pad_call(opts, tid: str, **args) -> tuple[str, bool]:
    """One pad call as the CLI delivers it to the session's own pad server."""
    from test_scratchpad import _rpc
    reply = await _rpc(opts, "tools/call", {"name": "scratchpad", "arguments": args,
                                            "_meta": {"claudecode/toolUseId": tid}})
    return reply["result"]["content"][0]["text"], reply["result"].get("isError", False)


def _pad_input(tid: str, **who) -> dict:
    return {**_COMMON, **who, "tool_name": _PAD, "tool_input": {"op": "write", "text": "x"},
            "tool_use_id": tid}


async def test_a_specialists_helper_is_offered_the_pad_and_has_one_of_its_own(home, monkeypatch):
    """The options a specialist's main is really built with: the pad is not
    among the tools its helper is denied, and the hook and the pad's handler
    of that one build know the same callers, so a helper's call lands in the
    helper's pad and the main's in the main's."""
    import scratchpad
    pads = scratchpad.PadStore()
    monkeypatch.setattr(scratchpad, "PADS", pads)
    key = build_scoped_session_key("telegram", "finance", OPERATOR)
    opts = await _built_with_pad(home.finance, _typed("finance", bot=FINANCE_BOT))

    assert _PAD in opts.allowed_tools
    hidden = _helper(opts, "finance").disallowedTools
    assert _PAD not in hidden
    assert "mcp__casa-framework__send_message" in hidden
    assert hidden == [n for n in [*_offered_casa_tools(opts), _PAD]
                      if role_tree.worker_call_refusal(n) is not None]
    assert pads.serves_helpers(opts.env["CASA_BROKER_CLIENT"]) is True

    matcher, = _tree_matchers(opts)
    hook, = matcher.hooks
    helper = _HELPER["agent_id"]
    with _reading_finance_main():
        assert await hook(_pad_input("toolu_h", **_HELPER), "toolu_h", {}) == {}
        assert await hook(_pad_input("toolu_m"), "toolu_m", {}) == {}
    assert (await _pad_call(opts, "toolu_h", op="write", text="the helper's"))[1] is False
    assert (await _pad_call(opts, "toolu_m", op="write", text="the main's"))[1] is False
    assert pads.lines(key) == ["the main's"]
    assert pads.lines(scratchpad.helper_key(key, helper)) == ["the helper's"]
    # a call the hook of this client never announced reaches nothing
    assert await _pad_call(opts, "toolu_unseen", op="write", text="x") == (_UNCHECKED, True)

    # A client built again for the conversation has callers of its own: what
    # the first client's hook saw says nothing to the second. (Built here for
    # a fresh session, which lets the old session's pad and its helpers' go.)
    again = await _built_with_pad(home.finance, _typed("finance", bot=FINANCE_BOT))
    assert pads.keys() == []
    with _reading_finance_main():
        assert await hook(_pad_input("toolu_2", **_HELPER), "toolu_2", {}) == {}
    assert await _pad_call(again, "toolu_2", op="write", text="x") == (_UNCHECKED, True)
    assert pads.keys() == []
    again_hook, = _tree_matchers(again)[0].hooks
    with _reading_finance_main():
        assert await again_hook(_pad_input("toolu_3", **_HELPER), "toolu_3", {}) == {}
    assert (await _pad_call(again, "toolu_3", op="write", text="anew"))[1] is False
    assert pads.keys() == [scratchpad.helper_key(key, helper)]

    # The same agent's session that is not a main (the per-turn path, a
    # delegated run) keeps the pad it always had: no table, its own key.
    import specialist_session
    token = agent_mod._session_extras_var.set(
        specialist_session.session_env_and_pad(home.finance.config, {}, run_id="S-run"))
    try:
        plain = await home.finance._build_options(
            channel="telegram", resume_sid=None, channel_key="S-run")
    finally:
        agent_mod._session_extras_var.reset(token)
    assert not plain.agents
    assert (await _pad_call(plain, "toolu_any", op="write", text="a run's"))[1] is False
    assert pads.lines("S-run") == ["a run's"]
    assert pads.serves_helpers(plain.env["CASA_BROKER_CLIENT"]) is False


async def test_a_residents_helper_has_no_pad(home):
    """Nothing attaches a pad to a resident's client, so its helper is
    offered none and told of none."""
    import scratchpad
    opts = await _built(home.assistant, _typed())

    assert scratchpad.SERVER not in opts.mcp_servers and _PAD not in opts.allowed_tools
    assert "scratchpad" not in _helper(opts, "assistant").prompt


async def test_a_main_is_not_built_around_a_pad_whose_callers_it_does_not_know(home):
    """A pad attached with no table works on one key whoever calls: a main,
    whose helpers may call the pad, is never built around one."""
    import scratchpad
    msg = _typed("finance", bot=FINANCE_BOT)
    main = _main_of(home.finance, msg)
    plain = scratchpad.attach(tools_mod._build_specialist_options(
        home.finance.config, main=True), "S1")

    with pytest.raises(RuntimeError, match="pad"):
        home.finance._as_main(plain, main)
    table = scratchpad.PadCallers()
    known = scratchpad.attach(tools_mod._build_specialist_options(
        home.finance.config, main=True), "S1", callers=table)
    assert _PAD not in _helper(home.finance._as_main(known, main, pad_callers=table),
                               "finance").disallowedTools


def _assistant_with_session(tmp_path, session: dict):
    """The shipped assistant, loaded with *session* added to its runtime.yaml."""
    import shutil

    import yaml
    home = tmp_path / "assistant"
    shutil.copytree(_DEFAULTS / "agents" / "assistant", home)
    runtime = yaml.safe_load((home / "runtime.yaml").read_text())
    runtime["session"] = {**runtime["session"], **session}
    (home / "runtime.yaml").write_text(yaml.safe_dump(runtime))
    return agent_loader.load_agent_from_dir(
        str(home), policies=load_policies(str(_DEFAULTS / "policies" / "disclosure.yaml")),
        roles_dir=str(_DEFAULTS / "roles"))


@pytest.mark.parametrize("value, model", [("haiku", "claude-haiku-5-5"),
                                          ("sonnet", "claude-sonnet-5-5"),
                                          ("opus", "claude-opus-5-5"),
                                          ("claude-sonnet-5", "claude-sonnet-5")])
def test_the_helper_model_setting_loads_as_a_full_model_id(tmp_path, value, model):
    assert _assistant_with_session(tmp_path, {"helper_model": value}).session.helper_model == model


def test_a_specialists_role_file_carries_its_helper_model(tmp_path):
    role = manifest._role(session={**manifest._ROLE["session"], "helper_model": "haiku"})
    assert manifest._load(tmp_path, role).session.helper_model == "claude-haiku-5-5"
    assert manifest._load(tmp_path / "plain", manifest._role()).session.helper_model is None


def test_an_unset_helper_model_loads_as_none(tmp_path):
    assert _assistant_with_session(tmp_path, {}).session.helper_model is None


@pytest.mark.parametrize("value", ["gpt", "claude-opus-4", "", 3])
def test_an_unknown_helper_model_fails_to_load(tmp_path, value):
    _assistant_with_session(tmp_path, {"helper_model": "haiku"})    # the key itself loads
    with pytest.raises(agent_loader.LoadError, match="helper_model"):
        _assistant_with_session(tmp_path / "bad", {"helper_model": value})


async def test_a_residents_main_is_given_the_long_session_compaction_window(home):
    opts = await _built(home.assistant, _typed())

    assert opts.env[WINDOW] == "200000"


async def test_a_short_run_specialists_main_is_given_it_too(home):
    assert home.finance.config.session.long_runs is False

    opts = await _built(home.finance, _typed("finance", bot=FINANCE_BOT))

    assert opts.env[WINDOW] == "200000"


@pytest.mark.parametrize("session", ["scheduled", "trusted webhook"])
async def test_a_scheduled_or_webhook_turn_has_no_compaction_window(home, session):
    opts = await _built(home.assistant, _OTHER_TURNS[session]())

    assert WINDOW not in opts.env


# --- every other session ---------------------------------------------------------------------

def _voice(role="assistant") -> BusMessage:
    return BusMessage(type=MessageType.CHANNEL_IN, source="voice", target=role,
                      content="hello", channel="voice",
                      context={"chat_id": "kitchen", "user_id": OPERATOR})


def _scheduled(role="assistant", *, chat="cron-morning") -> BusMessage:
    return BusMessage(type=MessageType.SCHEDULED, source="scheduler", target=role,
                      content="the morning briefing", channel="telegram",
                      context={"chat_id": chat, "trigger": "morning",
                               "_tg_bot": CASA_BOT, "_scheduled_delivery": True})


def _webhook(role="assistant", *, route="invoke") -> BusMessage:
    return BusMessage(type=MessageType.REQUEST, source="webhook", target=role,
                      content="hello", channel="webhook",
                      context={"chat_id": str(OPERATOR), "_origin_route": route,
                               "_tg_bot": CASA_BOT})


_OTHER_TURNS = {
    "voice": _voice,
    "scheduled": _scheduled,
    # A scheduled turn bypasses the pool whatever chat it names.
    "scheduled, naming the operator's chat": lambda role="assistant": _scheduled(
        role, chat=str(OPERATOR)),
    "trusted webhook": _webhook,
    "untrusted webhook": lambda role="assistant": _webhook(role, route="webhook_trigger"),
}
_DELEGATED = "delegated run"


@pytest.mark.parametrize("role", ["assistant", "finance"])
@pytest.mark.parametrize("session", [*sorted(_OTHER_TURNS), _DELEGATED])
async def test_every_other_session_keeps_the_three_clamps(home, role, session):
    """The agent that is a main in its chat with the operator, built for
    voice, a scheduled turn and a webhook (no identity, and the limits), and
    run for another agent's task (the builder that serves delegated runs)."""
    agent = getattr(home, role)
    if session == _DELEGATED:
        _assert_clamped(tools_mod._build_specialist_options(agent.config))
        return
    msg = _OTHER_TURNS[session](role)

    assert _main_of(agent, msg) is None
    # A turn that takes no pooled client is no main's, whatever it looks like.
    assert agent._main_identity(msg, use_pool=False) is None
    _assert_clamped(await _built(agent, msg))


async def test_an_identity_is_only_good_for_its_own_session(home):
    """The identity names its session: handed to the build of another one
    (the same agent on voice), it is refused, not obeyed."""
    main = _main_of(home.assistant, _typed())
    voice = _voice()
    with pytest.raises(ValueError):
        await home.assistant._build_options(
            channel="voice", resume_sid=None, main=main,
            channel_key=build_scoped_session_key("voice", "assistant", "kitchen"))
    assert _main_of(home.assistant, voice) is None


# --- which turns belong to a main ------------------------------------------------------------

def _identity(role: str, bot: int) -> MainIdentity:
    return MainIdentity(
        role=role, role_id=f"{'resident' if role == 'assistant' else 'specialist'}:{role}",
        person=OPERATOR, chat_id=OPERATOR, bot_id=bot, clearance="private",
        channel_key=build_scoped_session_key("telegram", role, OPERATOR),
        name=f"{role}-{OPERATOR}")


def test_the_operators_message_is_his_mains(home):
    assert _main_of(home.assistant, _typed()) == _identity("assistant", CASA_BOT)
    assert _main_of(home.finance, _typed("finance", bot=FINANCE_BOT)) == _identity(
        "finance", FINANCE_BOT)


async def test_a_summons_runs_in_the_operators_main(home):
    """His summons of finance's bot in a group: his own chat is the turn's
    chat, the group is only where that turn's answer is shown."""
    summons = _typed("finance", bot=FINANCE_BOT, _operator_turn=True,
                     _guest_chat={"id": GROUP, "title": "Family", "type": "supergroup"},
                     _guest_query="q-1")

    identity = _main_of(home.finance, summons)

    assert identity == _identity("finance", FINANCE_BOT)
    assert identity.chat_id == OPERATOR != GROUP
    _assert_main(await _built(home.finance, summons),
                 name="finance-42", role="finance", display="Alex")


async def test_a_setup_turn_runs_in_the_main(home):
    """A setup turn Casa starts in his chat with an agent runs in that
    agent's main, and the main's bot is the agent's own whatever bot the turn
    was born on (a setup turn is born on Casa's)."""
    context = casa_core._setup_turn_context(
        home.transport, {"synthetic": "plugin_setup", "plugin_setup_target": "finance"})
    setup = BusMessage(type=MessageType.CHANNEL_IN, source="telegram", target="finance",
                       content="set the plugin up", channel="telegram", context=context)
    assert context["_tg_bot"] == CASA_BOT

    assert _main_of(home.finance, setup) == _identity("finance", FINANCE_BOT)
    _assert_main(await _built(home.finance, setup),
                 name="finance-42", role="finance", display="Alex")


async def test_a_group_chat_is_not_a_main(home):
    """A chat that is not the operator's private one, and a friend's summons
    (its own channel, the group as its chat)."""
    in_group = _typed(chat=GROUP)
    friend = BusMessage(
        type=MessageType.CHANNEL_IN, source="telegram", target="finance", content="hi",
        channel=GUEST_CHANNEL,
        context={"chat_id": str(GROUP), "user_id": 77, "_origin_route": GUEST_CHANNEL,
                 "_tg_bot": FINANCE_BOT, "_guest_query": "q-2",
                 "_guest_chat": {"id": GROUP, "title": "Family", "type": "supergroup"}})
    someone_else = _typed(chat=77, sender=77)

    assert _main_of(home.assistant, in_group) is None
    assert _main_of(home.finance, friend) is None
    assert _main_of(home.assistant, someone_else) is None
    _assert_clamped(await _built(home.assistant, in_group))
    _assert_clamped(await _built(home.assistant, someone_else))


async def test_accept_all_mode_has_no_mains(household):
    """With no operator configured every chat is served and none is a main."""
    world = household(operator="")
    private = _typed()

    assert world.transport.operator_user_id() is None
    assert _main_of(world.assistant, private) is None
    assert _main_of(world.finance, _typed("finance", bot=FINANCE_BOT)) is None
    _assert_clamped(await _built(world.assistant, private))
    _assert_clamped(await _built(world.finance, _typed("finance", bot=FINANCE_BOT)))


def test_an_agent_without_a_chat_is_never_a_main(home):
    """A specialist that declares no chat of its own, addressed in the
    operator's chat (a turn Casa starts there)."""
    cfg = dataclasses.replace(home.finance.config, own_chat=None)
    agent = Agent(config=cfg, session_registry=home.finance._session_registry,
                  mcp_registry=McpServerRegistry(),
                  channel_manager=home.finance._channel_manager)

    assert _main_of(agent, _typed("finance", bot=CASA_BOT)) is None


# --- the hook --------------------------------------------------------------------------------

# Hook inputs in the shape the pinned CLI sends them (recorded from a live
# session; every id here is made up). A call the main makes carries no
# ``agent_id``; a call one of its helpers makes carries the helper's id and
# type.
_COMMON = {
    "session_id": "5d1c8a0e-3b7f-4c26-9e41-7a2f0c9d6b13",
    "prompt_id": "c2a4e6f8-1b3d-4f5a-8c7e-9d0b1a2c3e4f",
    "permission_mode": "acceptEdits",
    "effort": {"level": "medium"},
    "hook_event_name": "PreToolUse",
}
_HELPER = {"agent_id": "a3f09c1d2b4e5a6f7", "agent_type": "finance-worker"}


def _send_to(to: str, **who) -> dict:
    return {**_COMMON, **who, "tool_name": "SendMessage",
            "tool_input": {"to": to, "summary": "a summary", "message": "a message",
                           "type": "message", "recipient": to, "recipient_kind": "name",
                           "content": "a message"},
            "tool_use_id": "toolu_01Qm7Zt4Lx9Vb2Nc6Hd8Fk3Js"}


TO_A_COLLEAGUE = _send_to("assistant-42")
TO_AN_UNLISTED_NAME = _send_to("garden-42")
HELPERS_PLUGIN_CALL = {
    **_COMMON, **_HELPER, "tool_name": "mcp__plugin_probe_api__lookup", "tool_input": {},
    "tool_use_id": "toolu_01Wx5Yd2Rb8Gn4Tc7Mp9Kq6Lh",
    "mcp_server": {"name": "plugin_probe_api", "source": "dynamic"}}
HELPERS_SEND_MESSAGE = {
    **_COMMON, **_HELPER, "tool_name": "mcp__casa-framework__send_message",
    "tool_input": {"message": "a message", "channel": "telegram"},
    "tool_use_id": "toolu_01Bn3Vc6Xz9Lk2Jh5Gf8Ds4Ap"}
_FOUR = (TO_A_COLLEAGUE, TO_AN_UNLISTED_NAME, HELPERS_PLUGIN_CALL, HELPERS_SEND_MESSAGE)


def _reason(out: dict) -> str | None:
    """The reason a hook's answer denies the call with; ``None`` when it
    lets the call through."""
    if out == {}:
        return None
    spec = out["hookSpecificOutput"]
    assert spec["hookEventName"] == "PreToolUse" and spec["permissionDecision"] == "deny"
    return spec["permissionDecisionReason"]


class _Wake:
    """The waking of a colleague, as the hook is handed it: records whom it
    was asked for and answers *reason* (``None``: the colleague is up)."""

    def __init__(self, reason: str | None = None) -> None:
        self.asked: list[str] = []
        self.reason = reason

    async def __call__(self, role: str) -> str | None:
        self.asked.append(role)
        return self.reason


@contextlib.contextmanager
def _reading_finance_main():
    """The current task reads finance's main, as the task that reads a
    main's stream does."""
    token = tree_var.set(TreeBinding(
        identity=_identity("finance", FINANCE_BOT), state=TreeState(),
        worker_origin=lambda agent_id: {}))
    try:
        yield
    finally:
        tree_var.reset(token)


def _tree_hook(wake, role_map=lambda: tools_mod._agent_role_map):
    matcher = hooks_mod.tree_matcher(role_map, wake)
    assert matcher.matcher is None          # it sees every call
    hook, = matcher.hooks
    return hook


def _counted(caplog) -> list[str]:
    """The messages between mains counted in the log, by whom to whom."""
    return [r.getMessage().split(" ", 3)[3] for r in caplog.records
            if r.name == "role_tree" and r.getMessage().startswith("peer_messages ")]


async def test_the_tree_hook_refuses_and_allows(home, caplog):
    caplog.set_level(logging.INFO, logger="role_tree")
    wake = _Wake("unreachable")
    hook = _tree_hook(wake)

    # In a task that reads no main the hook has nothing to say, whatever the
    # call, and wakes nobody.
    assert tree_var.get() is None
    for call in _FOUR:
        assert await hook(call, call["tool_use_id"], {}) == {}
    assert wake.asked == []

    wake.reason = None
    with _reading_finance_main():
        # To a colleague the lists allow: let through, after the colleague
        # was woken.
        assert _reason(await hook(TO_A_COLLEAGUE, TO_A_COLLEAGUE["tool_use_id"], {})) is None
        assert wake.asked == ["assistant"]
        assert _counted(caplog) == ["from=finance to=assistant"]      # counted once

        # To a name the lists do not allow: refused with the names it may
        # use, and nobody is woken for it.
        refusal = _reason(await hook(TO_AN_UNLISTED_NAME, "t", {}))
        assert refusal == role_tree.recipient_refusal(
            _identity("finance", FINANCE_BOT), TO_AN_UNLISTED_NAME["tool_input"],
            agent_id=None, role_map=tools_mod._agent_role_map)
        assert "assistant-42" in refusal and "garden" not in refusal
        assert _counted(caplog) == ["from=finance to=assistant"]      # not counted
        # The same message from a helper: refused with where a helper may
        # write, its main first.
        assert _reason(await hook({**TO_AN_UNLISTED_NAME, **_HELPER}, "t", {})) == (
            "You can write to: main, assistant-42. Use the colleague's name.")
        assert wake.asked == ["assistant"]

        # A helper's call to its plugin runs; its call to a tool of Casa's
        # that talks to the person is the main's.
        assert _reason(await hook(HELPERS_PLUGIN_CALL, "t", {})) is None
        assert _reason(await hook(HELPERS_SEND_MESSAGE, "t", {})) == (
            role_tree.worker_call_refusal("mcp__casa-framework__send_message"))
        assert wake.asked == ["assistant"]


async def test_a_colleague_that_cannot_be_woken_is_not_written_to(home):
    wake = _Wake("Ellen can't be reached right now.")
    hook = _tree_hook(wake)

    with _reading_finance_main():
        assert _reason(await hook(TO_A_COLLEAGUE, "t", {})) == (
            "Ellen can't be reached right now.")
    assert wake.asked == ["assistant"]


async def test_a_helpers_own_messages_wake_nobody(home):
    """A helper writes to its main, the main to one of its helpers: both stay
    inside the session. A helper's message to a colleague is checked by role,
    like the main's."""
    wake = _Wake()
    hook = _tree_hook(wake)

    with _reading_finance_main():
        assert _reason(await hook(_send_to("main", **_HELPER), "t", {})) is None
        assert _reason(await hook(_send_to(_HELPER["agent_id"]), "t", {})) is None
        assert wake.asked == []
        assert _reason(await hook(_send_to("main"), "t", {})) is not None   # the main itself
        assert _reason(await hook(_send_to("garden-42", **_HELPER), "t", {})) is not None
        assert _reason(await hook(_send_to("assistant-42", **_HELPER), "t", {})) is None
        assert wake.asked == ["assistant"]


async def test_a_tree_hook_that_fails_denies(home):
    def _no_map():
        raise RuntimeError("no role map")

    async def _broken_wake(role: str) -> str | None:
        raise RuntimeError("no wake")

    with _reading_finance_main():
        assert _reason(await _tree_hook(_Wake(), _no_map)(TO_A_COLLEAGUE, "t", {})) is not None
        hook = _tree_hook(_broken_wake)
        assert _reason(await hook(TO_A_COLLEAGUE, "t", {})) is not None
        # A call the hook has no rule for is not touched by the failure.
        assert _reason(await hook(HELPERS_PLUGIN_CALL, "t", {})) is None


async def test_a_mains_options_carry_the_tree_hook(home, monkeypatch):
    """The hook the builder installs is that hook, reading the live role map:
    driven with the recorded calls it refuses and allows the same. A message
    to a colleague first wakes that colleague's own agent, the one Casa runs
    for the role now, telling it who is about to write."""
    woken = []

    async def wake(sender):
        woken.append(sender)
        return None
    monkeypatch.setattr(home.assistant, "wake_main", wake)
    monkeypatch.setattr(agent_mod, "active_runtime", SimpleNamespace(
        agents={"assistant": home.assistant, "finance": home.finance}))
    opts = await _built(home.finance, _typed("finance", bot=FINANCE_BOT))
    matcher, = _tree_matchers(opts)
    hook, = matcher.hooks

    with _reading_finance_main():
        assert _reason(await hook(TO_A_COLLEAGUE, "t", {})) is None
        assert woken == ["Alex"]
        assert "assistant-42" in _reason(await hook(TO_AN_UNLISTED_NAME, "t", {}))
        assert _reason(await hook(HELPERS_PLUGIN_CALL, "t", {})) is None
        assert _reason(await hook(HELPERS_SEND_MESSAGE, "t", {})) == (
            role_tree.worker_call_refusal("mcp__casa-framework__send_message"))


# --- nothing else reaches for a main's options -----------------------------------------------

# Where each of a main's variants may be called. A call anywhere else would
# build a session that is not a main with one of a main's permissions.
_MAIN_ONLY_CALLS = {
    "main_session_disallowed": {("agent.py", "Agent._build_options"),
                                ("tools.py", "_build_specialist_options")},
    "main_session_settings": {("agent.py", "Agent._build_options"),
                              ("tools.py", "_build_specialist_options")},
    "main_extra_args": {("agent.py", "Agent._as_main")},
    "tree_matcher": {("agent.py", "Agent._as_main")},
    # Every hook of a main runs a helper's call as the helper's: wrapped there
    # and nowhere else.
    "wrap_hooks": {("agent.py", "Agent._as_main")},
    "_as_main": {("agent.py", "Agent._build_options"),
                 ("agent.py", "Agent._build_specialist_session_options")},
    # Who a turn's main is: decided once per turn, where the turn is run; the
    # agent's own main, also for waking it, for asking it to carry on and for
    # writing a schedule's line into it. A
    # main's client is built only by the pooled attempt of that turn.
    "_main_identity": {("agent.py", "Agent._process")},
    "_own_main": {("agent.py", "Agent._main_identity"), ("agent.py", "Agent.wake_main"),
                  ("agent.py", "Agent.ask_to_carry_on"), ("agent.py", "Agent.close_main"),
                  ("agent.py", "schedule_line")},
    "_main_client": {("agent.py", "Agent._process")},
    # What a main and its helper are told: a main's surface, and its helper's
    # definition, and nowhere else.
    "main_prompt": {("agent.py", "_render_prompt_surface")},
    "colleagues_block": {("role_tree.py", "main_prompt")},
    "worker_prompt": {("agent.py", "Agent._as_main")},
}
# The calls that take ``main=``, and where they may be given it.
_MAIN_KEYWORD = {
    "builtin_tools": {("agent.py", "Agent._build_options"),
                      ("tools.py", "_build_specialist_options")},
    "broker_env": {("agent.py", "Agent._build_options"),
                   ("tools.py", "_build_specialist_options")},
    "broker_matchers": {("agent.py", "Agent._build_options"),
                        ("tools.py", "_build_specialist_options")},
    "_send_message_grants": {("tools.py", "_build_specialist_options")},
    "_build_specialist_options": {("agent.py", "Agent._build_specialist_session_options")},
    "_build_specialist_session_options": {("agent.py", "Agent._build_options")},
    # The pooled attempt of a turn, and no other attempt: the per-turn path
    # builds without it, also when it stands in for a pool that took no turn.
    "_build_options": {("agent.py", "Agent._process")},
    # A surface is rendered as a main's where the turn arms it, and read by
    # the two chat builders. A build splices the main's text of whatever
    # surface its turn armed, also when it builds that session as no main's
    # (the per-turn path standing in for a main's pool), so a session always
    # carries what the digest it is registered with describes.
    "_render_prompt_surface": {("agent.py", "_carried_prompt_surface"),
                               ("agent.py", "Agent._armed_prompt_surface")},
    "_carried_prompt_surface": {("agent.py", "Agent._build_options"),
                                ("agent.py", "Agent._build_specialist_session_options")},
}


def _calls(tree):
    """Yield (the module-level function or the method it is in, call) for
    every call in *tree*; a nested function's calls belong to the function
    that holds it."""
    def walk(node, scope, in_function):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield from walk(
                    child, scope if in_function else scope + [child.name], True)
                continue
            if isinstance(child, ast.ClassDef):
                yield from walk(
                    child, scope if in_function else scope + [child.name], in_function)
                continue
            if isinstance(child, ast.Call):
                yield ".".join(scope), child
            yield from walk(child, scope, in_function)
    yield from walk(tree, [], False)


def _name(node) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _called(call: ast.Call) -> str | None:
    """The function *call* calls; for ``partial(f, ...)`` that is ``f``."""
    name = _name(call.func)
    if name == "partial" and call.args:
        return _name(call.args[0])
    return name


def test_only_the_two_chat_builders_reach_for_a_mains_options():
    seen = {name: set() for name in (*_MAIN_ONLY_CALLS, *_MAIN_KEYWORD)}
    for path in sorted(APP_ROOT.rglob("*.py")):
        rel = str(path.relative_to(APP_ROOT))
        for scope, call in _calls(ast.parse(path.read_text(encoding="utf-8"))):
            name = _called(call)
            if name in _MAIN_ONLY_CALLS:
                seen[name].add((rel, scope))
            elif name in _MAIN_KEYWORD and any(k.arg == "main" for k in call.keywords):
                seen[name].add((rel, scope))
    assert seen == {**_MAIN_ONLY_CALLS, **_MAIN_KEYWORD}
