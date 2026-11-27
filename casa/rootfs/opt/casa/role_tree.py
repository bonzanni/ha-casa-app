"""A role's main conversation and the workers it starts.

The conversation an agent holds with one person in their private Telegram
chat is the role's *main*. A main may start workers, sub-agents of its own
role that run in the background of the same session, and may write to the
mains of other roles. This module holds what only Casa can know about that:

- who a main is (:class:`MainIdentity`) and the name its session goes by
  (:func:`main_name`), which is how another main addresses it;
- who may reach whom (:func:`reach`): the agents' ``delegates`` lists, read in
  both directions, among the roles that have a chat (:func:`has_chat`);
- the one check on a message's recipient (:func:`recipient_refusal`) and the
  one rule for a worker's tool call (:func:`worker_call_refusal`);
- the facts Casa reads off the session's message stream (:class:`TreeState`):
  whether a turn is running and which workers are alive;
- the line Casa itself writes into a main (:func:`note_message`).

Nothing here reads a message's text, and nothing here limits how many workers
a main starts or how many messages mains exchange.
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Flag, auto
from typing import TYPE_CHECKING, Any

from claude_agent_sdk import (
    TERMINAL_TASK_STATUSES,
    ResultMessage,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    UserMessage,
)

from bus import BusMessage, MessageType
from log_cid import new_cid

if TYPE_CHECKING:
    from config import AgentConfig

#: The id the SDK gives a sub-agent: what a main addresses a worker by.
WORKER_ID = re.compile(r"^a[0-9a-f]{16}$")

#: The tools of Casa's own a worker may call: the memory reads. Everything else
#: of Casa's talks to the person or changes Casa's state, and is the main's.
WORKER_CASA_TOOLS = frozenset({
    "mcp__casa-framework__search_memory",
    "mcp__casa-framework__browse_memory_day",
    "mcp__casa-framework__open_memory",
})

#: The built-in tools a main has and no other session does: start a worker,
#: write to a worker or to another main, stop a worker.
MAIN_BUILTINS = ("Agent", "SendMessage", "TaskStop")

#: The ``synthetic`` mark of a line Casa itself writes into a main.
NOTE_MARK = "tree_note"

#: How long a sender waits for a main that had to be woken, in seconds.
WAKE_WAIT_S = 60.0

_CASA_SERVERS = "mcp__casa-"
_WORKER_REFUSAL = ("Only the main conversation talks to the person or changes Casa's own "
                   "state. Say what you need in your result and end.")
_NOBODY = "There is nobody you can write to from here."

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
    that is not a name included."""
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
    if not colleagues:
        return _NOBODY
    names = sorted(main_name(role, identity.person) for role in colleagues)
    return ("You can write to: " + ", ".join(names)
            + ", and to your own helpers by their id. Use the colleague's name.")


def worker_call_refusal(tool_name: str) -> str | None:
    """``None`` when a worker may call *tool_name*, else the reason it is
    given. A worker keeps every tool that is not Casa's own (its plugins, its
    skills, the built-ins) and Casa's memory reads; every other tool of an
    in-process server of Casa's is the main's."""
    if tool_name.startswith(_CASA_SERVERS) and tool_name not in WORKER_CASA_TOOLS:
        return _WORKER_REFUSAL
    return None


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


class TreeState:
    """The facts Casa reads off a main's message stream.

    ``turn`` is ``"casa"`` while a turn Casa started is running, ``"sdk"``
    while one the SDK started is (a colleague's message, a worker's
    completion), and ``None`` between turns. ``private`` says that something
    of a colleague's or a worker's has arrived since the last result.
    ``workers`` are the workers alive now; ``known`` is every id that was
    ever a worker of this client."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self.turn: str | None = None
        self.private = False
        self.workers: dict[str, Worker] = {}
        self.known: set[str] = set()
        self._clock = clock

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

    def observe(self, frame: Any) -> Seen:
        """Take one frame of the stream in and report what it was.

        A turn runs from an ``init`` frame to the next result. A worker is
        alive from its start to its terminal update or its notification,
        whichever comes first. The terminal update usually comes first, so a
        notification is recognised as a worker's by ``known``, not by
        ``workers``. A completion can also arrive between turns, before the
        ``init`` of the turn that takes it up, so ``private`` falls at a
        result and never at an ``init``."""
        if isinstance(frame, ResultMessage):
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
        if isinstance(frame, UserMessage):
            # A root frame only: a worker's own frames carry a parent id.
            origin = frame.origin or {}
            if frame.parent_tool_use_id is None and origin.get("kind") in _PRIVATE_ORIGINS:
                return self._private()
        return Seen.NOTHING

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
