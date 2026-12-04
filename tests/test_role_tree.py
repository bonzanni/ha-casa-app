"""A role's main conversation: how it is named, whom it may write to, what its
helpers may call, what Casa reads off its message stream, and the line Casa
itself writes into it."""
from __future__ import annotations

import dataclasses
import logging
from datetime import date
from pathlib import Path

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    SystemMessage,
    TaskNotificationMessage,
    TaskProgressMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    UserMessage,
)

import agent_loader
import role_tree
import test_own_chat_manifest as manifest
from bus import BusMessage, MessageType
from config import DelegateEntry
from policies import load_policies
from role_tree import MainIdentity, Seen, TreeState, Worker
from session_registry import build_scoped_session_key

_DEFAULTS = Path(__file__).resolve().parents[1] / "casa/rootfs/opt/casa/defaults"

PERSON = 42
SOMEONE_ELSE = 77


# --- real configurations, from the loader ---------------------------------------------------

@pytest.fixture
def loaded(tmp_path):
    """Four configurations the real loader built: the resident on Telegram,
    a resident on voice only, a specialist that declares its own chat and one
    that does not."""
    policies = load_policies(str(_DEFAULTS / "policies" / "disclosure.yaml"))
    return {
        "assistant": agent_loader.load_agent_from_dir(
            str(_DEFAULTS / "agents" / "assistant"), policies=policies),
        "butler": agent_loader.load_agent_from_dir(
            str(_DEFAULTS / "agents" / "butler"), policies=policies),
        "with_chat": manifest._load(
            tmp_path / "with-chat", manifest._role(own_chat=manifest.OWN_CHAT)),
        "without_chat": manifest._load(tmp_path / "without-chat", manifest._role()),
    }


def _lists(*entries: tuple[str, str]) -> list[DelegateEntry]:
    return [DelegateEntry(agent=agent, purpose=purpose, when="when it fits")
            for agent, purpose in entries]


@pytest.fixture
def roles(loaded):
    """A household: the assistant lists finance, the butler and notes; finance
    lists travel and notes; garden has a chat and is wired to nobody. Only the
    butler (voice only) and notes (no chat of its own) cannot be written to."""
    def specialist(role: str, *, chat: bool = True, lists=()) -> object:
        base = loaded["with_chat" if chat else "without_chat"]
        return dataclasses.replace(base, role=role, delegates=_lists(*lists))

    return {
        "assistant": dataclasses.replace(loaded["assistant"], delegates=_lists(
            ("finance", "household money"), ("butler", "the house"), ("notes", "notes"))),
        "butler": loaded["butler"],
        "finance": specialist("finance", lists=(
            ("travel", "trips and bookings"), ("notes", "notes"))),
        "travel": specialist("travel"),
        "garden": specialist("garden"),
        "notes": specialist("notes", chat=False, lists=(("assistant", "the calendar"),)),
    }


def _identity(role: str = "finance", person: int = PERSON) -> MainIdentity:
    return MainIdentity(
        role=role, role_id=f"specialist:{role}", person=person, chat_id=person,
        bot_id=9000000001, clearance="private",
        channel_key=build_scoped_session_key("telegram", role, person),
        name=role_tree.main_name(role, person))


# --- the name of a main ---------------------------------------------------------------------

def test_a_main_is_named_after_its_role_and_person():
    assert role_tree.main_name("finance", 42) == "finance-42"
    assert role_tree.parse_main_name(role_tree.main_name("finance", 42)) == ("finance", 42)
    assert role_tree.parse_main_name("uds:/tmp/cc-socks/1.sock") is None
    assert role_tree.parse_main_name("finance-x") is None


def test_a_role_with_a_hyphen_in_it_is_read_back_whole():
    name = role_tree.main_name("home-office", 42)
    assert role_tree.parse_main_name(name) == ("home-office", 42)


@pytest.mark.parametrize("name", [
    "finance", "finance-", "-42", "finance-042", "finance-0", "finance-42\n",
    "finance-4 2", "finance-٤٢", "main", "",
])
def test_anything_else_is_not_the_name_of_a_main(name):
    assert role_tree.parse_main_name(name) is None


# --- who may reach whom ---------------------------------------------------------------------

def test_the_real_configurations_say_who_has_a_chat(loaded):
    assert role_tree.has_chat(loaded["assistant"]) is True        # the resident on Telegram
    assert role_tree.has_chat(loaded["butler"]) is False          # a resident on voice only
    assert role_tree.has_chat(loaded["with_chat"]) is True        # declares its own chat
    assert role_tree.has_chat(loaded["without_chat"]) is False


def test_wiring_reaches_both_ways(roles):
    # the one entry "the assistant lists finance" lets each write to the other
    assert role_tree.reach("assistant", roles) == {"finance": "household money"}
    assert role_tree.reach("finance", roles) == {
        "assistant": "household money", "travel": "trips and bookings"}
    assert role_tree.reach("travel", roles) == {"finance": "trips and bookings"}
    assert role_tree.reach("garden", roles) == {}


def test_two_roles_that_list_each_other_each_read_their_own_entry(roles):
    roles["travel"] = dataclasses.replace(
        roles["travel"], delegates=_lists(("finance", "what a trip costs")))
    assert role_tree.reach("finance", roles)["travel"] == "trips and bookings"
    assert role_tree.reach("travel", roles)["finance"] == "what a trip costs"


def test_a_role_is_never_its_own_colleague(roles):
    roles["finance"] = dataclasses.replace(
        roles["finance"], delegates=_lists(("finance", "itself"), ("travel", "trips")))
    assert role_tree.reach("finance", roles) == {"assistant": "household money",
                                                 "travel": "trips"}


def test_a_purpose_is_one_line(roles):
    roles["finance"] = dataclasses.replace(
        roles["finance"], delegates=_lists(("travel", "trips,\n  bookings\nand visas\n")))
    assert role_tree.reach("finance", roles)["travel"] == "trips, bookings and visas"


def test_a_role_with_no_chat_is_not_reachable_by_message(roles):
    # the assistant lists the butler and notes, and notes lists her: neither has
    # a chat to write to
    assert set(role_tree.reach("assistant", roles)) == {"finance"}
    assert "notes" not in role_tree.reach("finance", roles)


def test_a_listed_role_that_is_not_loaded_is_not_reachable(roles):
    del roles["travel"]
    assert role_tree.reach("finance", roles) == {"assistant": "household money"}


# --- the one check on a message's recipient -------------------------------------------------

_HELPER = "a3f09c2d18e47b560"           # the shape of a helper's id: "a" and 16 hex digits
_REFUSED = ("You can write to: assistant-42, travel-42, and to your own helpers by their id. "
            "Use the colleague's name.")
# What a helper is told: its main first, then the colleagues.
_HELPER_REFUSED = "You can write to: main, assistant-42, travel-42. Use the colleague's name."


@pytest.mark.parametrize("to, agent_id, expected", [
    ("travel-42", None, None),                        # a role on its list
    ("assistant-42", None, None),                     # a role that lists it
    ("travel-42", _HELPER, None),                     # the same check for a helper's call
    ("travel-77", None, _REFUSED),                    # that role, for another person
    ("garden-42", None, _REFUSED),                    # a role no list joins it to
    ("notes-42", None, _REFUSED),                     # listed, but with no chat
    ("butler-42", None, _REFUSED),
    ("finance-42", None, _REFUSED),                   # itself
    (_HELPER, None, None),                            # a helper, by its id
    ("a0123456789", None, _REFUSED),                  # too short for an id: read as a name
    ("a3f09c2d18e47b5601", None, _REFUSED),           # 17 hex digits
    ("a3F09c2d18e47b560", None, _REFUSED),            # a capital letter
    ("b3f09c2d18e47b560", None, _REFUSED),
    ("main", _HELPER, None),                          # a helper writes to its own main
    ("main", None, _REFUSED),
    ("garden-42", _HELPER, _HELPER_REFUSED),          # a helper's call, refused as the main's is
    ("travel-77", _HELPER, _HELPER_REFUSED),
    ("finance-42", _HELPER, _HELPER_REFUSED),         # its own main, by the main's name
    (None, _HELPER, _HELPER_REFUSED),
    ("uds:/tmp/cc-socks/1.sock", None, _REFUSED),     # an address, not a name
    ("uds:/tmp/cc-socks/travel-42", None, _REFUSED),
    (None, None, _REFUSED),
    (["travel-42"], None, _REFUSED),
])
def test_recipient_refusal(roles, to, agent_id, expected):
    assert role_tree.recipient_refusal(
        _identity(), {"to": to, "message": "…"}, agent_id=agent_id, role_map=roles) == expected


def test_a_message_with_no_recipient_is_refused(roles):
    assert role_tree.recipient_refusal(
        _identity(), {}, agent_id=None, role_map=roles) == _REFUSED


def test_a_main_wired_to_nobody_is_told_so(roles):
    nobody = ("You have no colleagues to write to. You can write to your own helpers by "
              "their id.")
    garden = _identity("garden")
    assert role_tree.recipient_refusal(
        garden, {"to": "finance-42"}, agent_id=None, role_map=roles) == nobody
    # its own helpers stay reachable
    assert role_tree.recipient_refusal(
        garden, {"to": _HELPER}, agent_id=None, role_map=roles) is None
    assert role_tree.recipient_refusal(
        garden, {"to": "main"}, agent_id=_HELPER, role_map=roles) is None
    # its helper is told where it can write
    assert role_tree.recipient_refusal(
        garden, {"to": "finance-42"}, agent_id=_HELPER, role_map=roles) == (
        "You can write to: main.")


# --- the one rule for a helper's tool call --------------------------------------------------

_HELPER_REFUSED = ("This tool of Casa's is available only to the main conversation. Say what "
                   "you need in your result and end.")


@pytest.mark.parametrize("tool", [
    "mcp__plugin_x__y", "Read", "Skill",
    "mcp__casa-framework__search_memory",
    "mcp__casa-framework__browse_memory_day",
    "mcp__casa-framework__open_memory",
    "mcp__casa-pad__scratchpad",
])
def test_a_worker_keeps_plugins_skills_memory_reads_and_the_pad(tool):
    assert role_tree.worker_call_refusal(tool) is None


@pytest.mark.parametrize("tool", [
    "mcp__casa-framework__send_message",
    "mcp__casa-framework__ask_user",
    "mcp__casa-framework__send_media",
    "mcp__casa-framework__set_reminder",
    "mcp__casa-framework__delegate_to_agent",
    "mcp__casa-framework__guest_access",
    "mcp__casa-framework__correct_memory",
    "mcp__casa-framework__stop_work",
    "mcp__casa-pad__other",
    "mcp__casa-pad",
    "mcp__casa-other__scratchpad",
])
def test_a_worker_is_refused_every_other_tool_of_casas(tool):
    assert role_tree.worker_call_refusal(tool) == _HELPER_REFUSED


def test_a_worker_is_not_offered_exactly_the_tools_it_would_be_refused():
    import scratchpad
    import tools
    names = [*(f"mcp__casa-framework__{t.name}" for t in tools.CASA_TOOLS),
             scratchpad.GRANT, "mcp__plugin_x__y", "Read"]

    kept, hidden = role_tree.worker_casa_tools(names)

    assert hidden == [n for n in names if role_tree.worker_call_refusal(n) is not None]
    assert kept == [n for n in names if role_tree.worker_call_refusal(n) is None]
    # literals: a test that only re-applied the rule would pass with it emptied
    assert {"mcp__casa-framework__send_message", "mcp__casa-framework__ask_user"} <= set(hidden)
    assert {"mcp__casa-framework__search_memory", "mcp__casa-pad__scratchpad",
            "mcp__plugin_x__y", "Read"} <= set(kept)


_SERVED = ("mcp__casa-framework__send_message", "mcp__casa-framework__search_memory",
           "mcp__casa-framework__open_memory")


@pytest.mark.parametrize(("denied", "kept"), [
    ((), ("mcp__casa-framework__search_memory", "mcp__casa-framework__open_memory")),
    (("mcp__casa-framework__open_memory",), ("mcp__casa-framework__search_memory",)),
    (("mcp__casa-framework",), ()),
    (("mcp__casa-framework__*",), ()),
])
def test_a_worker_is_told_only_the_tools_of_casas_it_can_call(denied, kept):
    assert role_tree.worker_callable_tools(_SERVED, denied) == kept


def test_what_a_worker_keeps_of_casas_are_tools_casa_has():
    import scratchpad
    import tools
    served = {f"mcp__casa-framework__{t.name}" for t in tools.CASA_TOOLS}
    assert role_tree.WORKER_CASA_TOOLS <= served | {scratchpad.GRANT}
    assert scratchpad.GRANT == "mcp__casa-pad__scratchpad" in role_tree.WORKER_CASA_TOOLS


def test_a_worker_is_told_of_the_pad_only_among_the_tools_it_can_call(loaded):
    pad = ("you have a scratchpad of your own, kept for a day after you last use it: on long "
           "work keep your list and progress there; its run is also your calculator")
    cfg = loaded["with_chat"]
    reads = ("mcp__casa-framework__search_memory", "mcp__casa-framework__open_memory")

    def _last(tools) -> str:
        return role_tree.worker_prompt(cfg, "Role prompt.", tools).splitlines()[-1]

    assert _last(("mcp__casa-pad__scratchpad",)) == f"- Of Casa's own tools, {pad}."
    assert _last((*reads, "mcp__casa-pad__scratchpad")) == (
        f"- Of Casa's own tools, you can read memory (search_memory, open_memory) and {pad}.")
    assert _last(reads) == (
        "- Of Casa's own tools, you can read memory (search_memory, open_memory).")
    assert "Of Casa's own tools" not in role_tree.worker_prompt(cfg, "Role prompt.", ())
    # what the session offers and the role denies is not something it can call
    assert role_tree.worker_callable_tools(
        [*reads, "mcp__casa-pad__scratchpad"], ["mcp__casa-pad"]) == reads
    assert role_tree.worker_callable_tools(
        [*reads, "mcp__casa-pad__scratchpad"], []) == (*reads, "mcp__casa-pad__scratchpad")


# --- what Casa reads off the stream ---------------------------------------------------------
#
# Each sequence below is the order of frames a main's client delivered, reduced to
# what Casa reads: the kind of frame, its subtype, the task it is about and that
# task's type and status, whether it belongs to a helper (a parent tool-use id),
# and what the SDK says it came from. Ids are made up, in the shape the SDK uses.

W1 = "a3f09c2d18e47b560"
W2 = "a7b1e44c0d92f6a35"
SHELL = "b4k9xq0tz"
_IN_A_HELPER = "toolu_helper"

PEER = {"kind": "peer"}
COMPLETION = {"kind": "task-notification"}


def init() -> SystemMessage:
    return SystemMessage(subtype="init", data={})


def system(subtype: str) -> SystemMessage:
    return SystemMessage(subtype=subtype, data={})


def user(*, origin=None, parent=None) -> UserMessage:
    return UserMessage(content="", parent_tool_use_id=parent, origin=origin)


def assistant(*, parent=None) -> AssistantMessage:
    return AssistantMessage(content=[], model="", parent_tool_use_id=parent)


def rate_limit() -> RateLimitEvent:
    return RateLimitEvent(rate_limit_info=RateLimitInfo(status="allowed"),
                          uuid="", session_id="")


def started(task_id: str, task_type: str = "local_agent") -> TaskStartedMessage:
    return TaskStartedMessage(subtype="task_started", data={}, task_id=task_id,
                              description="a job", uuid="", session_id="",
                              task_type=task_type)


def progress(task_id: str) -> TaskProgressMessage:
    return TaskProgressMessage(
        subtype="task_progress", data={}, task_id=task_id, description="a step",
        usage={"total_tokens": 0, "tool_uses": 0, "duration_ms": 0}, uuid="", session_id="")


def updated(task_id: str, status: str | None) -> TaskUpdatedMessage:
    return TaskUpdatedMessage(subtype="task_updated", data={}, task_id=task_id,
                              patch={"status": status} if status else {}, status=status)


def notified(task_id: str, status: str = "completed") -> TaskNotificationMessage:
    return TaskNotificationMessage(
        subtype="task_notification", data={}, task_id=task_id, status=status,
        output_file="", summary="", uuid="", session_id="")


def result(*, origin=None) -> ResultMessage:
    return ResultMessage(subtype="success", duration_ms=0, duration_api_ms=0,
                         is_error=False, num_turns=1, session_id="", origin=origin)


_ = Seen.NOTHING
BEGAN = Seen.TURN_BEGAN
PRIVATE = Seen.PRIVATE

# Each row: the frame, what observing it reports, and the state after it:
# is a turn running, which helpers are alive, is the private mark set.
SEQUENCES = {
    # A helper started in his turn outlives it. Its terminal update arrives before
    # its notification, both between turns; the turn the SDK then starts ends with
    # a result that names the completion as its origin.
    "a helper outlives the turn that started it": [
        (system("session_title_changed"), _, False, set(), False),
        (init(), BEGAN, True, set(), False),
        (user(), _, True, set(), False),
        (assistant(), _, True, set(), False),
        (rate_limit(), _, True, set(), False),
        (system("background_tasks_changed"), _, True, set(), False),
        (started(W1), _, True, {W1}, False),
        (user(), _, True, {W1}, False),
        (assistant(), _, True, {W1}, False),
        (result(), _, False, {W1}, False),
        (assistant(parent=_IN_A_HELPER), _, False, {W1}, False),
        (progress(W1), _, False, {W1}, False),
        (user(parent=_IN_A_HELPER), _, False, {W1}, False),
        (assistant(parent=_IN_A_HELPER), _, False, {W1}, False),
        (updated(W1, "completed"), _, False, set(), False),
        (notified(W1), PRIVATE, False, set(), True),
        (system("background_tasks_changed"), _, False, set(), True),
        (init(), BEGAN, True, set(), True),
        (system("thinking_tokens"), _, True, set(), True),
        (assistant(), _, True, set(), True),
        (result(origin=COMPLETION), _, False, set(), False),
    ],
    # A colleague's message starts a turn in which the main starts a helper; the
    # helper ends after that turn, and the next turn writes back to the colleague.
    "a colleague's request is handed to a helper": [
        (system("session_title_changed"), _, False, set(), False),
        (init(), BEGAN, True, set(), False),
        (system("thinking_tokens"), _, True, set(), False),
        (user(origin=PEER), PRIVATE, True, set(), True),
        (assistant(), _, True, set(), True),
        (system("background_tasks_changed"), _, True, set(), True),
        (started(W1), _, True, {W1}, True),
        (user(), _, True, {W1}, True),
        (rate_limit(), _, True, {W1}, True),
        (assistant(parent=_IN_A_HELPER), _, True, {W1}, True),
        (progress(W1), _, True, {W1}, True),
        (assistant(), _, True, {W1}, True),
        (result(origin=PEER), _, False, {W1}, False),
        (user(parent=_IN_A_HELPER), _, False, {W1}, False),
        (assistant(parent=_IN_A_HELPER), _, False, {W1}, False),
        (progress(W1), _, False, {W1}, False),
        (updated(W1, "completed"), _, False, set(), False),
        (notified(W1), PRIVATE, False, set(), True),
        (system("background_tasks_changed"), _, False, set(), True),
        (init(), BEGAN, True, set(), True),
        (assistant(), _, True, set(), True),
        (user(), _, True, set(), True),
        (assistant(), _, True, set(), True),
        (result(origin=COMPLETION), _, False, set(), False),
    ],
    # His message arrives while a colleague's turn is running and is answered in
    # it; then a colleague's turn alone; then a turn of his alone.
    "his message shares a turn with a colleague's": [
        (system("session_title_changed"), _, False, set(), False),
        (init(), BEGAN, True, set(), False),
        (user(origin=PEER), PRIVATE, True, set(), True),
        (assistant(), _, True, set(), True),
        (rate_limit(), _, True, set(), True),
        (user(), _, True, set(), True),
        (user(), _, True, set(), True),
        (system("thinking_tokens"), _, True, set(), True),
        (assistant(), _, True, set(), True),
        (result(origin=PEER), _, False, set(), False),
        (init(), BEGAN, True, set(), False),
        (user(origin=PEER), PRIVATE, True, set(), True),
        (assistant(), _, True, set(), True),
        (user(), _, True, set(), True),
        (assistant(), _, True, set(), True),
        (result(origin=PEER), _, False, set(), False),
        (init(), BEGAN, True, set(), False),
        (user(), _, True, set(), False),
        (assistant(), _, True, set(), False),
        (result(), _, False, set(), False),
    ],
    # Two helpers. The first ends between turns; the second ends inside the turn
    # the first one's completion started, its terminal update first; a further
    # turn then takes the second completion up, with no frame of its own to say so.
    "two helpers end one after the other": [
        (system("session_title_changed"), _, False, set(), False),
        (init(), BEGAN, True, set(), False),
        (user(), _, True, set(), False),
        (assistant(), _, True, set(), False),
        (system("background_tasks_changed"), _, True, set(), False),
        (started(W1), _, True, {W1}, False),
        (user(), _, True, {W1}, False),
        (assistant(), _, True, {W1}, False),
        (system("background_tasks_changed"), _, True, {W1}, False),
        (started(W2), _, True, {W1, W2}, False),
        (user(), _, True, {W1, W2}, False),
        (rate_limit(), _, True, {W1, W2}, False),
        (assistant(parent=_IN_A_HELPER), _, True, {W1, W2}, False),
        (progress(W1), _, True, {W1, W2}, False),
        (progress(W2), _, True, {W1, W2}, False),
        (assistant(), _, True, {W1, W2}, False),
        (result(), _, False, {W1, W2}, False),
        (assistant(parent=_IN_A_HELPER), _, False, {W1, W2}, False),
        (progress(W2), _, False, {W1, W2}, False),
        (user(parent=_IN_A_HELPER), _, False, {W1, W2}, False),
        (updated(W1, "completed"), _, False, {W2}, False),
        (notified(W1), PRIVATE, False, {W2}, True),
        (system("background_tasks_changed"), _, False, {W2}, True),
        (init(), BEGAN, True, {W2}, True),
        (assistant(parent=_IN_A_HELPER), _, True, {W2}, True),
        (updated(W2, "completed"), _, True, set(), True),
        (notified(W2), PRIVATE, True, set(), True),
        (system("background_tasks_changed"), _, True, set(), True),
        (assistant(), _, True, set(), True),
        (result(origin=COMPLETION), _, False, set(), False),
        (init(), BEGAN, True, set(), False),
        (assistant(), _, True, set(), False),
        (user(), _, True, set(), False),
        (assistant(), _, True, set(), False),
        (result(origin=COMPLETION), _, False, set(), False),
    ],
    # A turn of his, then the conversation is compacted (status frames come before
    # the compaction's own init), then a turn of his.
    "a compaction between two turns of his": [
        (system("session_title_changed"), _, False, set(), False),
        (init(), BEGAN, True, set(), False),
        (user(), _, True, set(), False),
        (assistant(), _, True, set(), False),
        (rate_limit(), _, True, set(), False),
        (result(), _, False, set(), False),
        (system("status"), _, False, set(), False),
        (system("status"), _, False, set(), False),
        (init(), BEGAN, True, set(), False),
        (system("compact_boundary"), _, True, set(), False),
        (user(), _, True, set(), False),
        (user(), _, True, set(), False),
        (result(), _, False, set(), False),
        (init(), BEGAN, True, set(), False),
        (user(), _, True, set(), False),
        (assistant(), _, True, set(), False),
        (result(), _, False, set(), False),
    ],
}


@pytest.mark.parametrize("name", list(SEQUENCES))
def test_a_turn_runs_from_init_to_result(name):
    state = TreeState()
    began = results = 0
    for n, (frame, seen, running, alive, private) in enumerate(SEQUENCES[name]):
        where = f"{name}, frame {n} ({type(frame).__name__})"
        assert state.observe(frame) == seen, where
        assert state.quiet is (not running), where
        assert set(state.workers) == alive, where
        assert state.private is private, where
        assert state.in_flight is (running or bool(alive)), where
        began += seen == BEGAN
        results += isinstance(frame, ResultMessage)
    assert began == results > 0                       # one report per turn
    assert state.turn is None and not state.in_flight


def test_a_completion_that_arrives_between_turns_marks_the_turn_that_follows():
    state = TreeState()
    for frame in (init(), started(W1), result()):
        state.observe(frame)
    assert state.quiet and not state.private
    # the terminal update comes first and takes the helper off the list of the living
    assert state.observe(updated(W1, "completed")) == Seen.NOTHING
    assert W1 not in state.workers and not state.private
    # so its notification is recognised by the id alone
    assert state.observe(notified(W1)) == Seen.PRIVATE
    assert state.quiet and state.private
    # the turn that takes it up begins: the mark stands
    assert state.observe(init()) == Seen.TURN_BEGAN
    assert state.private
    # and falls with that turn's result
    state.observe(result(origin=COMPLETION))
    assert not state.private


def test_a_shell_command_is_not_a_helper():
    state = TreeState()
    rows = [
        (init(), BEGAN, True),
        (assistant(), _, True),
        (rate_limit(), _, True),
        (started(SHELL, "local_bash"), _, True),
        (notified(SHELL), _, True),
        (user(), _, True),
        (assistant(), _, True),
        (result(), _, False),
    ]
    for frame, seen, running in rows:
        assert state.observe(frame) == seen
        assert state.workers == {} and state.known == set()
        assert state.private is False
        assert state.in_flight is running


def test_a_started_task_of_no_stated_type_is_not_a_helper():
    state = TreeState()
    state.observe(started(W1, None))
    assert state.workers == {} and state.known == set()


def test_a_helper_is_kept_with_what_it_is_for_and_when_it_started():
    state = TreeState(clock=lambda: 1234.5)
    state.observe(started(W1))
    assert state.workers == {W1: Worker(task_id=W1, description="a job", started_at=1234.5)}
    assert state.known == {W1}
    assert state.in_flight and state.quiet            # alive, with no turn running


@pytest.mark.parametrize("status", ["completed", "failed", "killed", "stopped"])
def test_a_helper_ends_at_a_terminal_update(status):
    state = TreeState()
    state.observe(started(W1))
    assert state.observe(updated(W1, status)) == Seen.NOTHING
    assert state.workers == {} and state.known == {W1}
    assert not state.private                          # the update alone marks nothing


@pytest.mark.parametrize("status", ["pending", "running", "paused", None])
def test_any_other_update_leaves_a_helper_alive(status):
    state = TreeState()
    state.observe(started(W1))
    state.observe(updated(W1, status))
    assert set(state.workers) == {W1}


@pytest.mark.parametrize("status", ["completed", "failed", "stopped"])
def test_a_helper_ends_at_its_notification_when_no_update_came(status):
    state = TreeState()
    state.observe(started(W1))
    assert state.observe(notified(W1, status)) == Seen.PRIVATE
    assert state.workers == {} and state.private


def test_an_end_for_a_task_that_was_never_a_helper_changes_nothing():
    state = TreeState()
    state.observe(started(W1))
    assert state.observe(updated(W2, "completed")) == Seen.NOTHING
    assert state.observe(notified(W2)) == Seen.NOTHING
    assert set(state.workers) == {W1} and not state.private


@pytest.mark.parametrize("origin, parent, seen", [
    (PEER, None, Seen.PRIVATE),                       # a colleague's message
    (COMPLETION, None, Seen.PRIVATE),                 # a completion the main takes up
    (None, None, Seen.NOTHING),                       # his own message, or a tool's result
    ({"kind": "human"}, None, Seen.NOTHING),
    ({"kind": "channel"}, None, Seen.NOTHING),
    (PEER, _IN_A_HELPER, Seen.NOTHING),               # inside a helper: not the main's input
    (COMPLETION, _IN_A_HELPER, Seen.NOTHING),
])
def test_a_root_user_frame_of_a_colleague_or_a_completion_is_private(origin, parent, seen):
    state = TreeState()
    state.observe(init())
    assert state.observe(user(origin=origin, parent=parent)) == seen
    assert state.private is (seen == Seen.PRIVATE)


def test_a_turn_casa_started_is_casas_until_its_result():
    state = TreeState()
    assert state.turn is None and state.quiet and not state.in_flight
    state.observe(init())
    assert state.turn == "sdk"
    state.begin_casa_turn()                           # the echo of what Casa wrote
    assert state.turn == "casa" and not state.quiet
    state.observe(init())                             # an init never takes a turn back
    assert state.turn == "casa"
    state.observe(result())
    assert state.turn is None and state.quiet


def test_what_a_main_is_bound_to():
    assert role_tree.tree_var.get() is None
    state = TreeState()
    binding = role_tree.TreeBinding(
        identity=_identity(), state=state,
        worker_origin=lambda agent_id: {"role": "finance", "cid": "w-" + agent_id})
    assert binding.identity.name == "finance-42" and binding.state is state
    assert binding.worker_origin(W1) == {"role": "finance", "cid": "w-" + W1}


def test_the_fixed_values():
    assert role_tree.WORKER_ID.pattern == r"^a[0-9a-f]{16}$"
    assert role_tree.MAIN_BUILTINS == ("Agent", "SendMessage", "TaskStop")
    assert role_tree.NOTE_MARK == "tree_note"
    assert role_tree.WAKE_WAIT_S == 60.0
    assert role_tree.WORKER_CASA_TOOLS == frozenset({
        "mcp__casa-framework__search_memory",
        "mcp__casa-framework__browse_memory_day",
        "mcp__casa-framework__open_memory",
        "mcp__casa-pad__scratchpad",
    })
    with pytest.raises(dataclasses.FrozenInstanceError):
        _identity().person = SOMEONE_ELSE


# --- the line Casa itself writes ------------------------------------------------------------

def _record_of(msg: BusMessage) -> dict:
    """The record a turn of *msg* runs under, as far as its classifier reads it."""
    import agent as agent_mod
    ctx = msg.context
    record = {"role": msg.target, "execution_role": msg.target, "channel": msg.channel,
              "chat_id": ctx.get("chat_id", ""), "user_id": ctx.get("user_id"),
              "cid": ctx.get("cid"), "message_type": msg.type.value, "source": msg.source,
              "user_text": str(msg.content)}
    for key in agent_mod.COPIED_CONTEXT_MARKERS:
        if key in ctx:
            record[key] = ctx[key]
    return record


def _transport_under(record: dict) -> str:
    import agent as agent_mod
    import provenance
    token = agent_mod.origin_var.set(record)
    try:
        return provenance.turn_provenance().transport
    finally:
        agent_mod.origin_var.reset(token)


def test_a_note_is_a_turn_in_the_mains_own_conversation():
    from sensitivity import clearance_for_origin
    identity = _identity()
    msg = role_tree.note_message(identity, "Two of your helpers were stopped.")
    assert (msg.type, msg.source, msg.target, msg.channel) == (
        MessageType.CHANNEL_IN, "casa", "finance", "telegram")
    assert msg.content == "Two of your helpers were stopped."
    ctx = msg.context
    assert build_scoped_session_key(msg.channel, msg.target, ctx["chat_id"]) == \
        identity.channel_key
    assert ctx["_tg_bot"] == identity.bot_id
    assert clearance_for_origin(
        ctx["_origin_route"], ctx["_origin_clearance"], msg.channel) == "private"
    assert ctx["synthetic"] == role_tree.NOTE_MARK
    other = role_tree.note_message(identity, "again")
    assert ctx["cid"] and other.context["cid"] and ctx["cid"] != other.context["cid"]


def test_a_note_reads_memory_as_its_main_does():
    from sensitivity import clearance_for_origin
    family = dataclasses.replace(_identity(), clearance="family")
    ctx = role_tree.note_message(family, "x").context
    assert clearance_for_origin(ctx["_origin_route"], ctx["_origin_clearance"],
                                "telegram") == "family"


def test_a_note_carries_no_mark_of_his():
    msg = role_tree.note_message(_identity(), "Carry on with what you had.")
    for mark in ("_operator_turn", "_operator_words", "_tg_request"):
        assert mark not in msg.context
    assert msg.trusted_user_origin is None
    record = _record_of(msg)
    assert _transport_under(record) == "other"
    # the same record, had he written it himself in that chat, is a direct message
    his = {k: v for k, v in record.items() if k != "synthetic"}
    his.update(source="telegram", user_id=PERSON)
    assert _transport_under(his) == "dm"
    # each of the two things a note says about itself is enough
    assert _transport_under({**his, "source": "casa"}) == "other"
    assert _transport_under({**his, "synthetic": role_tree.NOTE_MARK}) == "other"


def test_a_note_takes_the_marks_it_is_given():
    msg = role_tree.note_message(_identity(), "x", tell=True)
    assert msg.context["tell"] is True
    assert "tell" not in role_tree.note_message(_identity(), "x").context


def test_a_mark_cannot_replace_what_a_note_is():
    identity = _identity()
    msg = role_tree.note_message(identity, "x", synthetic="button", chat_id="1", _tg_bot=5)
    assert msg.context["synthetic"] == role_tree.NOTE_MARK
    assert msg.context["_tg_bot"] == identity.bot_id
    assert build_scoped_session_key("telegram", "finance", msg.context["chat_id"]) == \
        identity.channel_key


# --- the count of messages between mains --------------------------------------------------------

def test_messages_between_mains_are_counted_per_day(caplog):
    monday, tuesday = date(2026, 3, 2), date(2026, 3, 3)
    with caplog.at_level(logging.INFO, logger="role_tree"):
        assert role_tree.count_peer_message("finance", "assistant",
                                            today=lambda: monday) == 1
        assert role_tree.count_peer_message("assistant", "finance",
                                            today=lambda: monday) == 2
        assert role_tree.count_peer_message("finance", "garden",
                                            today=lambda: monday) == 3
        # a new day starts a new count
        assert role_tree.count_peer_message("assistant", "finance",
                                            today=lambda: tuesday) == 1
    lines = [(r.levelno, r.getMessage()) for r in caplog.records
             if r.name == "role_tree"]
    assert lines == [
        (logging.INFO, "peer_messages day=2026-03-02 total=1 from=finance to=assistant"),
        (logging.INFO, "peer_messages day=2026-03-02 total=2 from=assistant to=finance"),
        (logging.INFO, "peer_messages day=2026-03-02 total=3 from=finance to=garden"),
        (logging.INFO, "peer_messages day=2026-03-03 total=1 from=assistant to=finance"),
    ]
