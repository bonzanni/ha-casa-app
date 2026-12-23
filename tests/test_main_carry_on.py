"""After a start or a reload, each agent is asked to carry on.

Casa keeps no record of what an agent's main had in flight. After it starts,
every agent whose conversation would be resumed is sent one line of Casa's own
asking it to carry on; so is an agent whose main lost its process with work in
flight. The conversation is resumed to read the line, and Claude Code tells the
agent which helpers did not finish. An agent with nothing to resume is not
woken, and nothing of the line is posted.

The household is the one of the main-session tests (``test_main_turns``): real
agents over real Telegram endpoints with a recording bot, a real bus, the real
own-chat lifecycle, and each session's stream fed by hand. Frame orders follow
the trial logs; ids are made up in the shape the SDK uses.
"""
from __future__ import annotations

import asyncio
import weakref
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from claude_agent_sdk import ProcessError

import agent as agent_mod
import channels.telegram as telegram_mod
import chat_notes
import own_voice
import own_voice_lifecycle as ovl
import reload as reload_mod
import role_tree
import tools as tools_mod
from agent import Agent
from channels.telegram import TelegramChannel
from config import OwnChatConfig
from memory import sessions
from memory_serving_support import fact, ledger_store, wire
from own_voice_world import FIDO_BOT, created, specialist, update
from role_tree import CARRY_ON_LINE
from session_registry import build_scoped_session_key
from sdk_stream import (
    SID, echo, init, notified, result, settle, started, text, tool_use,
)
from test_guest_reply import _Bot
from test_main_turns import (  # noqa: F401 — the household fixtures
    ALEX_KEY, ALEX_TOKEN, ELLEN_KEY, OPERATOR, WAIT, Side, _config, everything,
    his, his_turn, home, household, until,
)
from test_telegram_new_reset import _new_from_him

W1, W2 = "a3f09c2d18e47b560", "a7b1e44c0d92f6a35"
# A literal on purpose: the line runs only on a conversation that is resumed.
CARRY_ON_OPENING = "This conversation was interrupted and has been resumed. "
FIDO_TOKEN = f"{FIDO_BOT}:fido-token-ffffffffffffffff"


@pytest.fixture(autouse=True)
def _nothing_resumed_or_owed():
    """Casa's memory of which mains were resumed and which are being asked:
    empty when Casa starts, and left empty."""
    agent_mod._resumed_mains.clear()
    agent_mod._carry_on_owed.clear()
    yield
    agent_mod._resumed_mains.clear()
    agent_mod._carry_on_owed.clear()


# --- helpers ---------------------------------------------------------------------------------

def lines(side: Side) -> list:
    """Every line asking *side*'s agent to carry on that its queue was handed."""
    return [m for m in side.turns if m.context.get("carry_on") is True]


async def restarted(side: Side) -> None:
    """Casa starts again: the session's process went with Casa's stop (which
    reports no loss) and Casa remembers nothing of it; the session registry
    keeps the conversation."""
    running = agent_mod._STOPPING_RUNTIMES
    agent_mod._STOPPING_RUNTIMES = weakref.WeakSet([asyncio.get_running_loop()])
    try:
        await side.agent._pool.close_key(side.key)
    finally:
        agent_mod._STOPPING_RUNTIMES = running
    agent_mod._resumed_mains.clear()


async def asked(side: Side) -> str:
    """Ask *side*'s agent to carry on; the uuid the line is written with."""
    side.agent.ask_to_carry_on()
    return await side.sdk.wrote()


def entry_of(home, key: str) -> dict:
    return dict(home.registry.get(key) or {})


class _Apps:
    """What ``Application.builder()`` builds: a fake application per bring-up,
    whose ``getMe`` answers the token's bot id. A token listed in ``failing``
    fails its next bring-up once."""

    def __init__(self) -> None:
        self.failing: set[str] = set()
        self.built: list[str] = []

    def builder(self):
        apps = self

        class _Chain:
            def token(self, token):
                self._token = token
                return self

            def request(self, _request):
                return self

            def defaults(self, _defaults):
                return self

            def update_queue(self, _queue):
                return self

            def build(self):
                return apps._app(self._token)
        return _Chain()

    def _app(self, token: str):
        self.built.append(token)
        app = MagicMock()
        for name in ("initialize", "start", "stop", "shutdown"):
            setattr(app, name, AsyncMock())
        if token in self.failing:
            self.failing.discard(token)
            app.initialize = AsyncMock(side_effect=RuntimeError("network down"))
        app.bot = MagicMock()
        app.bot.id = int(token.split(":")[0])
        app.updater = MagicMock()
        app.updater.start_polling = AsyncMock()
        app.updater.stop = AsyncMock()
        return app


@pytest.fixture
def apps(monkeypatch) -> _Apps:
    built = _Apps()
    monkeypatch.setattr(telegram_mod.Application, "builder", built.builder)
    return built


def down(ep: TelegramChannel) -> None:
    """The endpoint as Casa starts: not brought up yet."""
    ep._app = None
    ep._ready_event = asyncio.Event()
    ep._carry_on_asked = False


def starting_endpoints(home, monkeypatch) -> list[tuple]:
    """The lifecycle's host starts an agent's endpoint the way the Telegram
    host does: brought up when it is not. Returns, for every look an endpoint
    takes at whether its agent is to be asked, the agent, its chat's state
    then and whether it was asked."""
    start = home.host.start_endpoint

    async def starting(bot_id, token, role):
        await start(bot_id, token, role)
        ep = home.host.endpoints[bot_id]
        if isinstance(ep, TelegramChannel) and not ep.is_ready:
            await ep._rebuild()
    monkeypatch.setattr(home.host, "start_endpoint", starting)

    looks: list[tuple] = []
    real = agent_mod.carry_on_after_start

    def looking(role):
        state = own_voice.own_chat_state(role) if role != "assistant" else "-"
        was = real(role)
        looks.append((role, state, was))
        return was
    monkeypatch.setattr(agent_mod, "carry_on_after_start", looking)
    return looks


async def add_fido(home, monkeypatch) -> Side:
    """A third agent, Fido, a specialist with its own bot whose chat the
    operator opened."""
    world, lifecycle = home.host.w, home.lifecycle
    world.configs["fido"] = specialist("Fido")
    world.queues.add("fido")
    world.tokens[FIDO_BOT] = FIDO_TOKEN
    bot = _Bot()
    ep = TelegramChannel(bot_token=FIDO_TOKEN, chat_id=str(OPERATOR), default_agent="fido",
                         bus=home.bus, bot=bot, is_casa=False, known_bot_id=FIDO_BOT)
    ep._session_registry = None
    home.transport.add_agent_endpoint(ep, FIDO_BOT, "fido")
    home.host.endpoints[FIDO_BOT] = ep
    await lifecycle.post_offer("fido", "HeyFidoTestBot")
    await lifecycle.on_created(created(FIDO_BOT, "FidoTest", "HeyFidoTestBot"), OPERATOR)
    await lifecycle.intake(FIDO_BOT, update(2, "/start"))
    assert own_voice.own_chat_state("fido") == "open"
    cfg = _config("fido", "Fido", role_id="specialist:fido", kind="specialist",
                  own_chat=OwnChatConfig(short_description="Browses for you",
                                         description="Your browsing, in one chat."))
    cfg.cwd = str(home.tmp_path / "home" / "fido")
    fido = Side(Agent(config=cfg, session_registry=home.registry,
                      mcp_registry=home.ellen.agent._mcp_registry,
                      channel_manager=home.ellen.agent._channel_manager,
                      agent_registry=home.ellen.agent._agent_registry),
                ep, bot, build_scoped_session_key("telegram", "fido", OPERATOR))
    home.bus.register("fido", fido.handle)
    home.loops.append(asyncio.create_task(home.bus.run_agent_loop("fido")))
    agent_mod.active_runtime.agents["fido"] = fido.agent
    return fido


# --- at a start ------------------------------------------------------------------------------

async def test_an_agent_is_asked_when_its_endpoint_first_becomes_ready(
        home, apps, monkeypatch):
    ellen, alex = home.ellen, home.alex
    fido = await add_fido(home, monkeypatch)
    alex.ep.bot_token = ALEX_TOKEN              # the token the lifecycle knows
    looks = starting_endpoints(home, monkeypatch)
    for side in (ellen, alex, fido):
        down(side.ep)
    home.lifecycle.store.bots[FIDO_BOT]["phase"] = ovl.RECOVERING
    apps.failing.add(ALEX_TOKEN)

    # Casa's bot is up when the boot reaches it: Ellen is asked then
    await ellen.ep._rebuild()
    await until(lambda: len(lines(ellen)) == 1)
    assert lines(alex) == [] and lines(fido) == []

    # Alex's bot fails to come up the first time and is retried
    with pytest.raises(RuntimeError, match="network down"):
        await alex.ep._rebuild()
    assert alex.ep.is_ready is False
    await settle()
    assert lines(alex) == []
    await alex.ep._rebuild()
    await until(lambda: len(lines(alex)) == 1)

    # Fido's bot is recovered by the own chats' reconcile: up before it is
    # published as bound, asked once it is
    await home.lifecycle.boot()
    await until(lambda: len(lines(fido)) == 1)
    assert ("fido", "no_bot", False) in looks and looks[-1] == ("fido", "open", True)

    # a later reconnect of the same endpoint asks nobody
    for side in (ellen, alex, fido):
        await side.ep._rebuild()
    await settle()
    assert [len(lines(s)) for s in (ellen, alex, fido)] == [1, 1, 1]
    # each line was the one asking to carry on, marked as a line of Casa's
    for side in (ellen, alex, fido):
        [line] = lines(side)
        assert line.content == CARRY_ON_LINE and line.content.startswith(CARRY_ON_OPENING)
        assert line.context["synthetic"] == role_tree.NOTE_MARK
    # nobody had a conversation to resume: no session was started for it
    assert [s.sdk.clients for s in (ellen, alex, fido)] == [[], [], []]


@pytest.mark.parametrize("phase", [ovl.BINDING, ovl.RECOVERING])
async def test_a_specialist_whose_bot_is_ready_before_it_is_bound_is_asked_at_the_binding(
        home, apps, monkeypatch, phase):
    alex = home.alex
    alex.ep.bot_token = ALEX_TOKEN
    looks = starting_endpoints(home, monkeypatch)
    down(alex.ep)
    home.lifecycle.store.bots[home.lifecycle.bot_id_for("finance")]["phase"] = phase
    assert own_voice.own_chat_state("finance") == "no_bot"

    await home.lifecycle.boot()
    await until(lambda: len(lines(alex)) == 1)
    # its endpoint came up while the chat did not count as open: not asked
    # then; asked once when the bot was published as bound
    assert looks == [("finance", "no_bot", False), ("finance", "open", True)]
    await settle()
    assert len(lines(alex)) == 1
    # published as bound once more later (its token recovered): not asked again
    home.lifecycle.store.bots[home.lifecycle.bot_id_for("finance")]["phase"] = ovl.RECOVERING
    await home.lifecycle.boot()
    assert own_voice.own_chat_state("finance") == "open"
    await settle()
    assert len(lines(alex)) == 1


async def test_a_specialist_whose_chat_is_not_open_is_not_asked_at_a_start(
        household, apps, monkeypatch):
    home = await household(chat="not_open")
    alex = home.alex
    down(alex.ep)
    await alex.ep._rebuild()
    assert alex.ep.is_ready
    await settle()
    assert lines(alex) == [] and alex.ep._carry_on_asked is False
    # nor at a later reconnect, even once he has opened the chat: that is
    # not a start, and his own message opens the conversation
    await home.lifecycle.mark_open(alex.ep.bot_id)
    assert own_voice.own_chat_state("finance") == "open"
    await alex.ep._rebuild()
    await settle()
    assert lines(alex) == []


# --- what the line does ----------------------------------------------------------------------

async def test_an_agent_whose_conversation_would_be_resumed_reads_the_line(home):
    alex = home.alex
    await his_turn(home, alex, "check my statements", says="On it.")
    await restarted(alex)
    before = everything(alex.bot)

    u = await asked(alex)
    client = alex.sdk.last
    assert client.options.resume == entry_of(home, ALEX_KEY)["sdk_session_id"] == SID
    assert alex.sdk.prompt().endswith(CARRY_ON_LINE)
    alex.sdk.feed(init(), echo(u), text("Nothing was left open."), result())
    await alex.finished()
    # nothing of it is posted
    assert everything(alex.bot) == before
    assert len(alex.sdk.clients) == 2


@pytest.mark.parametrize("why", ["quiet past its window", "its prompt changed",
                                 "a reset is retiring it"])
async def test_an_agent_that_would_start_afresh_is_not_woken(home, monkeypatch, why):
    alex = home.alex
    await his_turn(home, alex, "hello")
    await restarted(alex)
    stored = home.registry._data[ALEX_KEY]
    if why == "quiet past its window":
        stored["last_active"] = (datetime.now(timezone.utc)
                                 - timedelta(hours=13)).isoformat()
    elif why == "its prompt changed":
        stored["prompt_surface_digest"] = "a prompt it no longer has"
    else:
        monkeypatch.setattr(home.registry, "retirement_pending", lambda key: key == ALEX_KEY)
    home.registry._write(home.registry._data)
    kept = entry_of(home, ALEX_KEY)

    alex.agent.ask_to_carry_on()
    await alex.finished()
    assert len(alex.sdk.clients) == 1                 # no client for it
    assert entry_of(home, ALEX_KEY) == kept           # no session written
    assert ALEX_KEY not in alex.agent._pool._entries


async def test_his_message_first_makes_the_line_unnecessary(home):
    alex = home.alex
    await his_turn(home, alex, "hello")
    await restarted(alex)
    # his message, held over the restart, runs before the line
    await home.bus.send(his("are you there?", alex))
    u = await alex.sdk.wrote()
    alex.agent.ask_to_carry_on()
    await settle()
    alex.sdk.feed(init(), echo(u), text("Yes."), result())
    await alex.finished()
    await alex.finished()                              # the line ends without a turn
    assert len(lines(alex)) == 1
    assert [w["message"]["content"].endswith("are you there?")
            for c in alex.sdk.clients[1:] for w in c.written] == [True]


async def test_the_line_first_then_his_message_runs_normally(home):
    alex = home.alex
    await his_turn(home, alex, "hello", says="hi")
    await restarted(alex)
    u = await asked(alex)
    await home.bus.send(his("are you there?", alex))
    await settle()
    alex.sdk.feed(init(), echo(u), result())
    await alex.finished()
    v = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(v), text("Yes."), result())
    await alex.finished()
    assert alex.sdk.prompt().endswith("are you there?")
    assert len(alex.sdk.clients) == 2                  # both in the resumed session
    assert alex.sdk.last.options.resume == SID


async def test_a_turn_that_dies_with_its_process_does_not_count_as_resumed(home):
    """His turn resumes the conversation (its echo), starts a helper, and ends
    in an error result that closes the client: the session is still
    published, the helper died with the process, and the line runs."""
    alex = home.alex
    await his_turn(home, alex, "hello")
    await restarted(alex)
    await home.bus.send(his("check my statements", alex))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), tool_use("Agent"), started(W1))
    await alex.sdk.read()
    assert ALEX_KEY in agent_mod._resumed_mains
    alex.sdk.feed(result(is_error=True, subtype="error_during_execution", words="boom"))
    await alex.finished()
    assert ALEX_KEY not in agent_mod._resumed_mains
    assert entry_of(home, ALEX_KEY)["sdk_session_id"] == SID

    v = await alex.sdk.wrote()
    assert alex.sdk.prompt().endswith(CARRY_ON_LINE)
    assert alex.sdk.last.options.resume == SID
    alex.sdk.feed(init(), echo(v), result())
    await alex.finished()
    assert len(lines(alex)) == 1


@pytest.mark.parametrize("how", ["its decision", "its memory view", "its resume fails"])
async def test_a_line_never_starts_a_conversation(home, monkeypatch, how):
    alex = home.alex
    store = None
    if how == "its memory view":
        store = ledger_store(home.tmp_path, [fact("city", "Rome")])
        wire(monkeypatch, store)
        monkeypatch.setattr(alex.agent.config.memory, "token_budget", 1000)
    await his_turn(home, alex, "hello")
    await restarted(alex)
    if how == "its decision":
        home.registry._data[ALEX_KEY]["last_active"] = (
            datetime.now(timezone.utc) - timedelta(hours=13)).isoformat()
        home.registry._write(home.registry._data)
    if store is not None:
        with store.transaction() as conn:
            assert sessions.get(conn, ALEX_KEY).sdk_session_id == SID
        with store.transaction(write=True) as conn:
            conn.execute("UPDATE session_views SET block_hash = 'x'")
        with store.transaction() as conn:
            view_before = sessions.get(conn, ALEX_KEY)
    kept = entry_of(home, ALEX_KEY)
    clients = len(alex.sdk.clients)

    alex.agent.ask_to_carry_on()
    if how == "its resume fails":
        await until(lambda: len(alex.sdk.clients) == clients + 1)
        assert alex.sdk.last.options.resume == SID
        alex.sdk.last.end(ProcessError("No conversation found", exit_code=1))
        clients += 1
    await alex.finished()

    # no client for a fresh session, no session written, no view recorded
    # (a resume marks its session as used before it connects)
    assert len(alex.sdk.clients) == clients
    assert all(c.options.resume == SID for c in alex.sdk.clients[1:])
    now = entry_of(home, ALEX_KEY)
    if how == "its resume fails":
        now["last_active"] = kept["last_active"]
    assert now == kept
    if store is not None:
        with store.transaction() as conn:
            assert sessions.get(conn, ALEX_KEY) == view_before
    assert everything(alex.bot)[0] == []              # nothing sent of it


# --- when a main loses its work ---------------------------------------------------------------

async def _with_a_helper(home, side: Side) -> None:
    """A turn of his that starts a helper, which is still running after it."""
    await his_turn(home, side, "check my statements", tool_use("Agent"),
                   started(W1, description="Check the bank statements"))


def _replace(home, side: Side) -> Side:
    """What a reload does to *side*'s agent: a new one, built from the same
    configuration, takes its role on the bus and in the runtime."""
    old = side.agent
    new = Agent(config=old.config, session_registry=old._session_registry,
                mcp_registry=old._mcp_registry, channel_manager=old._channel_manager,
                agent_registry=old._agent_registry)
    replacement = Side(new, side.ep, side.bot, side.key)
    role = old.config.role
    home.bus.register(role, replacement.handle)
    agent_mod.active_runtime.agents[role] = new
    return replacement


async def test_a_reload_asks_only_the_agents_that_lost_work(home):
    ellen, alex = home.ellen, home.alex
    await his_turn(home, ellen, "hello")
    await _with_a_helper(home, alex)
    old_alex = alex.sdk.last
    new_ellen, new_alex = _replace(home, ellen), _replace(home, alex)

    reload_mod._schedule_agent_close(ellen.agent)
    reload_mod._schedule_agent_close(alex.agent)
    u = await new_alex.sdk.wrote()
    assert old_alex.disconnects == 1
    assert new_alex.sdk.last.options.resume == SID
    assert new_alex.sdk.prompt().endswith(CARRY_ON_LINE)
    new_alex.sdk.feed(init(), echo(u), result())
    await new_alex.finished()
    await settle()
    # one line, to the replacement of the agent that lost a helper
    assert [len(lines(s)) for s in (ellen, alex, new_ellen, new_alex)] == [0, 0, 0, 1]
    assert new_ellen.sdk.clients == []


async def test_a_role_removed_by_the_reload_is_asked_nothing(home):
    alex = home.alex
    await _with_a_helper(home, alex)
    del agent_mod.active_runtime.agents["finance"]
    await asyncio.wait_for(alex.agent.aclose(), WAIT)
    await settle()
    assert alex.sdk.last.disconnects == 1
    assert lines(alex) == [] and agent_mod._carry_on_owed == set()


async def test_a_fault_with_a_helper_alive_asks_too(home):
    alex = home.alex
    await _with_a_helper(home, alex)
    await home.bus.send(his("and the invoice?", alex))
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), text("API Error", error="model_not_found"), result())
    await alex.finished()
    v = await alex.sdk.wrote()
    assert alex.sdk.prompt().endswith(CARRY_ON_LINE)
    assert alex.sdk.last.options.resume == SID
    alex.sdk.feed(init(), echo(v), result())
    await alex.finished()
    assert len(lines(alex)) == 1


async def test_new_and_shutdown_ask_nobody(home, monkeypatch):
    alex, ellen = home.alex, home.ellen
    # /new while a helper runs
    await _with_a_helper(home, alex)
    await asyncio.wait_for(_new_from_him(alex), WAIT)
    assert alex.sdk.last.disconnects == 1
    # Casa stopping while a helper runs
    await his_turn(home, ellen, "hello", started(W2))
    monkeypatch.setattr(agent_mod, "_STOPPING_RUNTIMES", weakref.WeakSet())
    agent_mod.begin_process_stop()
    await asyncio.wait_for(ellen.agent.aclose(), WAIT)
    assert ellen.sdk.last.disconnects == 1
    await settle()
    assert lines(alex) == [] and lines(ellen) == []
    assert agent_mod._carry_on_owed == set()


# --- one line per loss -----------------------------------------------------------------------

async def test_a_line_the_bus_does_not_take_leaves_the_main_free_to_be_asked(home, monkeypatch):
    alex = home.alex
    await his_turn(home, alex, "hello")
    await restarted(alex)
    send = home.bus.send_checked
    refused: list = []

    async def once_refused(msg):
        if not refused:
            refused.append(msg)
            return "no_target"
        return await send(msg)
    monkeypatch.setattr(home.bus, "send_checked", once_refused)
    alex.agent.ask_to_carry_on()
    await until(lambda: refused)
    await settle()
    assert lines(alex) == [] and agent_mod._carry_on_owed == set()
    u = await asked(alex)
    alex.sdk.feed(init(), echo(u), result())
    await alex.finished()
    assert len(lines(alex)) == 1


async def test_a_line_already_on_its_way_is_not_sent_twice(home):
    alex = home.alex
    await his_turn(home, alex, "hello")
    await restarted(alex)
    identity = alex.identity
    # two losses before the first line reaches the agent
    alex.agent._main_lost(identity)
    alex.agent._main_lost(identity)
    u = await alex.sdk.wrote()
    alex.sdk.feed(init(), echo(u), result())
    await alex.finished()
    await settle()
    assert len(lines(alex)) == 1
    # once that line's turn is over, a later loss asks again
    alex.agent._main_lost(identity)
    await until(lambda: len(lines(alex)) == 2)


@pytest.mark.parametrize("when", ["after its init", "after it started a helper"])
async def test_a_carry_on_that_dies_after_its_init_does_not_ask_again(home, when):
    alex = home.alex
    await his_turn(home, alex, "hello")
    await restarted(alex)
    u = await asked(alex)
    if when == "after its init":
        alex.sdk.feed(init())
    else:
        alex.sdk.feed(init(), echo(u), tool_use("Agent"), started(W2))
    await alex.sdk.read()
    alex.sdk.last.end(ProcessError("Command failed", exit_code=-9))
    await alex.finished()
    await settle()
    # the attempt failed as a line's turn fails: nothing told, nothing asked
    assert len(lines(alex)) == 1 and len(alex.sdk.clients) == 2
    assert everything(alex.bot)[0] == []
    assert agent_mod._carry_on_owed == set()


async def test_a_loss_of_work_the_carry_on_turn_started_is_followed_by_a_line(home):
    """The order of a carry-on turn in a resumed session (trial log): the
    helper that was cut off is reported stopped, a turn of no steps, then the
    line's own turn, which resumes the helper. A minute later the process is
    lost again with that helper running: another line."""
    alex = home.alex
    await _with_a_helper(home, alex)
    await restarted(alex)
    u = await asked(alex)
    alex.sdk.feed(notified(W1, status="stopped"), init(), result(num_turns=0),
                  init(), echo(u), tool_use("SendMessage"),
                  started(W1, description="Check the bank statements"),
                  text("I resumed the earlier helper."), result())
    await alex.finished()
    assert alex.sdk.last.disconnects == 0 and len(lines(alex)) == 1

    alex.sdk.last.end(ProcessError("Command failed", exit_code=-9))
    v = await alex.sdk.wrote()
    assert alex.sdk.prompt().endswith(CARRY_ON_LINE)
    alex.sdk.feed(init(), echo(v), result())
    await alex.finished()
    assert len(lines(alex)) == 2


# --- the chat's notes ------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["it ends early", "its resume fails", "it runs"])
async def test_a_carry_on_note_leaves_the_chats_notes_for_the_next_turn(home, how):
    alex = home.alex
    await his_turn(home, alex, "hello")
    await restarted(alex)
    chat_notes.record(alex.ep.bot_id, OPERATOR, "You sent him a file: statement.pdf")
    if how == "it ends early":
        agent_mod._resumed_mains.add(ALEX_KEY)
        alex.agent.ask_to_carry_on()
        await alex.finished()
    else:
        u = await asked(alex)
        if how == "its resume fails":
            alex.sdk.last.end(ProcessError("No conversation found", exit_code=1))
        else:
            assert agent_mod.CHAT_NOTES_FRAME not in alex.sdk.prompt()
            alex.sdk.feed(init(), echo(u), result())
        await alex.finished()

    await his_turn(home, alex, "anything new?")
    assert "\n".join([agent_mod.CHAT_NOTES_FRAME,
                      "(Casa) You sent him a file: statement.pdf"]) in alex.sdk.prompt()
    assert chat_notes.drain(alex.ep.bot_id, OPERATOR) == []


# --- a reload cancelled after its swap -------------------------------------------------------

@pytest.mark.parametrize("path", ["agent scope", "policies cascade"])
async def test_a_reload_cancelled_after_the_swap_still_closes_the_old_agent(
        tmp_path, monkeypatch, path):
    """A specialist's reload swaps in the new agent, then releases what its
    chat held while it had no queue. Cancelled during that release, the
    agent it replaced is still closed and the role map refreshed."""
    from test_reload import _make_runtime

    (tmp_path / "agents" / "specialists" / "finance").mkdir(parents=True)
    new_cfg = SimpleNamespace(role="finance", character=SimpleNamespace(name="Alex", card=""),
                              triggers=[], channels=[], enabled=True)
    new_agent = MagicMock()
    closed = asyncio.Event()

    class _Old:
        async def aclose(self):
            closed.set()
    old_agent = _Old()

    async def _load(*_a, **_kw):
        return new_cfg, str(tmp_path / "roles")
    monkeypatch.setattr(reload_mod, "_load_agent_with_overlay_retry", _load)
    monkeypatch.setattr("policies.load_policies", lambda *a, **kw: MagicMock())
    monkeypatch.setattr(reload_mod, "_construct_agent", lambda *a, **kw: new_agent)
    monkeypatch.setattr(tools_mod, "_agent_role_map", {"finance": SimpleNamespace(role="finance")})
    releasing = asyncio.Event()

    async def _held_forever(role):
        releasing.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(reload_mod, "_conversation_queue_registered", _held_forever)

    runtime = _make_runtime()
    runtime.config_dir = str(tmp_path)
    runtime.agents_dir = str(tmp_path / "agents")
    runtime.agents["finance"] = old_agent
    runtime.specialist_registry.load = MagicMock()
    runtime.specialist_registry.all_configs = MagicMock(return_value={"finance": new_cfg})

    if path == "agent scope":
        reload_mod.register_handler("agent", reload_mod.reload_agent)
        task = asyncio.create_task(reload_mod.dispatch("agent", runtime=runtime, role="finance"))
    else:
        task = asyncio.create_task(reload_mod._reload_role_after_policies(runtime, "finance"))
    await asyncio.wait_for(releasing.wait(), WAIT)
    assert runtime.agents["finance"] is new_agent       # the swap has happened
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    await asyncio.wait_for(closed.wait(), WAIT)
    if path == "agent scope":
        assert tools_mod._agent_role_map["finance"] is new_cfg


def test_the_line_keeps_an_agent_to_what_the_interruption_cut_off():
    """#1827: asked to carry on after a start, an agent began again a build
    that had failed before the stop, and what it wrote about it was not seen.
    The line says what is the agent's to pick up, and how the person hears."""
    # what ended or failed before the interruption is asked about, not begun again
    assert ("Do not start again something that had already ended or failed before the "
            "interruption") in CARRY_ON_LINE
    assert "tell the person and ask" in CARRY_ON_LINE
    # nothing the agent answers to a line of Casa's is posted
    assert "The person does not see what you write here" in CARRY_ON_LINE
    assert "send_message" in CARRY_ON_LINE
    # and it still opens and ends as it did
    assert CARRY_ON_LINE.startswith(CARRY_ON_OPENING)
    assert CARRY_ON_LINE.endswith("If there is nothing, do nothing and say nothing.")
