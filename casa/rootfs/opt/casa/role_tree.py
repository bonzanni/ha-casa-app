"""A role's main conversation and the workers it starts.

The conversation an agent holds with one person in their private Telegram
chat is the role's *main*. A main may start workers, sub-agents of its own
role that run in the background of the same session, and may write to the
mains of other roles. This module holds what only Casa can know about that:

- who a main is (:class:`MainIdentity`) and the name its session goes by
  (:func:`main_name`), which is how another main addresses it;
- who may reach whom (:func:`reach`): the agents' ``delegates`` lists, read in
  both directions, among the roles that have a chat (:func:`has_chat`);
- what a main and its helpers are told: the main's rules and its list of
  colleagues (:func:`main_prompt`, :func:`colleagues`,
  :func:`colleagues_block`), and a helper's
  prompt (:func:`worker_prompt`, with the tools of Casa's it can call:
  :func:`worker_callable_tools`);
- the one check on a message's recipient (:func:`recipient_refusal`) and the
  one rule for a worker's tool call (:func:`worker_call_refusal`);
- the facts Casa reads off the session's message stream (:class:`TreeState`):
  whether a turn is running and which workers are alive;
- the record a worker's call is judged by: every hook of a main runs a
  worker's call under the worker's own record (:func:`as_caller`,
  :func:`wrap_hooks`);
- the line Casa itself writes into a main (:func:`note_message`), among them
  the one that asks it to carry on after a start (:data:`CARRY_ON_LINE`) and
  the one a schedule for it writes when it fires (:data:`SCHEDULE_LINE`), and
  the line it keeps for the agent about what a worker showed the person
  (:func:`record_shown`);
- the day's count of messages between mains, in the log
  (:func:`count_peer_message`).

Nothing here reads a message's text, and nothing here limits how many workers
a main starts or how many messages mains exchange.
"""
from __future__ import annotations

import dataclasses
import functools
import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date
from enum import Flag, auto
from typing import TYPE_CHECKING, Any

from claude_agent_sdk import (
    TERMINAL_TASK_STATUSES,
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    UserMessage,
)

import scratchpad
from bus import BusMessage, MessageType
from error_kinds import ErrorKind, api_error_kind, result_api_error_kind
from log_cid import new_cid

if TYPE_CHECKING:
    from config import AgentConfig

logger = logging.getLogger(__name__)

#: The id the SDK gives a sub-agent: what a main addresses a worker by.
WORKER_ID = re.compile(r"^a[0-9a-f]{16}$")

#: The tools of Casa's own a worker may call: the memory reads, and the pad
#: tool, which in a main's client works on the caller's own pad
#: (``scratchpad.PadCallers``). Everything else of Casa's talks to the person
#: or changes Casa's state beyond the worker's own notes, and is the main's.
WORKER_CASA_TOOLS = frozenset({
    "mcp__casa-framework__search_memory",
    "mcp__casa-framework__browse_memory_day",
    "mcp__casa-framework__open_memory",
    scratchpad.GRANT,
})

#: The built-in tools a main has and no other session does: start a worker,
#: write to a worker or to another main, stop a worker.
MAIN_BUILTINS = ("Agent", "SendMessage", "TaskStop")

#: The ``synthetic`` mark of a line Casa itself writes into a main.
NOTE_MARK = "tree_note"

#: The line Casa writes into a main after the person's Stop ended a turn of
#: his and, with it, helpers of the main; ``{ended}`` is their descriptions.
STOP_NOTE = ("The person pressed Stop. That also ended: {ended}. "
             "Start again only what is still wanted.")

#: The line Casa writes into a main after Casa started, or after the main's
#: process was closed or lost while it had work in flight. Only a conversation
#: that is resumed reads it; an agent with nothing pending does nothing. It is
#: sent after every start, also to an agent that lost nothing, so it keeps the
#: agent to what the interruption cut off; and it says that its answer is not
#: posted, as nothing answered to a line of Casa's is. ``send_message`` is
#: named with "if you have it": a role's own tool list can leave it out.
CARRY_ON_LINE = ("This conversation was interrupted and has been resumed. If a helper of "
                 "yours was running or you owe someone an answer, see what did not finish "
                 "and carry on with it, if it is still wanted. Do not start again something "
                 "that had already ended or failed before the interruption: if it has "
                 "become possible since, tell the person and ask. The person does not see "
                 "what you write here: tell them what they need to know with send_message, "
                 "if you have it. Do not repeat a request you made with delegate_to_agent: "
                 "Casa reports those itself. If there is nothing, do nothing and say "
                 "nothing.")

#: The line Casa writes into a main when a schedule the person set up for it
#: fires (a trigger entry with ``to``): ``{name}`` is the trigger's name,
#: ``{prompt}`` its request. Sent marked with the schedule and the resident
#: whose entry it is.
SCHEDULE_LINE = (
    "A schedule the person set up fired just now ({name}). It asks: {prompt}\n"
    "Nobody is waiting for an answer, and the person does not see what you write here. "
    "If they need to know something, call send_message with it; if not, say nothing."
)

#: The note of Casa's on a main's turn that runs on the per-turn path because
#: its pooled session could not take it: that session has no helper tools,
#: while the main's prompt, kept the same, says to hand long work to one.
NO_HELPERS_NOTE = ("For this one turn you cannot start a helper or message one. Do yourself "
                   "what takes a step or two. For anything longer, do not say you are on it: "
                   "tell the person it has to wait, and to ask you again in a moment.")

#: How long a sender waits for a main that had to be woken, in seconds.
WAKE_WAIT_S = 60.0

#: What a main is told about its work, after its own prompt: ``{name}`` is the
#: agent's display name, ``{role}`` its role. An agent that holds
#: ``delegate_to_agent`` is also told when to use it (:data:`DELEGATE_RULE`).
MAIN_RULES = """\
You are the one {name} the person talks to. Other pieces of your work run as your helpers.
- For work that is yours and that a helper could do with its tools: what takes a step or two, \
do yourself. Anything longer, hand to a helper: start {role}-worker in the background, tell the \
person in a line that you are on it when they are waiting for an answer, and end your turn. You \
are told when it finishes; the person is not: giving them the result is up to you.
- A helper does not see this chat. Say what is wanted, what done looks like, what you already \
know, the person's own words where the wording matters, and what to give back.
- When a helper asks for something, or its result falls short, do not start another: message \
that helper by its id, also after it has finished. It still has its history. You can stop one \
too.
- A request from one of your own helpers is yours: act on it.
- To ask a colleague, send a message to its name from the list below. Say everything they \
need: they do not see this chat. If you are passing on a file you have not opened yourself, \
say so. You are not waiting for them: end your turn, and their answer arrives as a message.
- When you answer a colleague, say what you are answering ("the Q3 filing you asked for on \
Monday: done, 14 invoices").
- No courtesy replies: do not answer a message that needs no answer.
- If you are told a message was not delivered because it repeated your previous one, do not \
send it again as it was: if it still matters, put it, in other words, into your next message \
to that colleague; if the person is waiting on it, tell them.
- When a turn of yours is only about one of your helpers (it wrote to you, or it finished) \
or about a colleague's message, the person does not see what you write. To tell them \
something then, call send_message with it and do not write it out again. If there is nothing \
they need to know, do not call it."""

#: The last of a main's rules, for an agent that holds ``delegate_to_agent``,
#: by whether a ``<delegates>`` list stands above the rules.
DELEGATE_RULE = {
    True: ("- Use delegate_to_agent only for a role in the <delegates> list above, "
           "or when an instruction from Casa in this turn names it. A colleague in "
           "the list below is asked by message."),
    False: ("- Use delegate_to_agent only when an instruction from Casa in this turn "
            "names it. A colleague in the list below is asked by message."),
}

#: What a main's helper is told, after the role's own prompt: ``{name}`` is the
#: agent's display name. A helper that can call any of Casa's memory reads, or
#: has a pad, is also told so (:data:`WORKER_TOOLS_LINE`).
WORKER_RULES = """\
You are doing one piece of {name}'s work in the background. You have the task you were \
given and nothing of the conversation.
- The text above is {name}'s own prompt. Its scope and rules still bind you, but you do not \
talk to the person. Where it or the task needs the person's answer, another agent, or a tool you \
do not have, say exactly what you need as your result and end: {name} sees to it and continues \
you, and you still have your history.
- Do the task with your tools. Report the answer first, then what you checked, then what you \
could not do. Say what you showed the person, if a tool of yours showed them anything."""

#: The helper's last rule, about the tools of Casa's it can call
#: (:func:`worker_callable_tools`): ``{tools}`` is :data:`WORKER_READS`
#: naming its memory reads, :data:`WORKER_PAD` when the session has a pad, or
#: the two joined by "and".
WORKER_TOOLS_LINE = "- Of Casa's own tools, {tools}."
WORKER_READS = "you can read memory ({reads})"
WORKER_PAD = ("you have a scratchpad of your own, kept for a day after you last use it: on "
              "long work keep your list and progress there; its run is also your "
              "calculator")

_CASA_SERVERS = "mcp__casa-"
_WORKER_REFUSAL = ("This tool of Casa's is available only to the main conversation. Say what "
                   "you need in your result and end.")
_NOBODY = ("You have no colleagues to write to. You can write to your own helpers by "
           "their id.")
_NO_RECORD = "This call could not be checked, so it was not made. Try it again."

#: The longest line Casa keeps about one thing a worker showed the person.
SHOWN_MAX = 120

#: The longest a helper's description is shown, in characters.
HELPER_LABEL_MAX = 120

#: The longest line that tells the person which helpers a reset stopped, in
#: characters: well within one Telegram message.
STOPPED_LINE_MAX = 3500

# A session name ends in the person's id, written the one way ``main_name``
# writes it; the role is everything before that last hyphen.
_MAIN_NAME = re.compile(r"(.+)-([1-9][0-9]*)")

# What a turn's input came from, when it is not the person's own message: a
# message from another session, or a background task's completion.
_PRIVATE_ORIGINS = ("peer", "task-notification")


@dataclass(frozen=True)
class MainIdentity:
    """Who a main is, fixed for the life of its session: the role, the person
    it talks to and their private chat, the bot it speaks through, the
    clearance it reads memory at, the key of its session and its name."""
    role: str
    role_id: str
    person: int
    chat_id: int
    bot_id: int
    clearance: str
    channel_key: str
    name: str


def main_name(role: str, person: int) -> str:
    """The session name of *role*'s main with *person*."""
    return f"{role}-{person}"


def parse_main_name(name: str) -> tuple[str, int] | None:
    """The ``(role, person)`` a main's session name was made from, else
    ``None``. Only a name :func:`main_name` would write is read."""
    found = _MAIN_NAME.fullmatch(name)
    if found is None:
        return None
    return found.group(1), int(found.group(2))


def has_chat(cfg: "AgentConfig") -> bool:
    """Whether the agent can be a main: a specialist that declares its own
    chat, or a resident on Telegram."""
    if cfg.own_chat is not None:
        return True
    return cfg.kind == "resident" and "telegram" in cfg.channels


def reach(role: str, role_map: "Mapping[str, AgentConfig]") -> dict[str, str]:
    """Every role *role* may write to, with the one-line purpose of the entry
    that joins them. A ``delegates`` entry works in both directions: *role*
    reaches the roles on its own list and the roles that list it, as long as
    the other one has a chat. Where each lists the other, *role* reads its
    own entry. *role* itself is never in the answer."""
    out: dict[str, str] = {}
    own = role_map.get(role)
    for entry in (own.delegates if own is not None else ()):
        other = role_map.get(entry.agent)
        if entry.agent != role and other is not None and has_chat(other):
            out.setdefault(entry.agent, _one_line(entry.purpose))
    for other_role, other in role_map.items():
        if other_role == role or other_role in out or not has_chat(other):
            continue
        for entry in other.delegates:
            if entry.agent == role:
                out[other_role] = _one_line(entry.purpose)
                break
    return out


def _one_line(text: str) -> str:
    return " ".join(text.split())


def display_name(cfg: "AgentConfig") -> str:
    """The name the agent goes by: its character's, else its role."""
    return (cfg.character.name or "").strip() or cfg.role


def colleagues(role: str,
               role_map: "Mapping[str, AgentConfig]") -> tuple[tuple[str, str, str], ...]:
    """What *role*'s list of colleagues says, sorted by role: for each role
    :func:`reach` allows, ``(role, display name, what it is for)``. A
    colleague on *role*'s own list is described by what it is asked for; one
    that only lists *role*, by what it may ask about. Everything the
    ``<colleagues>`` block shows but the person's id."""
    reached = reach(role, role_map)
    own = role_map.get(role)
    listed = {entry.agent for entry in (own.delegates if own is not None else ())}
    return tuple(
        (other, display_name(role_map[other]),
         reached[other] if other in listed else f"may ask you about {reached[other]}")
        for other in sorted(reached))


def colleagues_block(identity: MainIdentity,
                     role_map: "Mapping[str, AgentConfig]") -> str:
    """The ``<colleagues>`` block of *identity*'s main: one line for each of
    its :func:`colleagues`, by the session name it is written to and its
    display name. Empty when there is nobody."""
    lines = [f"- {main_name(other, identity.person)} ({name}): {what}"
             for other, name, what in colleagues(identity.role, role_map)]
    if not lines:
        return ""
    return "\n".join(["<colleagues>", *lines, "</colleagues>"])


def main_prompt(identity: MainIdentity, name: str,
                role_map: "Mapping[str, AgentConfig]", *,
                delegates: bool | None) -> str:
    """What *identity*'s main is told after its own prompt: :data:`MAIN_RULES`
    for the agent named *name*, then its :func:`colleagues_block`. *delegates*
    says whether a ``<delegates>`` list stands above the rules, ``None`` for
    an agent that does not hold ``delegate_to_agent``: only one that holds it
    is told when to use it (:data:`DELEGATE_RULE`)."""
    rules = MAIN_RULES.format(name=name, role=identity.role)
    if delegates is not None:
        rules = f"{rules}\n{DELEGATE_RULE[delegates]}"
    block = colleagues_block(identity, role_map)
    return f"{rules}\n\n{block}" if block else rules


def worker_prompt(cfg: "AgentConfig", base_prompt: str,
                  casa_tools: tuple[str, ...] = ()) -> str:
    """The whole prompt of a main's helper: *base_prompt*, the role's own
    prompt as a run for another agent's task gets it (no memory view, nothing
    of a chat), then :data:`WORKER_RULES`, then, when *casa_tools* (the tools
    of Casa's the helper can call, :func:`worker_callable_tools`) is not empty,
    :data:`WORKER_TOOLS_LINE`: the memory reads among them by name, and the
    pad when the pad tool is among them."""
    rules = WORKER_RULES.format(name=display_name(cfg))
    reads = ", ".join(name.rsplit("__", 1)[-1] for name in casa_tools
                      if name != scratchpad.GRANT)
    told = [*([WORKER_READS.format(reads=reads)] if reads else []),
            *([WORKER_PAD] if scratchpad.GRANT in casa_tools else [])]
    if told:
        rules = f"{rules}\n{WORKER_TOOLS_LINE.format(tools=' and '.join(told))}"
    return f"{base_prompt.rstrip()}\n\n{rules}"


def recipient_refusal(identity: MainIdentity, tool_input: dict, *,
                      agent_id: str | None,
                      role_map: "Mapping[str, AgentConfig]") -> str | None:
    """``None`` when the message in *tool_input* may go to its recipient, else
    the reason the sender is given.

    Allowed: ``"main"`` from a worker (*agent_id* is the calling worker's id,
    ``None`` for the main itself); an id of a worker's shape, which resolves
    only inside the sender's own session; and the name of the main, with the
    same person, of a role :func:`reach` allows. The check is by role, so it
    is the same for a worker's call. Anything else is refused, an address
    that is not a name included. The reason names where the sender may
    write: for the main its colleagues and its own workers, for a worker
    ``main`` and then the colleagues."""
    to = tool_input.get("to")
    colleagues = reach(identity.role, role_map)
    if isinstance(to, str):
        if to == "main" and agent_id:
            return None
        if WORKER_ID.fullmatch(to):
            return None
        named = parse_main_name(to)
        if named is not None and named[1] == identity.person and named[0] in colleagues:
            return None
    names = sorted(main_name(role, identity.person) for role in colleagues)
    if agent_id:
        if not names:
            return "You can write to: main."
        return ("You can write to: " + ", ".join(["main", *names])
                + ". Use the colleague's name.")
    if not names:
        return _NOBODY
    return ("You can write to: " + ", ".join(names)
            + ", and to your own helpers by their id. Use the colleague's name.")


def worker_call_refusal(tool_name: str) -> str | None:
    """``None`` when a worker may call *tool_name*, else the reason it is
    given. A worker keeps every tool that is not Casa's own (its plugins, its
    skills, the built-ins), Casa's memory reads and the pad tool
    (:data:`WORKER_CASA_TOOLS`); every other tool of an in-process server of
    Casa's is the main's."""
    if tool_name.startswith(_CASA_SERVERS) and tool_name not in WORKER_CASA_TOOLS:
        return _WORKER_REFUSAL
    return None


def worker_casa_tools(names: Iterable[str]) -> tuple[list[str], list[str]]:
    """*names* split into what a worker is offered and what it is not: the
    second list holds each name :func:`worker_call_refusal` refuses, in the
    order given, the first every other. The refusal stays the rule; this only
    keeps a worker from being shown a tool it could not call."""
    kept: list[str] = []
    hidden: list[str] = []
    for name in names:
        (kept if worker_call_refusal(name) is None else hidden).append(name)
    return kept, hidden


def worker_callable_tools(offered: Iterable[str],
                          denied: Iterable[str]) -> tuple[str, ...]:
    """The tools of Casa's own a main's helper can call, in *offered*'s
    order: what :func:`worker_casa_tools` keeps of *offered*, less what the
    session denies (*denied*: by name, by its whole server, or by
    ``<server>__*``)."""
    denied = frozenset(denied)
    kept, _hidden = worker_casa_tools(offered)
    return tuple(
        name for name in kept
        if name.startswith(_CASA_SERVERS)
        and not {name, (server := name.rsplit("__", 1)[0]), f"{server}__*"} & denied)

@dataclass
class Worker:
    """A worker that is alive: its id, what the main said it is for, and when
    it started (seconds since the epoch)."""
    task_id: str
    description: str
    started_at: float


class Seen(Flag):
    """What :meth:`TreeState.observe` reports about one frame."""
    NOTHING = 0
    #: A turn began (an ``init`` frame).
    TURN_BEGAN = auto()
    #: A colleague's message or a worker's completion arrived.
    PRIVATE = auto()


@dataclass(frozen=True)
class PrivateFailure:
    """How a turn with a colleague's message or a worker's completion in it
    failed: the kind of error, and the roles the messages say they came from,
    each once, in order of arrival (asserted by the sender: for display)."""
    kind: str
    senders: tuple[str, ...]


class TreeState:
    """The facts Casa reads off a main's message stream.

    ``turn`` is ``"casa"`` while a turn Casa started is running, ``"sdk"``
    while one the SDK started is (a colleague's message, a worker's
    completion), and ``None`` between turns. ``private`` says that something
    of a colleague's or a worker's has arrived since the last result.
    ``failure`` says how the turn the last result ended failed, ``None`` when
    it did not fail or was not private.
    ``workers`` are the workers alive now; ``known`` is every id that was
    ever a worker of this client. ``on_casa_turn``, when given, is called
    each time a turn becomes one Casa started."""

    def __init__(self, *, clock: Callable[[], float] = time.time,
                 on_casa_turn: Callable[[], None] | None = None) -> None:
        self.turn: str | None = None
        self.private = False
        self.failure: PrivateFailure | None = None
        self._senders: dict[str, None] = {}
        self._fault: ErrorKind | None = None
        self.workers: dict[str, Worker] = {}
        self.known: set[str] = set()
        self._clock = clock
        self._on_casa_turn = on_casa_turn

    @property
    def in_flight(self) -> bool:
        """A turn is running or a worker is alive."""
        return self.turn is not None or bool(self.workers)

    @property
    def quiet(self) -> bool:
        """No turn is running."""
        return self.turn is None

    def begin_casa_turn(self) -> None:
        """The running turn is one Casa started: called where the stream
        echoes the message Casa wrote."""
        self.turn = "casa"
        if self._on_casa_turn is not None:
            self._on_casa_turn()

    def observe(self, frame: Any) -> Seen:
        """Take one frame of the stream in and report what it was.

        A turn runs from an ``init`` frame to the next result. A worker is
        alive from its start to its terminal update or its notification,
        whichever comes first. The terminal update usually comes first, so a
        notification is recognised as a worker's by ``known``, not by
        ``workers``. A completion can also arrive between turns, before the
        ``init`` of the turn that takes it up, so ``private`` falls at a
        result and never at an ``init``."""
        if (isinstance(frame, AssistantMessage)
                and getattr(frame, "parent_tool_use_id", None) is None):
            # The last one counts: the CLI may recover from a fault in a turn.
            self._fault = api_error_kind(frame)
        if isinstance(frame, ResultMessage):
            self._observe_origin(getattr(frame, "origin", None))
            fault = self._fault or result_api_error_kind(frame)
            kind = fault.value if fault else None
            subtype = str(getattr(frame, "subtype", None) or "")
            if not kind and subtype.startswith("error"):
                kind = subtype
            if not kind and getattr(frame, "is_error", False):
                kind = ErrorKind.SDK_ERROR.value
            self.failure = (PrivateFailure(kind, tuple(self._senders))
                            if self.private and kind else None)
            self._senders.clear()
            self._fault = None
            self.turn = None
            self.private = False
            return Seen.NOTHING
        if isinstance(frame, TaskStartedMessage):
            # The SDK announces an ordinary background shell command with the
            # same frames; only a sub-agent is a worker.
            if frame.task_type == "local_agent":
                self.workers[frame.task_id] = Worker(
                    task_id=frame.task_id, description=frame.description,
                    started_at=self._clock())
                self.known.add(frame.task_id)
            return Seen.NOTHING
        if isinstance(frame, TaskNotificationMessage):
            self.workers.pop(frame.task_id, None)
            return self._private() if frame.task_id in self.known else Seen.NOTHING
        if isinstance(frame, TaskUpdatedMessage):
            if frame.status in TERMINAL_TASK_STATUSES:
                self.workers.pop(frame.task_id, None)
            return Seen.NOTHING
        if isinstance(frame, SystemMessage):
            if frame.subtype != "init":
                return Seen.NOTHING
            if self.turn is None:
                self.turn = "sdk"
            return Seen.TURN_BEGAN
        if isinstance(frame, UserMessage) and frame.parent_tool_use_id is None:
            return self._observe_origin(frame.origin)
        return Seen.NOTHING

    def _observe_origin(self, origin: dict | None) -> Seen:
        """Note a colleague's message or a worker's completion by its origin,
        and the role a colleague's message says it came from."""
        if not origin or origin.get("kind") not in _PRIVATE_ORIGINS:
            return Seen.NOTHING
        name = origin.get("name")
        if origin["kind"] == "peer" and isinstance(name, str):
            try:
                sender = parse_main_name(name)
            except ValueError:  # an asserted numeric suffix too long for int()
                sender = None
            if sender is not None:
                self._senders[sender[0]] = None
        return self._private()

    def _private(self) -> Seen:
        self.private = True
        return Seen.PRIVATE


@dataclass
class TreeBinding:
    """What the task that reads a main's stream is bound to: who the main is,
    the facts of its stream, and the per-turn record a call made by one of
    its workers runs under (``worker_origin(agent_id)``)."""
    identity: MainIdentity
    state: TreeState
    worker_origin: Callable[[str], dict]


#: The binding of the main whose stream the current task reads; ``None`` in
#: every other task.
tree_var: ContextVar[TreeBinding | None] = ContextVar("tree_var", default=None)


def as_caller(hook: Callable) -> Callable:
    """*hook*, running a worker's call under the worker's own record.

    A hook, and the code it calls several layers down, reads the record of
    the call it judges from ``agent.origin_var``; in a main that is whatever
    turn happens to be running. When the task reads a main's stream
    (``tree_var`` is bound) and the call carries ``agent_id``, the record is
    the worker's (``TreeBinding.worker_origin``) for the duration of the call,
    and is put back after it. The SDK runs each hook callback in a task of
    its own, so the setting is local to that call. Any other call runs the
    hook unchanged. A worker whose record cannot be built has its call
    denied, never judged as the main's."""
    @functools.wraps(hook)
    async def _as_caller(input_data: Any, tool_use_id: Any, context: Any) -> Any:
        binding = tree_var.get()
        agent_id = input_data.get("agent_id") if isinstance(input_data, dict) else None
        if binding is None or not agent_id:
            return await hook(input_data, tool_use_id, context)
        import agent as agent_mod
        try:
            record = binding.worker_origin(str(agent_id))
        except Exception:  # noqa: BLE001 — never judged as the main's call
            logger.exception("a helper's record could not be built; its call is refused")
            if input_data.get("hook_event_name") == "PreToolUse":
                from hooks import _deny
                return _deny(_NO_RECORD)
            return {}
        token = agent_mod.origin_var.set(record)
        try:
            return await hook(input_data, tool_use_id, context)
        finally:
            agent_mod.origin_var.reset(token)

    _as_caller._casa_as_caller = True  # type: ignore[attr-defined]
    return _as_caller


def is_as_caller(hook: Any) -> bool:
    """Whether *hook* is wrapped by :func:`as_caller`."""
    return getattr(hook, "_casa_as_caller", False) is True


def wrap_hooks(hooks: dict) -> dict:
    """A copy of *hooks* (``{event: [HookMatcher, ...]}``) with every callback
    of every matcher wrapped by :func:`as_caller`, once. The two builders of a
    main pass their finished hooks through it as their last step."""
    return {
        event: [dataclasses.replace(
            matcher, hooks=[h if is_as_caller(h) else as_caller(h) for h in matcher.hooks])
            for matcher in matchers]
        for event, matchers in hooks.items()
    }


def all_as_caller(hooks: dict | None) -> bool:
    """Whether every callback in *hooks* is wrapped by :func:`as_caller`."""
    return all(is_as_caller(h) for matchers in (hooks or {}).values()
               for matcher in matchers for h in matcher.hooks)


def shown_line(what: str, label: str = "") -> str:
    """The line the agent reads about one thing a worker of its main showed
    the person: *what* it was (``"a link"``), and its caption or label in
    quotes, on one line, within :data:`SHOWN_MAX` characters."""
    import chat_notes
    label = " ".join(str(label or "").split())
    if not label:
        return chat_notes.bounded_line(f"Your helper showed him {what}.", label="",
                                       limit=SHOWN_MAX)
    return chat_notes.bounded_line(f"Your helper showed him {what}: “{{label}}”.",
                                   label=label, limit=SHOWN_MAX)


def helper_label(description: Any) -> str:
    """A helper's description as Casa shows it: on one line, without a
    closing full stop (the line it goes into supplies its own), within
    :data:`HELPER_LABEL_MAX` characters."""
    import chat_notes
    text = " ".join(str(description or "").split()).rstrip(".").rstrip()
    return chat_notes.bounded_line("{label}", label=text, limit=HELPER_LABEL_MAX)


def stopped_line(descriptions: "list[str]") -> str:
    """The line that tells the person which helpers a reset stopped, within
    :data:`STOPPED_LINE_MAX` characters."""
    import chat_notes
    return chat_notes.bounded_line(
        "I've stopped: {label}.", label="; ".join(helper_label(d) for d in descriptions),
        limit=STOPPED_LINE_MAX)


def record_shown(bot_id: int, chat_id: int, what: str, label: str = "") -> None:
    """Keep :func:`shown_line` for the agent of the chat *chat_id* on the bot
    *bot_id*, which reads it on its next turn there."""
    import chat_notes
    chat_notes.record(bot_id, chat_id, shown_line(what, label))


# The day the count of messages between mains is for, and the count so far.
_peer_day: date | None = None
_peer_total = 0


def count_peer_message(sender: str, recipient: str, *,
                       today: Callable[[], date] = date.today) -> int:
    """Count one message from the main of *sender* to the main of *recipient*
    that Casa lets through, whether or not the CLI then delivers it, and
    return how many messages between mains the day has seen.
    Each is logged with the day's total. The count is kept in memory and starts
    again when the day changes; it limits nothing."""
    global _peer_day, _peer_total
    day = today()
    if day != _peer_day:
        _peer_day, _peer_total = day, 0
    _peer_total += 1
    logger.info("peer_messages day=%s total=%d from=%s to=%s",
                day.isoformat(), _peer_total, sender, recipient)
    return _peer_total


def note_message(identity: MainIdentity, line: str, **marks: Any) -> BusMessage:
    """A line Casa itself writes into *identity*'s main: a turn in the main's
    own conversation, on its bot and at its clearance, that is nobody's
    message. It carries *marks* and none of the marks of a message the person
    wrote; a mark cannot replace what makes it a note."""
    return BusMessage(
        type=MessageType.CHANNEL_IN,
        source="casa",
        target=identity.role,
        content=line,
        channel="telegram",
        context={
            **marks,
            "chat_id": str(identity.chat_id),
            "cid": new_cid(),
            "_origin_route": "telegram",
            "_origin_clearance": identity.clearance,
            "_tg_bot": identity.bot_id,
            "synthetic": NOTE_MARK,
        },
    )
