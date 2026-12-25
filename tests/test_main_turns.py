"""An agent's chat with the operator, run as the role's main session.

For the operator nothing changes: he writes, the agent answers in his chat.
Behind it the session also has turns he did not start (a colleague's message
arrives, a helper finishes, Casa writes a line of its own), and none of those
shows him model text unless the agent posts on purpose.

Every test drives real agents over real Telegram endpoints with a recording
bot, on a real bus, and feeds each session's message stream by hand. A fed
sequence is the order of frames a main's client delivered, reduced to what
Casa reads off a frame; ids are made up, in the shape the SDK uses. Ellen
(``assistant``) is the resident on Casa's bot; Alex (``finance``) is a
specialist with a chat and a bot of his own, whose own-chat state is kept by
the real lifecycle.
"""
from __future__ import annotations

import asyncio
import contextvars
import itertools
import logging
import types
from types import SimpleNamespace

import pytest
from claude_agent_sdk import ProcessError, StreamEvent

import agent as agent_mod
import agent_inbox
import chat_notes
import hooks as hooks_mod
import own_voice
import own_voice_lifecycle as ovl
import plugin_bindings
import role_tree
import scratchpad
import sdk_client_pool
import session_gate
import tools as tools_mod
from agent import Agent
from agent_registry import AgentRegistry
from bus import BusMessage, MessageBus, MessageType
from channels.guest_reply import GuestReply
from channels.telegram import TelegramChannel
from config import (
    AgentConfig, CharacterConfig, DelegateEntry, MemoryConfig, OwnChatConfig, ToolsConfig,
)
from error_kinds import _USER_MESSAGES, ErrorKind
from ingress_identity import ingress_identity
from log_cid import cid_var, new_cid
from mcp_registry import McpServerRegistry
from memory import capture
from operator_calls import OperatorCalls
from output_boundary import TurnScope
from own_voice_world import (
    ALEX_BOT, CASA_BOT, OPERATOR, NetworkError, World, created, make_lifecycle, specialist,
    update,
)
from plugin_env_support import applied_at_start, reload_with
from plugin_fixtures import mk_registry
from plugin_registry import reload_snapshot
from provenance import turn_provenance
from role_artifact_stub import STUB_ROLE_ARTIFACT
from role_tree import MainIdentity, note_message
from sdk_client_pool import PoolClosing
from sdk_stream import (
    COMPLETION, IN_A_HELPER, PEER, SID, StreamClient, echo, init, notified, rate_limit,
    result, settle, started, system, text, tool_result, tool_use, updated, user,
)
from session_reg_helpers import RESIDENT_DIGEST, resident_prov, resident_role_id
from session_registry import SessionRegistry, build_scoped_session_key
from telegram_channel_double import MemoryBotIdStore
from test_guest_intake import _guest
from test_guest_reply import _Bot, shown
from test_main_session_options import TO_A_COLLEAGUE, _assert_clamped, _reason
from two_endpoints import build_two_endpoints

WAIT = 5.0
W1 = "a3f09c2d18e47b560"
ALEX_TOKEN = f"{ALEX_BOT}:alex-token-aaaaaaaaaaaaaaaa"
ALEX_KEY = build_scoped_session_key("telegram", "finance", OPERATOR)
ELLEN_KEY = build_scoped_session_key("telegram", "assistant", OPERATOR)

NOT_OPENED = ("Alex can't be reached: that chat hasn't been opened yet. "
              "Tell the person to open it, then ask again.")

_mids = itertools.count(70)


# --- the household ---------------------------------------------------------------------------

class Sdk:
    """The SDK clients one agent's pool builds, each over a stream the test
    feeds."""

    def __init__(self) -> None:
        self.clients: list[StreamClient] = []
        self._writes: asyncio.Queue = asyncio.Queue()
        #: when set, a client's connect waits for it
        self.connect_gate: asyncio.Event | None = None

    def __call__(self, options) -> StreamClient:
        client = StreamClient(options, writes=self._writes)
        connect, gate = client.connect, self.connect_gate

        async def held() -> None:
            if gate is not None:
                await asyncio.wait_for(gate.wait(), WAIT)
            await connect()
        client.connect = held
        self.clients.append(client)
        return client

    @property
    def last(self) -> StreamClient:
        return self.clients[-1]

    async def wrote(self) -> str:
        """The uuid of the next line written into the agent's session."""
        return await asyncio.wait_for(self._writes.get(), WAIT)

    def feed(self, *frames) -> None:
        self.last.feed(*frames)

    async def read(self) -> None:
        await self.last.read()

    def prompt(self) -> str:
        """The text of the line written last."""
        return self.last.written[-1]["message"]["content"]


class Side:
    """One agent of the household: its endpoint over a recording bot, its
    fake SDK, and every turn its queue handed it."""

    def __init__(self, agent: Agent, ep: TelegramChannel, bot: _Bot, key: str) -> None:
        self.agent, self.ep, self.bot, self.key = agent, ep, bot, key
        self.sdk = Sdk()
        agent._pool._make_client = self.sdk
        self.turns: list[BusMessage] = []
        self._ended: asyncio.Queue = asyncio.Queue()

    async def handle(self, msg: BusMessage):
        self.turns.append(msg)
        try:
            return await self.agent.handle_message(msg)
        finally:
            self._ended.put_nowait(msg)

    async def finished(self) -> BusMessage:
        """The next turn of this agent's to end, whichever way it ended."""
        return await asyncio.wait_for(self._ended.get(), WAIT)

    def entry(self):
        """The pooled client of this agent's chat with the operator."""
        return self.agent._pool._entries[self.key]

    def tree(self):
        return self.entry()._tree

    @property
    def identity(self) -> MainIdentity:
        return self.agent._main_identity(his("x", self), use_pool=True)

    async def in_session(self, call):
        """Run *call* the way the session runs a tool: with the session's own
        record and correlation id as the ambient ones."""
        entry = self.entry()
        ctx = contextvars.copy_context()
        ctx.run(agent_mod.origin_var.set, entry.origin_holder)
        ctx.run(cid_var.set, entry.cid_box)
        return await asyncio.get_running_loop().create_task(call(), context=ctx)


def _endpoint(role: str, bot_id: int, *, casa: bool, bus: MessageBus):
    bot = _Bot()
    ch = TelegramChannel(bot_token=f"{bot_id}:t", chat_id=str(OPERATOR), default_agent=role,
                         bus=bus, bot=bot, is_casa=casa, known_bot_id=bot_id)
    ch._app = types.SimpleNamespace(bot=bot)
    ch._session_registry = None
    return ch, bot


def _config(role: str, name: str, **kw) -> AgentConfig:
    return AgentConfig(
        role_artifact=STUB_ROLE_ARTIFACT, role=role, model="claude-sonnet-4-6",
        system_prompt=f"You are {name}.", character=CharacterConfig(name=name),
        tools=ToolsConfig(allowed=["Read"], permission_mode="acceptEdits"),
        memory=MemoryConfig(token_budget=0), **kw)


async def _household(tmp_path, monkeypatch, *, chat: str = "open") -> SimpleNamespace:
    """Ellen and Alex over one bus, one session registry and the two-bot
    transport; Alex's own chat is driven to *chat* (``open``, ``not_open``, or
    ``no_bot``: offered, its bot not created yet)."""
    monkeypatch.setattr(GuestReply, "start_ticker", lambda self: None)
    monkeypatch.setattr(scratchpad, "PADS", scratchpad.PadStore())
    monkeypatch.setattr(plugin_bindings, "BINDINGS",
                        plugin_bindings.BindingStore(str(tmp_path / "bindings.json")))
    empty = tmp_path / "no-plugins"
    empty.mkdir()
    reload_snapshot(registry_path=mk_registry(empty, []), store_root=tmp_path / "store")

    bus = MessageBus()
    casa_ep, casa_bot = _endpoint("assistant", CASA_BOT, casa=True, bus=bus)
    alex_ep, alex_bot = _endpoint("finance", ALEX_BOT, casa=False, bus=bus)
    eps = build_two_endpoints(casa=casa_ep, finance=alex_ep, store=MemoryBotIdStore(CASA_BOT))

    # Alex's chat, as the lifecycle records it: offered, created, bound, and
    # (unless told otherwise) opened by the operator's first message.
    world = World()
    world.configs = {"finance": specialist("Alex")}
    world.queues = {"assistant", "finance"}
    world.tokens = {ALEX_BOT: ALEX_TOKEN}
    lifecycle, host = make_lifecycle(world, tmp_path / "data", counting=False)
    ovl.install(lifecycle)
    await lifecycle.post_offer("finance", "HeyAlexTestBot")
    if chat != "no_bot":
        await lifecycle.on_created(created(ALEX_BOT, "AlexTest", "HeyAlexTestBot"), OPERATOR)
    if chat == "open":
        await lifecycle.intake(ALEX_BOT, update(1, "/start"))
    assert own_voice.own_chat_state("finance") == chat
    host.endpoints[ALEX_BOT] = alex_ep           # the endpoint bound to Alex's bot

    ellen_cfg = _config(
        "assistant", "Ellen", channels=["telegram"], role_id=resident_role_id("assistant"),
        kind="resident", binding_digest=RESIDENT_DIGEST,
        speaker_provenance=resident_prov("assistant"),
        delegates=[DelegateEntry(agent="finance", purpose="household money",
                                 when="when it is about money")])
    alex_cfg = _config(
        "finance", "Alex", role_id="specialist:finance", kind="specialist",
        own_chat=OwnChatConfig(short_description="Keeps the household's finances",
                               description="Your finances, in one chat."))
    known = AgentRegistry.build(residents={"assistant": ellen_cfg},
                                specialists={"finance": alex_cfg})
    monkeypatch.setattr(tools_mod, "_channel_manager", eps.manager, raising=False)
    monkeypatch.setattr(tools_mod, "_agent_registry", known, raising=False)
    monkeypatch.setattr(tools_mod, "_agent_role_map",
                        {"assistant": ellen_cfg, "finance": alex_cfg}, raising=False)
    monkeypatch.setattr(tools_mod, "_mcp_registry", None, raising=False)
    registry = SessionRegistry(str(tmp_path / "sessions.json"))

    def _agent(cfg):
        cfg.cwd = str(tmp_path / "home" / cfg.role)
        return Agent(config=cfg, session_registry=registry, mcp_registry=McpServerRegistry(),
                     channel_manager=eps.manager, agent_registry=known)

    ellen = Side(_agent(ellen_cfg), casa_ep, casa_bot, ELLEN_KEY)
    alex = Side(_agent(alex_cfg), alex_ep, alex_bot, ALEX_KEY)
    loops = []
    for role, side in (("assistant", ellen), ("finance", alex)):
        bus.register(role, side.handle)
        loops.append(asyncio.create_task(bus.run_agent_loop(role)))
    monkeypatch.setattr(agent_mod, "active_runtime", SimpleNamespace(
        bus=bus, agents={"assistant": ellen.agent, "finance": alex.agent}))
    return SimpleNamespace(ellen=ellen, alex=alex, bus=bus, registry=registry,
                           lifecycle=lifecycle, host=host, world=world, loops=loops,
                           transport=eps.transport, tmp_path=tmp_path)


@pytest.fixture
async def household(tmp_path, monkeypatch):
    """Builds households; afterwards every session is closed, nothing is
    installed and no lifecycle is left behind."""
    chat_notes.reset()
    agent_inbox._reset_for_tests()
    agent_mod._resumed_mains.clear()
    agent_mod._carry_on_owed.clear()
    built: list[SimpleNamespace] = []

    async def build(**kw) -> SimpleNamespace:
        built.append(await _household(tmp_path, monkeypatch, **kw))
        return built[-1]

    yield build
    for home in built:
        running = [*home.loops, *home.bus.dispatch_tasks_for("assistant"),
                   *home.bus.dispatch_tasks_for("finance")]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        for side in (home.ellen, home.alex):
            await asyncio.wait_for(side.agent.aclose(), WAIT)
    ovl.install(None)
    reload_snapshot(registry_path=mk_registry(tmp_path / "no-plugins", []),
                    store_root=tmp_path / "store")
    chat_notes.reset()
    agent_inbox._reset_for_tests()
    agent_mod._resumed_mains.clear()
    agent_mod._carry_on_owed.clear()


@pytest.fixture
async def home(household):
    return await household()


def his(words: str, side: Side | None = None, *, role: str = "finance",
        bot: int = ALEX_BOT) -> BusMessage:
    """A message the operator typed in his chat with an agent, as that agent's
    endpoint puts it on the bus."""
    if side is not None:
        role, bot = side.agent.config.role, side.ep.bot_id
    origin = ingress_identity("telegram", sender_id=str(OPERATOR),
                              sender_display_name="Op", sender_is_operator=True)
    return BusMessage(
        type=MessageType.CHANNEL_IN, source="telegram", target=role, content=words,
        channel="telegram", trusted_user_origin=origin,
        context={"chat_id": str(OPERATOR), "user_id": OPERATOR, "user_name": "Op",
                 "message_id": str(next(_mids)), "cid": new_cid(),
                 "_origin_route": "telegram",
                 "_origin_clearance": origin.server_origin.clearance,
                 "_tg_bot": bot, "_operator_turn": True, "_operator_words": words})


async def his_turn(home, side: Side, words: str, *frames, says: str = "ok",
                   total: float | None = None) -> None:
    """One plain turn of his from his message to its reply: written at once,
    echoed in a turn of its own. *frames* come between the echo and the
    answer."""
    await home.bus.send(his(words, side))
    u = await side.sdk.wrote()
    side.sdk.feed(init(), echo(u), *frames, text(says), result(total=total))
    await side.finished()


async def until(condition) -> None:
    async def spin():
        while not condition():
            await asyncio.sleep(0)
    await asyncio.wait_for(spin(), WAIT)


def drafts_begun(side: Side, monkeypatch) -> list[dict]:
    """The context of each reply draft *side*'s endpoint is asked to begin
    from now on (a turn that shows its words as they are written asks for one
    when it starts)."""
    begun: list[dict] = []
    create = side.ep.create_on_token

    def counting(context):
        begun.append(context)
        return create(context)
    monkeypatch.setattr(side.ep, "create_on_token", counting)
    return begun


def said(bot: _Bot) -> list[str]:
    """Every message the bot sent, in order, as its Markdown."""
    return [kw["rich_message"].get("markdown") for name, kw in bot.rich
            if name == "sendRichMessage"]


def everything(bot: _Bot) -> tuple:
    """Every Bot API call the bot has made, of any kind."""
    return (list(bot.sent), list(bot.rich), list(bot.drafts), list(bot.edits),
            list(bot.answers))


def notes_of(side: Side) -> list[str]:
    """The text of each line of Casa's own this agent's queue was handed."""
    return [str(m.content) for m in side.turns
            if m.context.get("synthetic") == role_tree.NOTE_MARK]


def turn_done_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.name == "sdk" and r.getMessage().startswith("turn_done")]


# --- a turn he did not start -----------------------------------------------------------------

async def test_a_colleagues_turn_posts_nothing(home, caplog):
    alex = home.alex
    await his_turn(home, alex, "hello", says="hi", total=0.01)
    assert said(alex.bot) == ["hi"]
    before = everything(alex.bot)
    touched = home.registry.get(ALEX_KEY)["last_active"]
    holder = alex.entry().origin_holder

    with caplog.at_level(logging.INFO, logger="sdk"):
        # a colleague's message starts a turn: a tool call, then an answer that
        # is for the colleague
        alex.sdk.feed(init(), user(origin=PEER), tool_use(), rate_limit())
        await alex.sdk.read()
        during = dict(holder)
        alex.sdk.feed(tool_result(), system("thinking_tokens"), text("for the colleague"),
                      result(origin=PEER, total=0.04))
        await alex.sdk.read()

    assert everything(alex.bot) == before       # no message, no draft, no edit
    assert everything(home.ellen.bot) == ([], [], [], [], [])
    # the record a call of that turn runs under is Casa's own, with none of
    # the marks of a message he wrote
    assert during["synthetic"] == "tree_note" and during["source"] == "casa"
    assert during["user_id"] is None and during["_unauthored_opening"] is True
    for mark in ("_operator_turn", "_operator_words", "_tg_request", "message_id",
                 agent_mod.MEMORY_OPENING_KEY):
        assert mark not in during
    assert (during["chat_id"], during["_tg_bot"]) == (str(OPERATOR), ALEX_BOT)
    # a card raised under it is posted at the call: it waits for no reply
    assert during["turn_scope"].reply_chat is None and during["turn_scope"].reply_out is None
    # that turn's cost is logged once, as its own, and the session stays fresh
    [line] = turn_done_lines(caplog)
    assert line.startswith("turn_done turns=1 cost_usd=0.0300 ")
    assert home.registry.get(ALEX_KEY)["last_active"] > touched


FROM_ALEX = {**PEER, "name": f"finance-{OPERATOR}"}
FROM_ALEX_LINE = ("Ellen hit an error on a message from Alex and did not finish. "
                  "If you still need it, ask again.")
BACKGROUND_LINE = ("Alex hit an error on work in the background and did not finish. "
                   "If you still need it, ask again.")


async def _sdk_turn(side, *frames):
    side.sdk.feed(init(), *frames)
    await side.sdk.read()
    await settle()


@pytest.mark.parametrize("frames, kind", [
    ([user(origin=FROM_ALEX), result(is_error=True, words="private")], "sdk_error"),
    ([text("private", error="invalid_request"), text(parent=IN_A_HELPER),
      result(origin=FROM_ALEX)], "api_error"),
    ([result(origin=FROM_ALEX, subtype="error_max_turns")], "error_max_turns"),
    ([result(origin=FROM_ALEX, stop_reason="refusal")], "refusal"),
])
async def test_a_failed_peer_turn_is_told_once_and_noted_in_both_chats(home, caplog, frames, kind):
    await his_turn(home, home.ellen, "hello")
    caplog.clear()
    await _sdk_turn(home.ellen, *frames)

    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        f"sdk_turn_failed role=assistant error={kind} senders=finance"]
    assert [m["text"] for m in home.ellen.bot.sent] == [FROM_ALEX_LINE]
    assert chat_notes.drain(CASA_BOT, OPERATOR) == [FROM_ALEX_LINE]
    assert chat_notes.drain(ALEX_BOT, OPERATOR) == [FROM_ALEX_LINE]
    assert len(home.ellen.sdk.last.written) == 1 and home.alex.sdk.clients == []


async def test_each_known_sender_is_named_once_in_arrival_order(home, monkeypatch):
    monkeypatch.setitem(agent_mod.active_runtime.agents, "law",
                        SimpleNamespace(config=_config("law", "Clara")))
    clara = user(origin={**PEER, "name": f"law-{OPERATOR}"})
    await his_turn(home, home.ellen, "hello")
    await _sdk_turn(home.ellen, clara, clara, result(origin=FROM_ALEX, is_error=True))

    line = ("Ellen hit an error on messages from Clara and Alex and did not finish. "
            "If you still need it, ask again.")
    assert [m["text"] for m in home.ellen.bot.sent] == [line]
    assert chat_notes.drain(CASA_BOT, OPERATOR) == [line]  # law shares Casa's bot
    assert chat_notes.drain(ALEX_BOT, OPERATOR) == [line]


@pytest.mark.parametrize("frames", [
    [notified(W1), init(), result(is_error=True)],
    [init(), result(origin=COMPLETION, is_error=True)],
    [init(), user(origin={**PEER, "name": "unknown-42"}), result(is_error=True)],
    [init(), result(origin={**PEER, "name": "assistant-" + "9" * 5000}, is_error=True)],
])
async def test_a_failed_completion_or_unknown_peer_is_told_as_background_work(home, frames):
    await his_turn(home, home.alex, "hello", started(W1))
    home.alex.sdk.feed(*frames)
    await home.alex.sdk.read()
    await settle()
    assert [m["text"] for m in home.ellen.bot.sent] == [BACKGROUND_LINE]
    assert chat_notes.drain(CASA_BOT, OPERATOR) == [BACKGROUND_LINE]
    assert chat_notes.drain(ALEX_BOT, OPERATOR) == []


async def test_only_the_last_root_answer_counts_and_nothing_carries_over(home):
    from test_main_long_life import compaction
    await his_turn(home, home.ellen, "hello")
    await _sdk_turn(home.ellen, user(origin=FROM_ALEX), text(error="server_error"), text(), result())
    await _sdk_turn(home.ellen, user(origin=FROM_ALEX),
                    text(error="server_error", parent=IN_A_HELPER), result())
    *frames, _ = compaction("compact", outcome="failed")
    home.ellen.sdk.feed(*frames, result(is_error=True))
    await home.ellen.sdk.read()
    await settle()
    assert home.ellen.bot.sent == []
    await _sdk_turn(home.ellen, text(error="server_error"), result(origin=COMPLETION))
    await _sdk_turn(home.ellen, result(origin=FROM_ALEX))
    assert [m["text"] for m in home.ellen.bot.sent] == [
        "Ellen hit an error on work in the background and did not finish. "
        "If you still need it, ask again."]


async def test_a_peer_sharing_a_failed_turn_of_casas_gets_no_separate_notice(home):
    await home.bus.send(his("hello", home.ellen))
    u = await home.ellen.sdk.wrote()
    home.ellen.sdk.feed(init(), echo(u), user(origin=FROM_ALEX), result(is_error=True))
    await home.ellen.finished()
    await settle()
    assert home.ellen.bot.sent == []


async def test_stopping_logs_the_failed_peer_turn_without_telling(home, monkeypatch, caplog):
    await his_turn(home, home.ellen, "hello")
    monkeypatch.setattr(agent_mod, "process_stopping", lambda: True)
    await _sdk_turn(home.ellen, result(origin=FROM_ALEX, is_error=True))
    assert caplog.messages.count("sdk_turn_failed role=assistant error=sdk_error senders=finance") == 1
    assert home.ellen.bot.sent == []


async def test_a_notice_failure_is_logged_and_the_reader_goes_on(home, monkeypatch, caplog):
    async def broken(*args, **kwargs):
        raise RuntimeError("private")

    await his_turn(home, home.ellen, "hello")
    monkeypatch.setattr(tools_mod, "tell_casa_notice", broken)
    await _sdk_turn(home.ellen, result(origin=FROM_ALEX, is_error=True))
    assert caplog.messages.count("SDK turn notice failed for assistant: RuntimeError") == 1
    await his_turn(home, home.ellen, "again", says="done")
    assert said(home.ellen.bot) == ["ok", "done"]


async def test_the_reader_continues_while_a_notice_waits_and_a_refusal_leaves_no_note(
        home, monkeypatch):
    await his_turn(home, home.ellen, "hello")
    gate = asyncio.Event()
    attempts = []

    async def held(chat, line):
        attempts.append((chat, line))
        await gate.wait()
        return False

    monkeypatch.setattr(home.ellen.ep, "deliver_casa_notice", held)
    try:
        await _sdk_turn(home.ellen, result(origin=FROM_ALEX, is_error=True))
        assert attempts == [(OPERATOR, FROM_ALEX_LINE)]
        await his_turn(home, home.ellen, "again", says="done")
        assert said(home.ellen.bot) == ["ok", "done"]
    finally:
        gate.set()
        await settle()
    assert attempts == [(OPERATOR, FROM_ALEX_LINE)]
    assert chat_notes.drain(CASA_BOT, OPERATOR) == chat_notes.drain(ALEX_BOT, OPERATOR) == []


def writing(words: str, *, parent: str | None = None) -> StreamEvent:
    """A piece of a message as the model writes it."""
    return StreamEvent(uuid="", session_id="", parent_tool_use_id=parent, event={
        "type": "content_block_delta", "delta": {"type": "text_delta", "text": words}})


async def test_his_message_after_it_is_answered_in_his_chat(home, monkeypatch):
    alex = home.alex
    await his_turn(home, alex, "hello", says="hi")
    # what each of his turns shows him while the model writes
    drafted: list[str] = []
    create = alex.ep.create_on_token

    def recording(context):
        on_token = create(context)

        async def record(written):
            drafted.append(written)
            await on_token(written)
        record.end = on_token.end
        return record
    monkeypatch.setattr(alex.ep, "create_on_token", recording)

    # a colleague's turn is running when his next message arrives
    alex.sdk.feed(init(), user(origin=PEER), tool_use())
    await alex.sdk.read()
    await home.bus.send(his("what is the total?", alex))
    await until(lambda: alex.entry().state == "in_turn")
    await settle()
    assert len(alex.sdk.last.written) == 1          # it waits, unwritten
    assert session_gate._SESSION_GATES[ALEX_KEY][0].locked()
    # the colleague's turn ends while his message holds the session: what is
    # done about its end waits for nothing his turn holds
    alex.sdk.feed(tool_result(), writing("for the "), writing("colleague"),
                  text("for the colleague"), result(origin=PEER))
    u = await alex.sdk.wrote()                      # written once the session is quiet
    alex.sdk.feed(init(), echo(u), writing("It is "), writing("42."), text("It is 42."),
                  result())
    await alex.finished()

    assert said(alex.bot) == ["hi", "It is 42."]
    assert drafted == ["It is ", "It is 42."]       # nothing of the colleague's turn
    assert len(alex.sdk.clients) == 1


async def test_his_turn_is_costed_once(home, caplog):
    alex = home.alex
    with caplog.at_level(logging.INFO, logger="sdk"):
        await his_turn(home, alex, "hello", says="hi", total=0.02)
    assert len(turn_done_lines(caplog)) == 1
    assert "cost_usd=0.0200" in turn_done_lines(caplog)[0]


async def test_a_note_turn_posts_nothing_and_a_post_on_purpose_in_it_works(home, monkeypatch):
    alex = home.alex
    captured = []
    record = capture.record

    async def recording(item):
        captured.append(item)
        return await record(item)
    monkeypatch.setattr(capture, "record", recording)
    drafts = drafts_begun(alex, monkeypatch)

    line = note_message(alex.identity, "Ellen left a file for you.")
    assert TurnScope.mint(line, alex.agent.config).streaming_allowed is False
    await home.bus.send(line)
    u = await alex.sdk.wrote()
    assert alex.sdk.prompt().endswith("Ellen left a file for you.")
    alex.sdk.feed(init(), echo(u), text("Noted."))
    await alex.sdk.read()
    in_turn = dict(alex.entry().origin_holder)
    # in that turn the agent posts on purpose
    sent = await alex.in_session(lambda: tools_mod.send_message.handler(
        {"message": "Your report is ready."}))
    assert "Error" not in sent["content"][0]["text"]
    alex.sdk.feed(text("Done."), result())
    await alex.finished()

    # what it posted on purpose, and nothing of what it answered the line
    assert said(alex.bot) == ["Your report is ready."]
    assert alex.bot.drafts == [] and alex.bot.edits == [] and alex.bot.sent == []
    assert [name for name, _kw in alex.bot.rich] == ["sendRichMessage"]
    assert drafts == []                             # no draft was begun for it
    # nothing of the line or of the answer to it is captured for memory:
    # only what the agent posted on purpose
    assert [item.text for item in captured] == ["Your report is ready."]
    assert in_turn["synthetic"] == "tree_note" and "_operator_turn" not in in_turn
    assert in_turn["turn_scope"].reply_chat is None
    # it is a turn of the session like any other: the session is kept
    assert home.registry.get(ALEX_KEY)["sdk_session_id"] == SID

    # a turn of his is captured, streamed and answered as before
    await his_turn(home, alex, "thanks", says="Any time.")
    assert said(alex.bot) == ["Your report is ready.", "Any time."]
    assert captured and len(drafts) == 1


@pytest.mark.parametrize("ending", ["an error result", "its process dies"])
async def test_a_note_turn_that_fails_tells_him_nothing(home, ending):
    alex = home.alex
    await home.bus.send(note_message(alex.identity, "Ellen left a file for you."))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("partly"))
    if ending == "an error result":
        alex.sdk.feed(result(is_error=True, subtype="error_during_execution", words="boom"))
    else:
        alex.sdk.last.end(ProcessError("Command failed", exit_code=-9))
    await alex.finished()
    # neither what it wrote nor a line of Casa's about the failure
    assert everything(alex.bot) == ([], [], [], [], [])


async def test_a_line_of_casas_runs_in_no_chat_that_is_not_a_main(home, monkeypatch):
    """A line of Casa's is written into a main. When the agent it is for has
    none by the time it runs (no operator is configured any more), it is
    dropped: it starts no session and shows nothing."""
    alex = home.alex
    line = note_message(alex.identity, "Ellen left a file for you.")
    monkeypatch.setattr(home.alex.ep, "chat_id", "")
    monkeypatch.setattr(home.ellen.ep, "chat_id", "")
    assert home.transport.operator_user_id() is None

    await home.bus.send(line)
    await alex.finished()

    assert alex.sdk.clients == []
    assert everything(alex.bot) == ([], [], [], [], [])


async def test_a_dropped_line_of_casas_leaves_the_chats_notes(home, monkeypatch):
    """What helpers showed him waits for the next turn of the agent that owns
    the chat: a line of Casa's that is dropped for want of a main does not
    take it."""
    alex = home.alex
    line = note_message(alex.identity, "Ellen left a file for you.")
    chat_notes.record(ALEX_BOT, OPERATOR, "You sent him a file: statement.pdf")
    monkeypatch.setattr(home.alex.ep, "chat_id", "")
    monkeypatch.setattr(home.ellen.ep, "chat_id", "")

    await home.bus.send(line)
    await alex.finished()
    assert alex.sdk.clients == []

    # the operator is configured again; his next turn is handed the note
    monkeypatch.setattr(home.alex.ep, "chat_id", str(OPERATOR))
    monkeypatch.setattr(home.ellen.ep, "chat_id", str(OPERATOR))
    await his_turn(home, alex, "anything new?", says="Yes.")
    assert "\n".join([agent_mod.CHAT_NOTES_FRAME,
                      "(Casa) You sent him a file: statement.pdf"]) in alex.sdk.prompt()
    assert chat_notes.drain(ALEX_BOT, OPERATOR) == []


# --- a summons -------------------------------------------------------------------------------

async def _summon(home) -> str:
    """The operator summons Alex's bot in a group: the turn its dispatcher
    queues is written into Alex's session. Returns the uuid it was written
    with."""
    assert await home.alex.ep._dispatch_summoned_turn(_guest(OPERATOR)) is True
    return await home.alex.sdk.wrote()


async def test_a_plain_summons_is_answered_in_the_group(home):
    alex = home.alex
    u = await _summon(home)
    alex.sdk.feed(init(), echo(u), text("21%."), result())
    await alex.finished()

    assert [shown(e) for e in alex.bot.edits] == ["21%."]
    assert said(alex.bot) == []                     # nothing in his own chat
    assert alex.ep._guest_replies == {}


@pytest.mark.parametrize("order", ["a completion during his turn",
                                   "a colleague's message and his in one turn"])
async def test_a_summons_that_absorbed_private_work_answers_in_private(home, order):
    alex = home.alex
    if order == "a completion during his turn":
        # a helper he started earlier finishes while his summons is answered:
        # its terminal update, then its notification, inside his turn
        await his_turn(home, alex, "look it up", tool_use("Agent"), started(W1), tool_result(),
                       says="On it.")
        u = await _summon(home)
        alex.sdk.feed(init(), echo(u), text(parent=IN_A_HELPER), updated(W1, "completed"),
                      notified(W1), system("background_tasks_changed"),
                      text("It was 12 euros."), result())
        before = ["On it."]
    else:
        # a colleague's message arrives as his is written: one turn takes up
        # both and gives one answer
        u = await _summon(home)
        alex.sdk.feed(init(), user(origin=PEER), tool_use(), rate_limit(), tool_result(),
                      echo(u), system("thinking_tokens"), text("It was 12 euros."),
                      result(origin=PEER))
        before = []
    await alex.finished()

    # the answer may speak of what the group never saw: it goes to his chat
    assert said(alex.bot) == [*before, "It was 12 euros."]
    assert [shown(e) for e in alex.bot.edits] == ["I've answered in our chat."]
    assert alex.ep._guest_replies == {}


async def test_a_private_answer_that_does_not_reach_him_is_not_announced(home, monkeypatch):
    alex = home.alex
    u = await _summon(home)

    async def refused(*_a, **_kw):
        raise RuntimeError("Telegram is down")
    monkeypatch.setattr(alex.ep, "send_response", refused)
    alex.sdk.feed(init(), user(origin=PEER), echo(u), text("It was 12 euros."),
                  result(origin=PEER))
    await alex.finished()

    [edit] = alex.bot.edits
    assert shown(edit) != "I've answered in our chat." and "12 euros" not in shown(edit)
    assert alex.ep._guest_replies == {}


# --- a helper's approval ---------------------------------------------------------------------

async def test_an_approval_a_worker_raised_does_not_cut_his_reply(home):
    alex = home.alex
    await his_turn(home, alex, "look it up", tool_use("Agent"), started(W1), tool_result(),
                   says="On it.")
    helper = alex.tree().worker_origin(W1)
    assert helper is alex.tree().worker_origin(W1)  # one record for the helper's life
    assert helper["cid"] == "w-" + W1 and "_operator_turn" not in helper

    await home.bus.send(his("and the rent?", alex))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("Before."))
    await alex.sdk.read()
    assert alex.entry().origin_holder["_operator_turn"] is True     # his turn, his marks
    mine = alex.entry().origin_holder["turn_scope"]
    assert helper["turn_scope"] is not mine
    # the helper calls a tool that needs his approval while his turn runs.
    # Wherever that approval is filed, the helper's own record or the turn's,
    # his words after it are his reply's.
    for scope in (helper["turn_scope"], mine):
        scope.note_approval("toolu_call", "pending", ("grant", 1))
    alex.sdk.feed(tool_use("mcp__plugin_bank__pay", parent=IN_A_HELPER),
                  tool_result(parent=IN_A_HELPER), text("After."), result())
    await alex.finished()

    assert said(alex.bot) == ["On it.", "Before.\n\nAfter."]
    # a card raised under the helper's record is posted at the call; a card
    # of his own turn waits for his reply
    assert helper["turn_scope"].reply_out is None and helper["turn_scope"].reply_chat is None
    assert mine.reply_chat == (ALEX_BOT, OPERATOR)

    # the record goes when the helper ends: a later helper gets its own
    alex.sdk.feed(updated(W1, "completed"), notified(W1))
    await alex.sdk.read()
    assert alex.tree().worker_origin(W1) is not helper


# --- what helpers showed him -----------------------------------------------------------------

@pytest.mark.parametrize("reopened", [False, True])
async def test_what_helpers_showed_him_is_noted_on_his_next_turn(home, reopened):
    alex = home.alex
    await his_turn(home, alex, "hello", says="hi")
    chat_notes.record(ALEX_BOT, OPERATOR, "You showed him a card: Pay 12 euros?")
    chat_notes.record(ALEX_BOT, OPERATOR, "You sent him a file: statement.pdf")
    if reopened:
        await alex.agent._pool.close_key(ALEX_KEY)

    await his_turn(home, alex, "anything new?", says="Yes.")

    assert len(alex.sdk.clients) == (2 if reopened else 1)
    prompt = alex.sdk.prompt()
    assert "\n".join([agent_mod.CHAT_NOTES_FRAME,
                      "(Casa) You showed him a card: Pay 12 euros?",
                      "(Casa) You sent him a file: statement.pdf"]) in prompt
    assert prompt.endswith("anything new?")
    assert chat_notes.drain(ALEX_BOT, OPERATOR) == []       # handed over once


# --- waking a colleague ----------------------------------------------------------------------

async def _mid_turn(home, side: Side) -> str:
    """A turn of his is running in *side*'s main: written, taken up, not
    answered yet."""
    await home.bus.send(his("hold on", side))
    u = await side.sdk.wrote()
    side.sdk.feed(init(), echo(u))
    await side.sdk.read()
    return u


async def test_a_connected_main_is_not_waited_on(home):
    ellen, alex = home.ellen, home.alex
    await _mid_turn(home, ellen)
    await _mid_turn(home, alex)
    for side in (ellen, alex):                      # each turn holds its session's gate
        assert session_gate._SESSION_GATES[side.key][0].locked()
        assert side.entry().state == "in_turn"

    # each wakes the other while both are mid-turn: both return at once
    woke = await asyncio.wait_for(asyncio.gather(
        ellen.agent.wake_main("Alex"), alex.agent.wake_main("Ellen")), 1.0)

    assert woke == [None, None]
    await settle()
    assert notes_of(ellen) == [] and notes_of(alex) == []
    assert len(ellen.sdk.last.written) == 1 and len(alex.sdk.last.written) == 1
    for side in (ellen, alex):
        side.sdk.feed(text("done"), result())
        await side.finished()


async def test_an_idle_connected_main_behind_on_the_plugin_settings_is_started_anew(
        home, monkeypatch):
    """A colleague's message reaches a connected main without a turn of
    Casa's. An idle main whose session was started before the plugin
    environment last changed would answer it on the old values, so it is
    woken like one that is not connected: the wake line's turn replaces its
    client, on the same conversation, and the sender waits for that."""
    alex = home.alex
    applied_at_start(monkeypatch, "old")
    await his_turn(home, alex, "hello")
    first = alex.sdk.last
    assert alex.entry().state == "warm"
    await reload_with(monkeypatch, "new")
    alex.sdk.connect_gate = asyncio.Event()

    waking = asyncio.create_task(alex.agent.wake_main("Ellen"))
    await settle()
    assert not waking.done()                        # the sender waits
    await until(lambda: len(alex.sdk.clients) == 2)
    assert first.disconnects == 1 and alex.entry().state == "new"
    assert not waking.done()                        # until the new session is connected
    alex.sdk.connect_gate.set()
    u = await alex.sdk.wrote()
    assert notes_of(alex) == ["Ellen is about to write to you. Nothing to do yet."]
    assert alex.sdk.last.options.resume == SID      # the conversation he was in
    assert not waking.done()                        # and the line's turn has ended
    alex.sdk.feed(init(), echo(u), text("Standing by."), result())
    await alex.finished()
    assert await asyncio.wait_for(waking, WAIT) is None
    assert said(alex.bot) == ["ok"]                 # he is shown nothing of it

    # the session is on the current settings now: taken as it is
    assert await asyncio.wait_for(alex.agent.wake_main("Ellen"), 1.0) is None
    await settle()
    assert len(notes_of(alex)) == 1 and len(alex.sdk.clients) == 2


async def test_a_main_behind_on_the_plugin_settings_with_a_helper_alive_is_taken_as_it_is(
        home, monkeypatch):
    """Replacing its client would end the helper: the main keeps the settings
    it started with, and a colleague's message goes to it as it is."""
    alex = home.alex
    applied_at_start(monkeypatch, "old")
    await his_turn(home, alex, "hello", started(W1))
    await reload_with(monkeypatch, "new")
    assert alex.entry().state == "warm" and alex.entry().helpers_alive() == ["a job"]

    waking = asyncio.create_task(alex.agent.wake_main("Ellen"))
    await settle()
    assert notes_of(alex) == [] and len(alex.sdk.clients) == 1
    assert alex.sdk.last.disconnects == 0 and alex.entry().helpers_alive() == ["a job"]
    assert await asyncio.wait_for(waking, 1.0) is None
    alex.sdk.feed(updated(W1, "completed"))
    await alex.sdk.read()


async def test_waking_an_idle_main_starts_it_with_a_note_turn(home):
    alex = home.alex
    assert alex.agent._pool.stats()["entries"] == 0

    waking = asyncio.create_task(alex.agent.wake_main("Ellen"))
    u = await alex.sdk.wrote()
    await settle()
    assert not waking.done()                        # connected, its turn still running

    assert notes_of(alex) == ["Ellen is about to write to you. Nothing to do yet."]
    assert alex.sdk.prompt().endswith("Ellen is about to write to you. Nothing to do yet.")
    assert alex.entry().is_main and alex.entry().state == "in_turn"
    alex.sdk.feed(init(), echo(u), text("Standing by."), result())
    await alex.finished()
    assert await asyncio.wait_for(waking, WAIT) is None     # it is there to take a message
    assert everything(alex.bot) == ([], [], [], [], [])     # he is shown nothing of it
    assert agent_mod._wake_turns == {}


@pytest.mark.parametrize("ending", [
    [text(error="invalid_request"), result(is_error=True)],
    [result(is_error=True)],
])
async def test_a_sender_is_refused_when_the_turn_that_wakes_its_colleague_fails(home, ending):
    """The failed turn closes the client: a message let through before that
    would have waited in it and been lost with it."""
    alex = home.alex
    waking = asyncio.create_task(alex.agent.wake_main("Ellen"))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), *ending)
    await alex.finished()

    assert await asyncio.wait_for(waking, 1.0) == "Alex can't be reached right now."
    assert agent_mod._wake_turns == {}


async def test_no_sender_is_let_through_while_a_wake_turn_runs(home, monkeypatch):
    """The CLI retries for minutes before it reports an outage. A sender that
    has waited long enough is refused, and one that comes, or comes back,
    meanwhile waits for the same turn."""
    alex = home.alex
    monkeypatch.setattr(role_tree, "WAKE_WAIT_S", 0.3)
    first = asyncio.create_task(alex.agent.wake_main("Ellen"))
    u = await alex.sdk.wrote()
    assert alex.entry().state == "in_turn"
    assert await asyncio.wait_for(first, WAIT) == "Alex can't be reached right now."
    assert await asyncio.wait_for(alex.agent.wake_main("Ellen"), WAIT) == (
        "Alex can't be reached right now.")

    monkeypatch.setattr(role_tree, "WAKE_WAIT_S", 60.0)
    others = [asyncio.create_task(alex.agent.wake_main(who)) for who in ("Ellen", "Clara")]
    await settle()
    others.pop().cancel()                           # one that gives up takes nobody along
    await settle()
    assert not others[0].done()
    alex.sdk.feed(init(), echo(u), result())
    await alex.finished()
    assert await asyncio.wait_for(others[0], WAIT) is None
    assert notes_of(alex) == ["Ellen is about to write to you. Nothing to do yet."]
    assert agent_mod._wake_turns == {}


async def test_a_main_slow_to_connect_still_holds_every_sender_until_its_wake_turn_ends(
        home, monkeypatch):
    alex = home.alex
    alex.sdk.connect_gate = asyncio.Event()
    monkeypatch.setattr(role_tree, "WAKE_WAIT_S", 0.2)
    assert await asyncio.wait_for(alex.agent.wake_main("Ellen"), WAIT) == (
        "Alex can't be reached right now.")
    assert alex.entry().state == "new"

    alex.sdk.connect_gate.set()
    u = await alex.sdk.wrote()
    again = asyncio.create_task(alex.agent.wake_main("Ellen"))
    alex.sdk.feed(init(), echo(u), result(is_error=True))
    await alex.finished()
    assert await asyncio.wait_for(again, WAIT) == "Alex can't be reached right now."
    assert len(notes_of(alex)) == 1 and agent_mod._wake_turns == {}


async def test_a_main_that_is_still_connecting_is_waited_for(home):
    """His message is starting the session when a colleague wants to write:
    the session is not there yet, so the sender waits for the line's turn,
    which comes after his."""
    alex = home.alex
    alex.sdk.connect_gate = asyncio.Event()
    await home.bus.send(his("hello", alex))
    await until(lambda: len(alex.sdk.clients) == 1)
    assert alex.entry().state == "new"              # reserved, not connected

    waking = asyncio.create_task(alex.agent.wake_main("Ellen"))
    await settle()
    assert not waking.done()
    alex.sdk.connect_gate.set()

    for says in ("hi", "Standing by."):             # his turn, then the line's
        u = await alex.sdk.wrote()
        assert not waking.done()
        alex.sdk.feed(init(), echo(u), text(says), result())
        await alex.finished()
    assert await asyncio.wait_for(waking, WAIT) is None
    assert alex.entry().state == "warm"
    assert said(alex.bot) == ["hi"]


async def test_a_session_of_the_chat_that_is_no_main_is_not_taken_for_one(home, monkeypatch):
    """The chat's session was built while it was no main (no operator was
    configured then). It can take no colleague's message: waking starts the
    main, which replaces it."""
    alex = home.alex
    operator = alex.ep.chat_id
    for side in (home.ellen, alex):
        side.ep.chat_id = ""
    _OneShot.made = []
    alex.agent._pool._make_client = _OneShot
    await home.bus.send(his("hello", alex))
    await alex.finished()
    assert alex.entry().is_main is False and alex.entry().state == "warm"
    for side in (home.ellen, alex):
        side.ep.chat_id = operator
    alex.agent._pool._make_client = alex.sdk

    waking = asyncio.create_task(alex.agent.wake_main("Ellen"))
    u = await alex.sdk.wrote()
    assert notes_of(alex) == ["Ellen is about to write to you. Nothing to do yet."]
    assert alex.entry().is_main
    alex.sdk.feed(init(), echo(u), result())
    await alex.finished()
    assert await asyncio.wait_for(waking, WAIT) is None


async def test_a_main_that_does_not_come_up_cannot_be_reached(home, monkeypatch):
    alex = home.alex
    monkeypatch.setattr(role_tree, "WAKE_WAIT_S", 0.2)
    home.bus.handlers["finance"] = None             # its queue takes the line; nothing runs it

    assert await asyncio.wait_for(alex.agent.wake_main("Ellen"), WAIT) == (
        "Alex can't be reached right now.")
    assert agent_mod._wake_turns == {}              # the next sender wakes it anew


@pytest.mark.parametrize("process", ["idle", "connected", "greeting on its way",
                                     "its bot not bound either"])
async def test_waking_a_role_whose_chat_is_not_open_says_so(household, process):
    home = await household(chat="not_open")
    alex = home.alex
    if process == "connected":
        # its session runs although he never opened the chat: a turn Casa
        # started there
        await home.bus.send(note_message(alex.identity, "A line of Casa's."))
        u = await alex.sdk.wrote()
        alex.sdk.feed(init(), echo(u), result())
        await alex.finished()
        assert alex.entry().state == "warm"
    if process == "greeting on its way":
        home.lifecycle.greeting_started(ALEX_BOT)
        # the rule for the agent's own surfaces lets them post meanwhile; a
        # colleague's message does not ride on that
        assert own_voice.require_open_chat("finance", label="Alex") is None
    if process == "its bot not bound either":
        del home.host.endpoints[ALEX_BOT]           # the chat's state is said first
    assert not own_voice.chat_was_opened("finance")
    before = list(alex.turns)

    assert await asyncio.wait_for(alex.agent.wake_main("Ellen"), 1.0) == NOT_OPENED

    await settle()
    assert alex.turns == before                     # nothing was dispatched


@pytest.mark.parametrize("chat", ["its bot is being recovered", "dormant",
                                  "coming back, its token not stored"])
async def test_waking_a_role_whose_opened_chat_is_away_says_try_later(home, monkeypatch, chat):
    """He opened the chat long ago. Whatever keeps it from being posted to
    now, there is nothing for him to open: the sender is told it cannot be
    reached now."""
    alex = home.alex
    assert own_voice.own_chat_state("finance") == "open"
    if chat == "its bot is being recovered":
        home.world.tokens[ALEX_BOT] = f"{ALEX_BOT}:alex-token-rotated-cccccccc"
        home.world.fetch_errors[ALEX_BOT] = NetworkError("timed out")
        await home.lifecycle.on_updated(
            created(ALEX_BOT, "AlexTest", "HeyAlexTestBot"), OPERATOR)
        assert own_voice.own_chat_state("finance") == "no_bot"
        assert home.lifecycle.is_recovering("finance")
    else:
        home.world.configs["finance"] = specialist("Alex", own=False)
        await home.lifecycle.on_upgrade("finance")
        assert own_voice.own_chat_state("finance") == "dormant"
    if chat == "coming back, its token not stored":
        # the role declares its chat again while the token store cannot be
        # written: the bot stays where it was being bound
        def unavailable(*_a, **_kw):
            raise ovl.TokenStoreError("op did not start")
        monkeypatch.setattr(home.lifecycle.tokens, "store", unavailable)
        home.world.configs["finance"] = specialist("Alex")
        await home.lifecycle.on_upgrade("finance")
        assert home.lifecycle.store.bots[ALEX_BOT]["phase"] == ovl.BINDING
        assert own_voice.own_chat_state("finance") == "no_bot"
        assert not home.lifecycle.is_recovering("finance")
    assert own_voice.chat_was_opened("finance")
    before = list(alex.turns)

    assert await asyncio.wait_for(alex.agent.wake_main("Ellen"), 1.0) == (
        "Alex can't be reached right now.")

    await settle()
    assert alex.turns == before and alex.sdk.clients == []      # nothing was dispatched


async def test_waking_a_role_whose_bot_was_never_created_says_to_open_its_chat(household):
    home = await household(chat="no_bot")
    alex = home.alex
    assert not own_voice.chat_was_opened("finance")

    assert await asyncio.wait_for(alex.agent.wake_main("Ellen"), 1.0) == NOT_OPENED

    await settle()
    assert alex.turns == [] and alex.sdk.clients == []


@pytest.mark.parametrize("endpoint", ["not bound yet", "bound and not ready"])
async def test_waking_a_role_whose_bot_is_not_ready_yet_says_try_later(home, endpoint):
    alex = home.alex
    assert own_voice.own_chat_state("finance") == "open"
    if endpoint == "not bound yet":
        del home.host.endpoints[ALEX_BOT]
        assert own_voice.endpoint_for("finance") is None
    else:
        alex.ep._app = None                         # the bot is not started
        assert own_voice.endpoint_for("finance") is alex.ep and alex.ep.is_ready is False

    assert await asyncio.wait_for(alex.agent.wake_main("Ellen"), 1.0) == (
        "Alex can't be reached right now.")

    await settle()
    assert alex.turns == [] and alex.sdk.clients == []


async def test_the_resident_on_casas_bot_can_be_woken(home):
    ellen = home.ellen
    assert own_voice.endpoint_for("assistant") is None      # no own-chat record for it
    assert own_voice.own_chat_state("assistant") == "not_declared"
    assert home.transport.casa_endpoint() is ellen.ep

    # Casa's endpoint is not ready: nothing is dispatched
    app, ellen.ep._app = ellen.ep._app, None
    assert await asyncio.wait_for(ellen.agent.wake_main("Alex"), 1.0) == (
        "Ellen can't be reached right now.")
    await settle()
    assert ellen.turns == []

    # ready: the line is dispatched and its turn connects the main
    ellen.ep._app = app
    waking = asyncio.create_task(ellen.agent.wake_main("Alex"))
    u = await ellen.sdk.wrote()
    assert notes_of(ellen) == ["Alex is about to write to you. Nothing to do yet."]
    ellen.sdk.feed(init(), echo(u), result())
    await ellen.finished()
    assert await asyncio.wait_for(waking, WAIT) is None
    assert everything(ellen.bot) == ([], [], [], [], [])


async def test_the_hook_of_a_main_wakes_the_colleague_it_writes_to(home, monkeypatch):
    """The hook a main's options carry asks the colleague's own agent, naming
    the sender, and may wait for it longer than the wake itself waits."""
    alex = home.alex
    asked = []

    async def wake(sender):
        asked.append(sender)
        return None if len(asked) == 1 else "Ellen can't be reached right now."
    monkeypatch.setattr(home.ellen.agent, "wake_main", wake)

    opts = await alex.agent._build_options(
        channel="telegram", channel_key=ALEX_KEY, resume_sid=None, main=alex.identity)
    matcher, = [m for m in opts.hooks["PreToolUse"] if m.matcher is None]
    hook, = matcher.hooks
    to_ellen = {**TO_A_COLLEAGUE, "tool_input": {
        **TO_A_COLLEAGUE["tool_input"], "to": f"assistant-{OPERATOR}"}}
    binding = role_tree.TreeBinding(identity=alex.identity, state=role_tree.TreeState(),
                                    worker_origin=lambda agent_id: {})
    token = role_tree.tree_var.set(binding)
    try:
        assert _reason(await hook(to_ellen, "t", {})) is None
        assert _reason(await hook(to_ellen, "t", {})) == "Ellen can't be reached right now."
    finally:
        role_tree.tree_var.reset(token)
    assert asked == ["Alex", "Alex"]
    # the SDK gives a hook 60 seconds unless its matcher says otherwise
    assert role_tree.WAKE_WAIT_S == 60.0
    assert matcher.timeout >= role_tree.WAKE_WAIT_S + 30
    assert hooks_mod.tree_matcher(dict, wake).timeout >= role_tree.WAKE_WAIT_S + 30


async def test_a_colleague_casa_does_not_run_cannot_be_reached(home, monkeypatch):
    monkeypatch.setattr(agent_mod, "active_runtime", SimpleNamespace(
        bus=home.bus, agents={"finance": home.alex.agent}))
    assert await agent_mod._wake_colleague("finance", "assistant") == (
        "Ellen can't be reached right now.")


# --- the record of a turn --------------------------------------------------------------------

async def test_the_record_of_a_turn_the_sdk_started_can_be_stored(home):
    alex = home.alex
    identity = alex.identity
    # the task that reads a session's stream has a holder, not a string, as
    # its correlation id
    token = cid_var.set(sdk_client_pool._CidBox())
    try:
        first, second = alex.agent._between_turns(identity), alex.agent._between_turns(identity)
        helper = alex.agent._worker_origin(identity, W1)
    finally:
        cid_var.reset(token)

    for record in (first, second, helper):
        assert isinstance(record["cid"], str) and record["cid"] not in ("", "-")
        assert record["synthetic"] == "tree_note" and "_operator_turn" not in record
        assert isinstance(record["turn_scope"], TurnScope)
        assert record["turn_scope"].cid == record["cid"]
    assert first["cid"] != second["cid"]
    assert helper["cid"] == "w-" + W1
    assert first["turn_scope"] is not second["turn_scope"]

    calls = OperatorCalls()
    opened = [calls.open(client_id="client", tool_use_id=f"toolu_{n}",
                         tool_name="mcp__plugin_bank__pay", role="finance", plugin="bank",
                         identity=None, origin=record)
              for n, record in enumerate((first, second))]
    assert opened[0].turn_key == first["cid"] and opened[1].turn_key == second["cid"]
    assert opened[0].operator_words is None

    # nothing that needs a message of his own runs under such a record
    token = agent_mod.origin_var.set(first)
    try:
        assert turn_provenance().transport == "other"
    finally:
        agent_mod.origin_var.reset(token)


async def test_between_turns_a_live_session_holds_a_record_of_casas(home):
    alex = home.alex
    await his_turn(home, alex, "hello", says="hi")
    holder = alex.entry().origin_holder
    resting = dict(holder)
    assert resting["synthetic"] == "tree_note" and "_operator_turn" not in resting
    assert isinstance(resting["cid"], str) and alex.entry().cid_box.value == resting["cid"]
    alex.sdk.feed(init(), user(origin=COMPLETION))
    await alex.sdk.read()
    assert holder["cid"] != resting["cid"]          # each turn the SDK starts has its own
    alex.sdk.feed(result(origin=COMPLETION))
    await alex.sdk.read()


async def test_a_delegation_report_keeps_its_original_question(home):
    """The record of a turn that reports a finished delegation carries the
    question the delegation was asked for, not the report's own text."""
    ellen = home.ellen
    report = BusMessage(
        type=MessageType.REQUEST, source="finance", target="assistant",
        content="[System notification: your delegation has returned]", channel="telegram",
        context={"chat_id": str(OPERATOR), "cid": "c-report", "_tg_bot": CASA_BOT})
    scope = TurnScope.mint(report, ellen.agent.config)

    asked = ellen.agent._origin_for(report, scope, cid="c-report",
                                    origin_question="how much was the rent?")
    assert asked["user_text"] == "how much was the rent?"
    # an empty question is a question; only its absence means the turn's text
    assert ellen.agent._origin_for(report, scope, cid="c-report",
                                   origin_question="")["user_text"] == ""
    plain = ellen.agent._origin_for(report, scope, cid="c-report")
    assert plain["user_text"] == str(report.content)
    assert plain["cid"] == "c-report" and plain["turn_scope"] is scope
    assert plain["_tg_bot"] == CASA_BOT and plain["_unauthored_opening"] is True


# --- every session that is not a main --------------------------------------------------------

class _OneShot:
    """The SDK client of a turn that takes no pooled client: one question,
    one answer, read to its result."""

    made: list = []
    prompts: list = []

    def __init__(self, options) -> None:
        type(self).made.append(options)

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def query(self, prompt, session_id="default") -> None:
        assert isinstance(prompt, str)
        type(self).prompts.append(prompt)

    async def receive_response(self):
        yield text("pong")
        yield result()


async def test_the_one_shot_fallback_is_not_a_main(home, monkeypatch):
    alex = home.alex
    _OneShot.made = []
    monkeypatch.setattr(sdk_client_pool, "_default_make_client", _OneShot)

    async def closing(**_kw):
        raise PoolClosing("pool closing")
    monkeypatch.setattr(alex.agent._pool, "turn", closing)

    await home.bus.send(his("hello", alex))
    await alex.finished()

    [opts] = _OneShot.made
    _assert_clamped(opts)                           # the three limits, and no helper definition
    assert not opts.agents and alex.sdk.clients == []
    assert said(alex.bot) == ["pong"]


async def test_only_a_mains_turn_on_the_one_shot_fallback_is_told_it_has_no_helpers(
        home, monkeypatch):
    """The fallback session keeps the main's prompt, which says to hand long
    work to a helper, without the tools to start one: that turn's notes say
    so, ahead of his words. His pooled turns and a scheduled turn are not
    told."""
    alex = home.alex
    await his_turn(home, alex, "hello", says="hi")
    assert "hello" in alex.sdk.prompt()
    assert role_tree.NO_HELPERS_NOTE not in alex.sdk.prompt()

    _OneShot.made, _OneShot.prompts = [], []
    monkeypatch.setattr(sdk_client_pool, "_default_make_client", _OneShot)

    async def closing(**_kw):
        raise PoolClosing("pool closing")
    monkeypatch.setattr(alex.agent._pool, "turn", closing)

    await home.bus.send(his("hello again", alex))
    await alex.finished()

    [prompt] = _OneShot.prompts
    assert role_tree.NO_HELPERS_NOTE in prompt
    notes, close, words = prompt.partition("</casa_notes>")
    assert role_tree.NO_HELPERS_NOTE in notes and words.strip() == "hello again"

    _OneShot.prompts = []
    await home.bus.send(BusMessage(
        type=MessageType.SCHEDULED, source="scheduler", target="finance",
        content="the morning briefing", channel="telegram",
        context={"chat_id": str(OPERATOR), "trigger": "morning", "cid": new_cid(),
                 "_tg_bot": ALEX_BOT, "_scheduled_delivery": True}))
    await alex.finished()
    [prompt] = _OneShot.prompts
    assert "the morning briefing" in prompt
    assert role_tree.NO_HELPERS_NOTE not in prompt


async def test_a_scheduled_turn_in_his_chat_is_not_a_main(home, monkeypatch):
    """A scheduled turn takes no pooled client, whatever chat it names."""
    alex = home.alex
    _OneShot.made = []
    monkeypatch.setattr(sdk_client_pool, "_default_make_client", _OneShot)
    scheduled = BusMessage(
        type=MessageType.SCHEDULED, source="scheduler", target="finance",
        content="the morning briefing", channel="telegram",
        context={"chat_id": str(OPERATOR), "trigger": "morning", "cid": new_cid(),
                 "_tg_bot": ALEX_BOT, "_scheduled_delivery": True})
    assert alex.agent._main_identity(scheduled, use_pool=False) is None

    await home.bus.send(scheduled)
    await alex.finished()

    [opts] = _OneShot.made
    _assert_clamped(opts)
    assert alex.sdk.clients == []


async def test_a_mains_turn_is_not_started_without_the_echo_of_what_casa_writes(
        home, monkeypatch):
    """A main's turn is Casa's from the echo of the message Casa wrote: on
    options that ask for no echo it would wait for ever, so it is refused
    before a session is started."""
    alex = home.alex
    monkeypatch.setattr(agent_mod, "main_extra_args", lambda name: {"name": name})

    await home.bus.send(his("hello", alex))
    await alex.finished()

    assert alex.sdk.clients == []                   # no session was started
    assert said(alex.bot) == [_USER_MESSAGES[ErrorKind.UNKNOWN]]


# --- more than one turn begins while his message waits for its echo --------------------------

async def test_a_turn_that_begins_before_his_own_changes_nothing_of_his(home):
    alex = home.alex
    await his_turn(home, alex, "hello", says="hi")
    # a colleague's message arrives as his next one is written: the turn that
    # begins is the colleague's, his own follows
    await home.bus.send(his("and now?", alex))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), user(origin=PEER), text("for the colleague"), result(origin=PEER),
                  init(), echo(u), text("Now."), result())
    await alex.finished()

    assert said(alex.bot) == ["hi", "Now."]
    assert home.registry.get(ALEX_KEY)["sdk_session_id"] == SID


async def test_a_process_that_dies_in_a_colleagues_turn_keeps_his_conversation(home):
    """His message is written; a colleague's turn begins; the process dies.
    A frame of the stream had reached his turn, so this is a fault of a
    running session, never a conversation that would not resume."""
    alex = home.alex
    await his_turn(home, alex, "hello", says="hi")
    await home.bus.send(his("and now?", alex))
    await alex.sdk.wrote()
    alex.sdk.feed(init(), user(origin=PEER))
    await alex.sdk.read()
    alex.sdk.last.end(ProcessError("Command failed", exit_code=-9))
    await alex.finished()

    assert home.registry.get(ALEX_KEY)["sdk_session_id"] == SID
    assert said(alex.bot) == ["hi", _USER_MESSAGES[ErrorKind.UNKNOWN]]

    # the colleague's turn was cut off with the process: the agent is asked to
    # carry on, on the same conversation, never one started again from blank
    u = await alex.sdk.wrote()
    assert alex.sdk.prompt().endswith(role_tree.CARRY_ON_LINE)
    alex.sdk.feed(init(), echo(u), result())
    await alex.finished()
    assert len(alex.sdk.clients) == 2
    assert [c.options.resume for c in alex.sdk.clients] == [None, SID]

    # his next message resumes the same conversation
    await home.bus.send(his("still there?", alex))
    u = await alex.sdk.wrote()
    assert alex.sdk.last.options.resume == SID
    alex.sdk.feed(init(), echo(u), text("Yes."), result())
    await alex.finished()
    assert said(alex.bot)[-1] == "Yes."


# --- what the reader tells the agent ---------------------------------------------------------

async def test_a_fact_is_taken_without_waiting_and_lets_a_cancellation_through(home):
    alex = home.alex
    await his_turn(home, alex, "hello", says="hi")
    identity = alex.identity
    # a turn of his holds the session's gate and its client: a fact of the
    # stream is still taken at once
    await _mid_turn(home, alex)
    assert session_gate._SESSION_GATES[ALEX_KEY][0].locked() and alex.entry().lock.locked()
    await asyncio.wait_for(alex.agent._on_fact(identity, init(), None, False), 1.0)
    await asyncio.wait_for(
        alex.agent._on_fact(identity, result(origin=PEER, total=0.5), 0.1, False), 1.0)
    alex.sdk.feed(text("done"), result())
    await alex.finished()

    # the registry's own lock is the one thing it waits on, and a cancellation
    # that arrives meanwhile is not swallowed
    await home.registry._lock.acquire()
    try:
        telling = asyncio.create_task(
            alex.agent._on_fact(identity, result(origin=PEER), 0.1, False))
        await settle()
        assert not telling.done()
        telling.cancel()
        with pytest.raises(asyncio.CancelledError):
            await telling
    finally:
        home.registry._lock.release()
